#!/usr/bin/env python3
"""
Padel replay system — web server.

This is the single program you run. It:
  1. loads config.yaml
  2. serves the camera-grid web page at  http://<this-machine>:8000/
  3. serves the mobile button page at    http://<this-machine>:8000/m
  4. exposes a small JSON API the pages call
  5. manages the MediaMTX process, and any camera sources that need a local
     process to feed it (publishing a Mac's built-in camera, or continuously
     recording every enabled camera into a rolling buffer for clip-cutting)
  6. on a button trigger: cuts the last clip_seconds from that camera's
     buffer, uploads it to Cloudflare R2 (or Cloudinary as a fallback), and
     writes a Firestore doc with the result (see .env.example for the
     credentials this needs)

Run:
    pip install -r requirements.txt
    cp .env.example .env   # fill in R2 + Firebase credentials
    python -m app.main
Then open http://localhost:8000  (or the machine's LAN IP from your phone).
"""

import json
import logging
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import boto3
import cloudinary
import cloudinary.uploader
import firebase_admin
import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from firebase_admin import credentials, firestore
from google.auth.credentials import AnonymousCredentials
from google.cloud import firestore as google_firestore
from pydantic import BaseModel
from ruamel.yaml import YAML
from tenacity import retry, stop_after_attempt, wait_fixed

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("server")

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "web"
CONFIG_PATH = ROOT / "config.yaml"
MEDIAMTX_PATH = ROOT / "mediamtx.yml"
MEDIAMTX_RTSP_PORT = 8554
MEDIAMTX_API = "http://localhost:9997"
MEDIAMTX_RUNTIME_PATH = ROOT / ".mediamtx.runtime.yml"

load_dotenv(ROOT / ".env")

# every branch is in Thailand; storage keys and partner timestamps use +07:00
# regardless of the mini-PC's own clock zone setting
CLIP_TZ = timezone(timedelta(hours=7))

# round-trip YAML: edits made through the API keep the comments/formatting
# already in config.yaml and mediamtx.yml instead of clobbering them.
_yaml = YAML()
_yaml.preserve_quotes = True
_yaml.indent(mapping=2, sequence=4, offset=2)


def load_yaml(path: Path):
    with open(path) as f:
        return _yaml.load(f)


def save_yaml(path: Path, data) -> None:
    with open(path, "w") as f:
        _yaml.dump(data, f)


CFG = load_yaml(CONFIG_PATH)

# ----------------------------------------------------------------- R2 / Cloudinary / Firestore
# All optional at startup: if not configured (.env missing), clips are
# still cut to clips/ but the upload/metadata-write step is skipped with a
# warning, instead of crashing the whole server. R2 is used for uploads when
# configured; Cloudinary stays as a fallback and so cleanup can still delete
# clips uploaded there before the switch.
R2_CONFIGURED = bool(os.environ.get("R2_ACCESS_KEY_ID"))
R2_BUCKET = os.environ.get("R2_BUCKET", "kross-clips")
R2_PUBLIC_URL = os.environ.get("R2_PUBLIC_URL", "").rstrip("/")
_r2 = None
if R2_CONFIGURED:
    _r2 = boto3.client(
        "s3",
        endpoint_url=f"https://{os.environ['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com",
        aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
        region_name="auto",
    )

CLOUDINARY_CONFIGURED = bool(os.environ.get("CLOUDINARY_CLOUD_NAME"))
if CLOUDINARY_CONFIGURED:
    cloudinary.config(
        cloud_name=os.environ["CLOUDINARY_CLOUD_NAME"],
        api_key=os.environ["CLOUDINARY_API_KEY"],
        api_secret=os.environ["CLOUDINARY_API_SECRET"],
        secure=True,
    )
if not R2_CONFIGURED and not CLOUDINARY_CONFIGURED:
    log.warning("R2/Cloudinary not configured (.env missing) — clips will be cut but not uploaded")

FIRESTORE_COLLECTION = os.environ.get("FIRESTORE_COLLECTION", "kross_highlight")
_firestore_db = None
_service_account_path = os.environ.get("FIREBASE_SERVICE_ACCOUNT_PATH")
# The emulator wins when configured, so a local stack never writes to
# production and its data lives under the project the emulator exports.
if os.environ.get("FIRESTORE_EMULATOR_HOST"):
    _firestore_db = google_firestore.Client(
        project=os.environ.get("GCLOUD_PROJECT", "kross-highlight-local"),
        credentials=AnonymousCredentials(),
    )
    log.info("Firestore emulator configured at %s", os.environ["FIRESTORE_EMULATOR_HOST"])
elif _service_account_path and Path(_service_account_path).exists():
    firebase_admin.initialize_app(credentials.Certificate(_service_account_path))
    _firestore_db = firestore.client()
else:
    log.warning("Firebase not configured (FIREBASE_SERVICE_ACCOUNT_PATH missing) — clip metadata will not be saved")

# ----------------------------------------------------------------- app
app_lock = threading.Lock()  # guards CFG + the two yaml files during edits


def slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", text.strip().lower()).strip("_")
    return s or "cam"


def unique_id(base: str, existing: set) -> str:
    if base not in existing:
        return base
    i = 2
    while f"{base}{i}" in existing:
        i += 1
    return f"{base}{i}"


# ----------------------------------------------------------------- MediaMTX process
_mediamtx_proc: subprocess.Popen | None = None


def start_mediamtx() -> None:
    """(Re)launch MediaMTX against mediamtx.yml. Safe to call repeatedly."""
    global _mediamtx_proc
    stop_mediamtx()
    try:
        mediamtx_config = load_yaml(MEDIAMTX_PATH)
        camera_url = os.environ.get("CAMERA_RTSP_URL")
        if camera_url:
            paths = mediamtx_config.setdefault("paths", {})
            path = paths.setdefault("court_1", {})
            path["source"] = camera_url
            save_yaml(MEDIAMTX_RUNTIME_PATH, mediamtx_config)
            config_path = MEDIAMTX_RUNTIME_PATH
        else:
            config_path = MEDIAMTX_PATH
        _mediamtx_proc = subprocess.Popen(
            ["mediamtx", str(config_path)],
            cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        log.info("MediaMTX started (pid %d)", _mediamtx_proc.pid)
    except FileNotFoundError:
        log.error("mediamtx binary not found on PATH — camera streams will not work")


def stop_mediamtx() -> None:
    global _mediamtx_proc
    if _mediamtx_proc and _mediamtx_proc.poll() is None:
        _mediamtx_proc.terminate()
        try:
            _mediamtx_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _mediamtx_proc.kill()
    _mediamtx_proc = None


def restart_mediamtx() -> None:
    """Call after mediamtx.yml changes so MediaMTX picks up new paths."""
    start_mediamtx()
    time.sleep(1)  # give it a moment to bind before anything tries to publish


def live_camera_ids() -> set:
    """Ask MediaMTX's API which paths currently have a publisher connected,
    for the live/offline badge. Empty set if the API isn't reachable yet."""
    try:
        with urllib.request.urlopen(f"{MEDIAMTX_API}/v3/paths/list", timeout=2) as r:
            data = json.load(r)
        return {item["name"] for item in data.get("items", []) if item.get("ready")}
    except Exception:
        return set()


# ----------------------------------------------------------------- Mac camera (ffmpeg) processes
# A Mac's built-in camera has no RTSP output of its own, so we run ffmpeg
# (avfoundation input) to publish it into MediaMTX at rtsp://localhost:8554/<id>,
# same as any other camera source from the app's point of view.
_mac_stop_events: dict[str, threading.Event] = {}


def _mac_ffmpeg_supervisor(cam_id: str, device_index: int, stop_event: threading.Event) -> None:
    url = f"rtsp://localhost:{MEDIAMTX_RTSP_PORT}/{cam_id}"
    cmd = [
        "ffmpeg", "-nostdin", "-loglevel", "warning",
        "-f", "avfoundation", "-framerate", "30", "-video_size", "1280x720",
        "-i", f"{device_index}:none",
        "-vcodec", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
        "-pix_fmt", "yuv420p",
        "-f", "rtsp", "-rtsp_transport", "tcp", url,
    ]
    while not stop_event.is_set():
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        log.info("mac-camera ffmpeg started for %s (pid %d, device %d)", cam_id, proc.pid, device_index)
        while proc.poll() is None:
            if stop_event.wait(1):
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                return
        if not stop_event.is_set():
            log.warning("mac-camera ffmpeg for %s exited unexpectedly, restarting in 2s", cam_id)
            stop_event.wait(2)


def start_mac_camera(cam_id: str, device_index: int) -> None:
    stop_mac_camera(cam_id)
    ev = threading.Event()
    _mac_stop_events[cam_id] = ev
    threading.Thread(target=_mac_ffmpeg_supervisor, args=(cam_id, device_index, ev), daemon=True).start()


def stop_mac_camera(cam_id: str) -> None:
    ev = _mac_stop_events.pop(cam_id, None)
    if ev:
        ev.set()


# ----------------------------------------------------------------- rolling buffer recorder
# Every enabled camera gets a continuous ffmpeg process writing rolling
# segment_seconds-long .mp4 files into buffer/<cam_id>/, wrapping after
# segment_wrap files (segment_wrap x segment_seconds = the buffer window).
# A trigger later concatenates the newest ones into a clip. Footage is
# downscaled to output_height and capped at video_bitrate here, so clips are
# already small when cut (4K at the camera's bitrate is ~120 MB per 40s clip).
ENCODER_MAP = {"videotoolbox": "h264_videotoolbox", "qsv": "h264_qsv", "libx264": "libx264"}


def _pick_encoder() -> str:
    """The configured encoder if this machine's ffmpeg has it, else the
    platform's hardware encoder, else libx264. config.yaml is shared between
    the Windows sites (qsv) and Macs (videotoolbox); an encoder ffmpeg lacks
    makes the recorder exit instantly in a loop, leaving the buffer empty and
    every trigger stuck on "camera warming up"."""
    wanted = ENCODER_MAP.get(CFG["system"].get("encoder"), "libx264")
    try:
        available = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"],
                                   capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return wanted
    fallback = "h264_videotoolbox" if sys.platform == "darwin" else "libx264"
    for enc in (wanted, fallback, "libx264"):
        if f" {enc} " in available:
            if enc != wanted:
                log.warning("encoder %s not available in ffmpeg, using %s", wanted, enc)
            return enc
    return wanted


_buffer_stop_events: dict[str, threading.Event] = {}


def _buffer_dir_for(cam_id: str) -> Path:
    d = Path(CFG["system"]["buffer_dir"]) / cam_id
    d.mkdir(parents=True, exist_ok=True)
    return d


def _buffer_supervisor(cam_id: str, stop_event: threading.Event) -> None:
    src = f"rtsp://localhost:{MEDIAMTX_RTSP_PORT}/{cam_id}"
    seg_dir = _buffer_dir_for(cam_id)
    encoder = _pick_encoder()
    seg_seconds = CFG["system"]["segment_seconds"]
    seg_wrap = CFG["system"]["segment_wrap"]
    height = int(CFG["system"].get("output_height", 1080))
    bitrate = str(CFG["system"].get("video_bitrate", "6M"))
    vf = ["-vf", f"scale=-2:'min({height},ih)'"] if height else []
    # h264_qsv turns forced keyframes into plain I-frames, which the segment
    # muxer can't split on — segments come out ~10s instead of seg_seconds
    # (so clips double in length) unless they're forced to be IDR frames.
    enc_opts = ["-forced_idr", "1"] if encoder == "h264_qsv" else []
    # decode on the iGPU too — software-decoding a 4K camera stream alone
    # pins a laptop CPU. d3d11va (not -hwaccel qsv) because it hands frames
    # back in system memory, which the software scale filter above needs.
    dec_opts = (["-hwaccel", "d3d11va"]
                if encoder == "h264_qsv" and sys.platform == "win32" else [])
    # segments left from a previous run may be stale or a different resolution;
    # mixing them into a -c copy concat would produce a broken clip
    for old in seg_dir.glob("seg*.mp4"):
        old.unlink(missing_ok=True)
    cmd = [
        "ffmpeg", "-nostdin", "-loglevel", "warning", "-rtsp_transport", "tcp",
        *dec_opts, "-i", src,
        *vf, "-c:v", encoder, *enc_opts, "-pix_fmt", "yuv420p",
        "-b:v", bitrate, "-maxrate", bitrate, "-bufsize", bitrate,
        # camera audio (often G.711 PCM, which MP4 can't hold) -> AAC; a
        # source without audio just yields video-only segments
        "-c:a", "aac", "-b:a", "64k",
        "-force_key_frames", f"expr:gte(t,n_forced*{seg_seconds})",
        "-f", "segment", "-segment_time", str(seg_seconds),
        "-segment_wrap", str(seg_wrap), "-reset_timestamps", "1",
        str(seg_dir / "seg%03d.mp4"),
    ]
    while not stop_event.is_set():
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        log.info("buffer recorder started for %s (pid %d)", cam_id, proc.pid)
        while proc.poll() is None:
            if stop_event.wait(1):
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                return
        if not stop_event.is_set():
            log.warning("buffer recorder for %s exited unexpectedly, restarting in 3s", cam_id)
            stop_event.wait(3)


def start_buffer_recorder(cam_id: str) -> None:
    stop_buffer_recorder(cam_id)
    ev = threading.Event()
    _buffer_stop_events[cam_id] = ev
    threading.Thread(target=_buffer_supervisor, args=(cam_id, ev), daemon=True).start()


def stop_buffer_recorder(cam_id: str) -> None:
    ev = _buffer_stop_events.pop(cam_id, None)
    if ev:
        ev.set()


def cut_clip(cam_id: str, claim: str) -> tuple[Path, datetime] | None:
    """Concatenate the most recent finished segments into a uniquely named
    file in clips/. Returns (path, recording end time) — the end time is when
    the last included segment finished writing — or None if there isn't
    enough buffered footage yet (camera just started) or the segment
    directory doesn't exist."""
    seg_dir = Path(CFG["system"]["buffer_dir"]) / cam_id
    seg_seconds = CFG["system"]["segment_seconds"]

    def oldest_first() -> list[Path]:
        return sorted(seg_dir.glob("seg*.mp4"), key=lambda p: p.stat().st_mtime)

    # the segment being written right now holds the moment the button was
    # pressed; cutting only the finished ones would end the clip up to
    # seg_seconds before the press. Wait for the recorder to roll over to the
    # next file (segment_wrap reuses names, so watch which file is newest).
    segs = oldest_first()
    if not segs:
        return None
    pressed = segs[-1]
    deadline = time.time() + seg_seconds + 5
    while time.time() < deadline:
        time.sleep(0.25)
        segs = oldest_first()
        if segs and segs[-1] != pressed:
            break
    else:
        log.warning("claim %s: segment didn't roll over in time, clip may end before the press", claim)

    if len(segs) < 2:
        return None
    segs = segs[:-1]  # the newest file is still being written — exclude it

    needed = -(-CFG["system"]["clip_seconds"] // seg_seconds)  # ceil
    if len(segs) < needed:
        return None  # camera hasn't buffered a full clip_seconds yet
    segs = segs[-needed:]
    ended = datetime.fromtimestamp(segs[-1].stat().st_mtime, CLIP_TZ)

    clips_dir = Path(CFG["system"]["clips_dir"])
    clips_dir.mkdir(parents=True, exist_ok=True)
    # the 4-digit claim repeats every ~2h47m and two courts pressed in the same
    # second share one, so the local file name must not be just the claim
    stem = f"{cam_id}_{time.time_ns()}_{claim}"
    out_path = clips_dir / f"{stem}.mp4"
    list_path = clips_dir / f"{stem}.txt"
    list_path.write_text("".join(f"file '{s.resolve()}'\n" for s in segs))
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-nostdin", "-loglevel", "warning",
             "-f", "concat", "-safe", "0", "-i", str(list_path),
             "-c", "copy", str(out_path)],
            check=True, timeout=30,
        )
    finally:
        list_path.unlink(missing_ok=True)
    return (out_path, ended) if out_path.exists() else None


def _key_part(value: str) -> str:
    """Make a club/court id safe to use as one path segment of a storage key."""
    return re.sub(r"[^A-Za-z0-9_-]+", "-", value).strip("-") or "unknown"


def clip_storage_stem(club_id: str, court_id: str, ended: datetime, claim: str) -> str:
    """Unique storage key (without extension) for one clip:
    kross/<club>/<YYYY-MM-DD>/<court>/<YYYYMMDDTHHMMSS>_<claim>

    The claim code players see is only 4 digits and repeats, so it is kept
    as a suffix for humans but is never the key on its own. Per-court
    cooldown (>= 1 s) makes club + court + second unique."""
    local = ended.astimezone(CLIP_TZ)
    court = _key_part(court_id.removeprefix("court_"))
    return (f"kross/{_key_part(club_id)}/{local:%Y-%m-%d}/{court}/"
            f"{local:%Y%m%dT%H%M%S}_{claim}")


@retry(stop=stop_after_attempt(3), wait=wait_fixed(2), reraise=True)
def _upload_to_r2(clip_path: Path, stem: str) -> tuple:
    key = f"{stem}.mp4"
    _r2.upload_file(str(clip_path), R2_BUCKET, key, ExtraArgs={"ContentType": "video/mp4"})
    return f"{R2_PUBLIC_URL}/{key}", key


def make_thumbnail(clip_path: Path) -> Path | None:
    """One 640px-wide JPEG from the middle of the clip, for partner listings."""
    thumb_path = clip_path.with_suffix(".jpg")
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-nostdin", "-loglevel", "warning",
             "-ss", str(CFG["system"]["clip_seconds"] / 2), "-i", str(clip_path),
             "-frames:v", "1", "-update", "1", "-vf", "scale=640:-2", "-q:v", "4", str(thumb_path)],
            check=True, timeout=30,
        )
    except Exception:
        log.exception("thumbnail failed for %s", clip_path.name)
        return None
    return thumb_path if thumb_path.exists() else None


@retry(stop=stop_after_attempt(3), wait=wait_fixed(2), reraise=True)
def _upload_thumb_to_r2(thumb_path: Path, stem: str) -> tuple:
    key = f"{stem}.jpg"
    _r2.upload_file(str(thumb_path), R2_BUCKET, key, ExtraArgs={"ContentType": "image/jpeg"})
    return f"{R2_PUBLIC_URL}/{key}", key


@retry(stop=stop_after_attempt(3), wait=wait_fixed(2), reraise=True)
def _upload_to_cloudinary(clip_path: Path, stem: str) -> tuple:
    result = cloudinary.uploader.upload_large(
        str(clip_path), resource_type="video", public_id=stem,
    )
    return result["secure_url"], result["public_id"]


# ----------------------------------------------------------------- central API ingest
# Every uploaded clip is registered with the central Cloudflare Worker
# (POST /v1/ingest/clips) using this branch's own token. The request is first
# written to ingest_queue/<id>.json, then sent; if the internet or the Worker
# is down, the file stays and is retried every INGEST_RETRY_SECONDS, also
# after a restart. The Worker treats a repeated id as an update, so a resend
# is always safe. Plain files + os.replace work the same on Windows and macOS.
KROSS_API_URL = os.environ.get("KROSS_API_URL", "").strip().rstrip("/")
KROSS_INGEST_TOKEN = os.environ.get("KROSS_INGEST_TOKEN", "").strip()
INGEST_ENABLED = bool(KROSS_API_URL and KROSS_INGEST_TOKEN)
INGEST_QUEUE_DIR = Path(os.environ.get("INGEST_QUEUE_DIR") or ROOT / "ingest_queue")
INGEST_FAILED_DIR = INGEST_QUEUE_DIR / "failed"
INGEST_RETRY_SECONDS = 30
_ingest_wake = threading.Event()
_ingest_lock = threading.Lock()
if not INGEST_ENABLED:
    log.warning("KROSS_API_URL / KROSS_INGEST_TOKEN not set — clips will NOT be registered with the central API")

_ID_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"


def new_clip_id() -> str:
    """20-char id in the same style as a Firestore auto id."""
    return "".join(secrets.choice(_ID_ALPHABET) for _ in range(20))


def enqueue_ingest(payload: dict) -> None:
    if not INGEST_ENABLED:
        return
    INGEST_QUEUE_DIR.mkdir(parents=True, exist_ok=True)
    final = INGEST_QUEUE_DIR / f"{payload['id']}.json"
    tmp = final.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(tmp, final)  # atomic: the sender never sees a half-written file
    _ingest_wake.set()


def _send_ingest(payload: dict) -> str:
    """Returns "ok", "retry" (try again later) or "failed" (the Worker
    rejected the data itself; resending the same body won't help)."""
    try:
        r = httpx.post(
            f"{KROSS_API_URL}/v1/ingest/clips", json=payload, timeout=15,
            headers={"Authorization": f"Bearer {KROSS_INGEST_TOKEN}", "User-Agent": "kross-branch"},
        )
    except httpx.HTTPError as e:
        log.warning("ingest %s: central API unreachable (%s) — will retry", payload.get("id"), e)
        return "retry"
    if r.status_code == 200:
        return "ok"
    if r.status_code == 401:
        # wrong/missing token is a config problem on this PC: keep the clip
        # queued so it is sent once KROSS_INGEST_TOKEN is fixed
        log.error("ingest %s: central API rejected KROSS_INGEST_TOKEN (401) — fix .env; clip stays queued",
                  payload.get("id"))
        return "retry"
    if r.status_code in (408, 429) or r.status_code >= 500:
        log.warning("ingest %s: central API returned %d — will retry", payload.get("id"), r.status_code)
        return "retry"
    log.error("ingest %s: rejected %d %s — moved to %s", payload.get("id"), r.status_code,
              r.text[:300], INGEST_FAILED_DIR)
    return "failed"


def _move_to_failed(path: Path) -> None:
    INGEST_FAILED_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(path, INGEST_FAILED_DIR / path.name)
    except OSError:
        log.exception("ingest: could not move %s to failed/", path.name)


def flush_ingest_queue() -> None:
    """Send every queued clip, oldest first. Stops at the first network
    failure (no point hammering a dead connection); the rest wait."""
    if not INGEST_ENABLED or not INGEST_QUEUE_DIR.is_dir():
        return
    with _ingest_lock:
        files = sorted(INGEST_QUEUE_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime)
        for path in files:
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                log.exception("ingest: unreadable queue file %s", path.name)
                _move_to_failed(path)
                continue
            result = _send_ingest(payload)
            if result == "ok":
                log.info("ingest %s: registered with central API", payload.get("id"))
                try:
                    path.unlink()
                except OSError:
                    # e.g. antivirus holding the file on Windows; a resend is harmless
                    log.warning("ingest: could not delete %s, it will be re-sent", path.name)
            elif result == "failed":
                _move_to_failed(path)
            else:
                left = len(files) - files.index(path)
                log.warning("ingest: %d clip(s) waiting in %s", left, INGEST_QUEUE_DIR)
                break


def ingest_pending() -> int:
    return len(list(INGEST_QUEUE_DIR.glob("*.json"))) if INGEST_QUEUE_DIR.is_dir() else 0


def _ingest_loop(stop_event: threading.Event) -> None:
    _ingest_wake.set()  # send anything left over from before a restart right away
    while not stop_event.is_set():
        _ingest_wake.wait(INGEST_RETRY_SECONDS)
        _ingest_wake.clear()
        if stop_event.is_set():
            break
        try:
            flush_ingest_queue()
        except Exception:
            log.exception("ingest: flush failed")


def _https_or_none(url: str | None) -> str | None:
    return url if url and url.startswith("https://") else None


def process_clip(cam_id: str, court_id: str, claim: str) -> None:
    """Runs in a background thread after a trigger: cut the clip, upload it,
    write the Firestore doc and queue the central-API registration (same id
    in both — dual-write during the switch to the Worker). Any failure here
    is logged, not raised — the button's HTTP response already went back
    with the claim code."""
    try:
        cut = cut_clip(cam_id, claim)
        if not cut:
            log.warning("claim %s: not enough buffered footage yet for camera %s", claim, cam_id)
            return
        clip_path, recorded_end = cut

        club_id = CFG.get("branch", {}).get("id", "site")
        stem = clip_storage_stem(club_id, court_id, recorded_end, claim)
        video_url = None
        public_id = None
        r2_key = None
        thumb_url = None
        r2_thumb_key = None
        if R2_CONFIGURED:
            video_url, r2_key = _upload_to_r2(clip_path, stem)
            thumb_path = make_thumbnail(clip_path)
            if thumb_path:
                try:
                    thumb_url, r2_thumb_key = _upload_thumb_to_r2(thumb_path, stem)
                except Exception:
                    log.exception("claim %s: thumbnail upload failed", claim)
                thumb_path.unlink(missing_ok=True)
        elif CLOUDINARY_CONFIGURED:
            video_url, public_id = _upload_to_cloudinary(clip_path, stem)
        else:
            log.warning("claim %s: no upload target configured, skipping upload", claim)
        if not video_url:
            log.warning("claim %s: clip was not uploaded; nothing to register", claim)
            return
        # uploaded — the mini-PC doesn't need to keep a local copy anymore
        clip_path.unlink(missing_ok=True)
        duration = int(CFG["system"]["clip_seconds"])

        # 1) Firestore (old API, kept during the switch-over for rollback).
        #    Its doc id becomes the clip id everywhere, so both APIs agree.
        clip_id = None
        if _firestore_db is not None:
            now = datetime.now()
            doc = {
                "club": club_id,
                "court": court_id,
                "cameraId": cam_id,
                "claimCode": claim,
                "durationSeconds": duration,
                "date": now.strftime("%Y-%m-%d"),
                "time": now.strftime("%H:%M"),
                "createdAt": firestore.SERVER_TIMESTAMP,
                # when the footage actually ends (createdAt is later: after
                # cut + upload). The central API uses this as end_at.
                "recordedEndAt": recorded_end,
                "videoUrl": video_url,
            }
            if public_id:
                doc["cloudinaryPublicId"] = public_id
            if r2_key:
                doc["r2Key"] = r2_key
            if thumb_url:
                doc["thumbnailUrl"] = thumb_url
                doc["r2ThumbKey"] = r2_thumb_key
            try:
                ref = _firestore_db.collection(FIRESTORE_COLLECTION).document()
                ref.set(doc)
                clip_id = ref.id
            except Exception:
                # don't lose the clip in the central API because Firestore failed
                log.exception("claim %s: Firestore write failed; still registering with central API", claim)
        clip_id = clip_id or new_clip_id()

        # 2) central API (queued; retried until the Worker accepts it)
        enqueue_ingest({
            "id": clip_id,
            "club": club_id,
            "court": court_id,
            "claim_code": claim,
            "camera_id": cam_id,
            "end_at": recorded_end.isoformat(timespec="milliseconds"),
            "duration_seconds": duration,
            "r2_key": r2_key,
            "r2_thumb_key": r2_thumb_key,
            "video_url": _https_or_none(video_url),
            "thumbnail_url": _https_or_none(thumb_url),
        })

        log.info("claim %s: clip processed (id=%s, videoUrl=%s)", claim, clip_id, video_url)
    except Exception:
        log.exception("claim %s: failed to process clip", claim)


# ----------------------------------------------------------------- retention cleanup
# Highlight clips older than CLIP_RETENTION_DAYS get their R2 object (or
# Cloudinary asset) and Firestore doc deleted, so old footage doesn't sit around forever.
#
# OFF by default: the central Worker's daily cron now deletes expired clips
# (R2 + D1) for every branch. This loop deleted ALL branches' clips from
# every PC and stops when the PCs are off. Set BRANCH_CLEANUP_ENABLED=1 only
# to roll back to the old setup.
CLIP_RETENTION_DAYS = int(os.environ.get("CLIP_RETENTION_DAYS", "7"))
BRANCH_CLEANUP_ENABLED = os.environ.get("BRANCH_CLEANUP_ENABLED", "0").strip() == "1"


def _cleanup_old_clips_once() -> None:
    if _firestore_db is None:
        return
    cutoff = datetime.now(timezone.utc) - timedelta(days=CLIP_RETENTION_DAYS)
    expired = _firestore_db.collection(FIRESTORE_COLLECTION).where(
        filter=firestore.FieldFilter("createdAt", "<", cutoff)
    ).stream()
    removed = 0
    for doc in expired:
        data = doc.to_dict()
        public_id = data.get("cloudinaryPublicId")
        if public_id and CLOUDINARY_CONFIGURED:
            try:
                cloudinary.uploader.destroy(public_id, resource_type="video")
            except Exception:
                log.exception("cleanup: failed to delete Cloudinary asset %s", public_id)
        for r2_key in (data.get("r2Key"), data.get("r2ThumbKey")):
            if r2_key and R2_CONFIGURED:
                try:
                    _r2.delete_object(Bucket=R2_BUCKET, Key=r2_key)
                except Exception:
                    log.exception("cleanup: failed to delete R2 object %s", r2_key)
        doc.reference.delete()
        removed += 1
        log.info("cleanup: removed expired clip claim=%s (older than %d days)",
                  data.get("claimCode"), CLIP_RETENTION_DAYS)
    if removed:
        log.info("cleanup: removed %d expired clip(s)", removed)


def _cleanup_loop(stop_event: threading.Event) -> None:
    while not stop_event.is_set():
        try:
            _cleanup_old_clips_once()
        except Exception:
            log.exception("cleanup: run failed")
        stop_event.wait(6 * 3600)  # re-check every 6 hours


_cleanup_stop_event = threading.Event()


@asynccontextmanager
async def lifespan(app: FastAPI):
    start_mediamtx()
    time.sleep(1)
    for c in CFG.get("cameras", []):
        if c.get("enabled") and c.get("source_type") == "mac" and "mac_device_index" in c:
            start_mac_camera(c["id"], c["mac_device_index"])
        if c.get("enabled"):
            start_buffer_recorder(c["id"])
    if BRANCH_CLEANUP_ENABLED:
        log.info("cleanup: BRANCH_CLEANUP_ENABLED=1 — this PC deletes expired clips (old setup)")
        threading.Thread(target=_cleanup_loop, args=(_cleanup_stop_event,), daemon=True).start()
    else:
        log.info("cleanup: disabled on this PC; the central Worker cron deletes expired clips")
    if INGEST_ENABLED:
        threading.Thread(target=_ingest_loop, args=(_cleanup_stop_event,), daemon=True).start()
    yield
    _cleanup_stop_event.set()
    _ingest_wake.set()
    for cam_id in list(_mac_stop_events):
        stop_mac_camera(cam_id)
    for cam_id in list(_buffer_stop_events):
        stop_buffer_recorder(cam_id)
    stop_mediamtx()


app = FastAPI(title="KROSS Replay", lifespan=lifespan)
app.mount("/assets", StaticFiles(directory=ROOT / "assets"), name="assets")

# in-memory record of the last trigger per court, for the cooldown check
_last_trigger: dict[str, float] = {}


class TriggerReq(BaseModel):
    court: str
    token: str | None = None   # phone/on-screen buttons omit it; ESP32 sends it


class AddCameraReq(BaseModel):
    name: str
    court_id: str | None = None     # pick an existing court...
    court_name: str | None = None   # ...or create one with this display name
    camera_type: str                # "rtsp" | "mac"
    rtsp_url: str | None = None         # required for camera_type == "rtsp"
    mac_device_index: int | None = None  # required for camera_type == "mac"


# ---- pages ----------------------------------------------------------------
@app.get("/")
def index():
    """The main camera grid (desktop / big screen)."""
    return FileResponse(WEB / "index.html")


@app.get("/m")
def mobile():
    """The phone button page. (Filled in at Step 6; placeholder for now.)"""
    p = WEB / "mobile.html"
    if p.exists():
        return FileResponse(p)
    return JSONResponse({"note": "mobile page arrives in Step 6"})


# ---- API the pages call ---------------------------------------------------
@app.get("/api/cameras")
def api_cameras():
    """List cameras so the page can draw one tile per camera."""
    live = live_camera_ids()
    cams = [
        {
            "id": c["id"],
            "name": c.get("name", c["id"]),
            "court": c.get("court"),
            "enabled": c.get("enabled", False),
            "live": c["id"] in live,
        }
        for c in CFG.get("cameras", [])
    ]
    return {"cameras": cams, "clip_seconds": CFG["system"]["clip_seconds"]}


@app.get("/api/courts")
def api_courts():
    """List courts so the Add Camera form can offer them in a dropdown."""
    return {
        "courts": [
            {"id": cid, "name": c.get("display_name", cid)}
            for cid, c in CFG.get("courts", {}).items()
        ]
    }


@app.get("/api/mac-devices")
def api_mac_devices():
    """List cameras avfoundation (ffmpeg) can see on this Mac."""
    try:
        r = subprocess.run(
            ["ffmpeg", "-f", "avfoundation", "-list_devices", "true", "-i", ""],
            capture_output=True, text=True, timeout=10,
        )
    except FileNotFoundError:
        raise HTTPException(500, "ffmpeg not found on this machine")

    devices = []
    in_video_section = False
    for line in r.stderr.splitlines():
        if "AVFoundation video devices" in line:
            in_video_section = True
            continue
        if "AVFoundation audio devices" in line:
            in_video_section = False
            continue
        if in_video_section:
            m = re.search(r"\[(\d+)]\s+(.*)$", line)
            if m:
                devices.append({"index": int(m.group(1)), "name": m.group(2).strip()})
    return {"devices": devices}


@app.post("/api/cameras")
def api_add_camera(req: AddCameraReq):
    """Add a camera: writes config.yaml (+ mediamtx.yml if it needs a path),
    restarts MediaMTX so the new path is live, and starts ffmpeg for a Mac
    camera. Everything is persisted, so it survives a server restart."""
    if req.camera_type not in ("rtsp", "mac"):
        raise HTTPException(400, f"unknown camera_type: {req.camera_type}")
    if req.camera_type == "rtsp" and not req.rtsp_url:
        raise HTTPException(400, "rtsp_url is required for camera_type 'rtsp'")
    if req.camera_type == "mac" and req.mac_device_index is None:
        raise HTTPException(400, "mac_device_index is required for camera_type 'mac'")

    with app_lock:
        # this machine's club/branch is fixed at deploy time (config.yaml) —
        # adding a camera never changes it
        branch_id = CFG.get("branch", {}).get("id", "site")

        existing_ids = {c["id"] for c in CFG.get("cameras", [])}
        cam_id = unique_id(slugify(req.name), existing_ids)

        courts = CFG.setdefault("courts", {})
        if req.court_id and req.court_id in courts:
            court_id = req.court_id
        else:
            base_name = req.court_name or req.court_id or req.name
            court_id = unique_id(slugify(base_name), set(courts.keys()))
            courts[court_id] = {
                "display_name": req.court_name or base_name,
                "primary_cam": cam_id,
                "button_token": f"{branch_id}-{court_id}-{secrets.token_hex(3)}",
            }

        mediamtx_data = load_yaml(MEDIAMTX_PATH)
        paths = mediamtx_data.setdefault("paths", {})
        if req.camera_type == "rtsp":
            paths[cam_id] = {"source": req.rtsp_url}
        else:
            paths[cam_id] = {"source": "publisher"}
        save_yaml(MEDIAMTX_PATH, mediamtx_data)

        camera_entry = {
            "id": cam_id,
            "court": court_id,
            "name": req.name,
            "enabled": True,
            "source_type": req.camera_type,
            "source": f"rtsp://localhost:{MEDIAMTX_RTSP_PORT}/{cam_id}",
        }
        if req.camera_type == "mac":
            camera_entry["mac_device_index"] = req.mac_device_index

        CFG.setdefault("cameras", []).append(camera_entry)
        save_yaml(CONFIG_PATH, CFG)

        restart_mediamtx()
        if req.camera_type == "mac":
            start_mac_camera(cam_id, req.mac_device_index)
        start_buffer_recorder(cam_id)

    log.info("camera added: %s (%s) -> court %s", cam_id, req.camera_type, court_id)
    return {"ok": True, "camera": camera_entry}


@app.delete("/api/cameras/{cam_id}")
def api_delete_camera(cam_id: str):
    with app_lock:
        cams = CFG.get("cameras", [])
        match = next((c for c in cams if c["id"] == cam_id), None)
        if not match:
            raise HTTPException(404, f"unknown camera: {cam_id}")

        if match.get("source_type") == "mac":
            stop_mac_camera(cam_id)
        stop_buffer_recorder(cam_id)

        cams.remove(match)

        # drop the court too if this was its only camera, so test add/remove
        # cycles don't leave orphaned court entries behind
        court_id = match.get("court")
        courts = CFG.get("courts", {})
        if court_id in courts and not any(c.get("court") == court_id for c in cams):
            del courts[court_id]

        save_yaml(CONFIG_PATH, CFG)

        mediamtx_data = load_yaml(MEDIAMTX_PATH)
        mediamtx_data.get("paths", {}).pop(cam_id, None)
        save_yaml(MEDIAMTX_PATH, mediamtx_data)
        restart_mediamtx()

    log.info("camera removed: %s", cam_id)
    return {"ok": True}


@app.get("/api/highlights")
def api_highlights(limit: int = 10):
    """Most recent highlight clips for this branch, for the dashboard's
    Recent Highlights sidebar. Filters by club in Python (rather than a
    Firestore `where` on club combined with `order_by` on createdAt) so it
    doesn't need a composite index — this collection is shared across all
    branches (see MULTI_BRANCH.md)."""
    if _firestore_db is None:
        return {"highlights": []}

    club_id = CFG.get("branch", {}).get("id", "site")
    docs = (
        _firestore_db.collection(FIRESTORE_COLLECTION)
        .order_by("createdAt", direction=firestore.Query.DESCENDING)
        .limit(limit * 3)
        .stream()
    )
    highlights = []
    for doc in docs:
        d = doc.to_dict()
        if d.get("club") != club_id or not d.get("videoUrl"):
            continue
        highlights.append({
            "id": doc.id,
            "court": d.get("court"),
            "claimCode": d.get("claimCode"),
            "videoUrl": d.get("videoUrl"),
            "date": d.get("date"),
            "time": d.get("time"),
        })
        if len(highlights) >= limit:
            break
    return {"highlights": highlights}


def _parse_iso(value: str, name: str) -> datetime:
    # an unencoded "+07:00" arrives as " 07:00" (form decoding turns + into a space)
    value = value.strip().replace(" ", "+")
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(400, f"{name} must be ISO 8601, e.g. 2026-11-03T18:00:00+07:00")
    if dt.tzinfo is None:
        raise HTTPException(400, f"{name} must include a timezone offset, e.g. +07:00")
    return dt


PARTNER_TZ = timezone(timedelta(hours=7))
SIGNED_URL_SECONDS = 48 * 3600  # partners need >= 24h; they re-fetch after expiry


def _signed(r2_key: str | None, fallback: str | None) -> str | None:
    """Time-limited R2 link so partners need the API key to get a playable URL."""
    if r2_key and _r2 is not None:
        return _r2.generate_presigned_url(
            "get_object", Params={"Bucket": R2_BUCKET, "Key": r2_key},
            ExpiresIn=SIGNED_URL_SECONDS,
        )
    return fallback


def _partner_clip(doc_id: str, d: dict, tz) -> dict:
    ended = d["createdAt"].astimezone(tz)
    duration = d.get("durationSeconds") or 0
    updated = d.get("updatedAt") or d["createdAt"]
    return {
        "id": doc_id,
        "club": d.get("club"),
        "court": (d.get("court") or "").removeprefix("court_"),
        "start_at": (ended - timedelta(seconds=duration)).isoformat(timespec="seconds"),
        "end_at": ended.isoformat(timespec="seconds"),
        "duration_seconds": duration,
        "video_url": _signed(d.get("r2Key"), d.get("videoUrl")),
        "thumbnail_url": _signed(d.get("r2ThumbKey"), d.get("thumbnailUrl")),
        "updated_at": updated.astimezone(tz).isoformat(timespec="seconds"),
    }


@app.get("/v1/clips")
def v1_clips(club: str | None = None, court: str | None = None,
             from_: str | None = Query(None, alias="from"), to: str | None = None,
             updated_since: str | None = None, limit: int = 100, cursor: str | None = None):
    """Partner API (Book and Go): clips whose recording overlaps [from, to),
    or everything updated after `updated_since`. `court` takes "3" or
    "court_3". Times come back in the offset of `from` (else +07:00).
    Pass `next_cursor` back as `cursor` to get the next page."""
    if not (from_ and to) and not updated_since:
        raise HTTPException(400, "from and to (or updated_since) are required")
    start = _parse_iso(from_, "from") if from_ else None
    end = _parse_iso(to, "to") if to else None
    since = _parse_iso(updated_since, "updated_since") if updated_since else None
    if (start is None) != (end is None):
        raise HTTPException(400, "from and to must be given together")
    if start and end <= start:
        raise HTTPException(400, "to must be after from")
    limit = max(1, min(limit, 500))
    court_id = None
    if court:
        court_id = court if court.startswith("court_") else f"court_{court}"
    if _firestore_db is None:
        return {"clips": [], "next_cursor": None}

    # createdAt marks the clip's end; widen the lower bound by the clip length
    # so a clip that started before `from` but ends inside the window counts.
    # Single-field range + order on createdAt needs no composite index;
    # club/court are filtered here, as in api_highlights.
    collection = _firestore_db.collection(FIRESTORE_COLLECTION)
    lower = max(t for t in (start, since) if t is not None)
    query = collection.where(filter=firestore.FieldFilter("createdAt", ">", lower))
    if end:
        clip_len = timedelta(seconds=CFG["system"]["clip_seconds"])
        query = query.where(filter=firestore.FieldFilter("createdAt", "<", end + clip_len))
    query = query.order_by("createdAt").order_by("__name__")
    if cursor:
        last = collection.document(cursor).get()
        if not last.exists:
            raise HTTPException(400, "cursor is invalid or expired")
        query = query.start_after(last)

    out_tz = (start or since).tzinfo or PARTNER_TZ
    clips = []
    last_id = None
    has_more = False
    for doc in query.stream():
        d = doc.to_dict()
        if not d.get("videoUrl") or d.get("source") == "seed":
            continue
        if club and d.get("club") != club:
            continue
        if court_id and d.get("court") != court_id:
            continue
        duration = timedelta(seconds=d.get("durationSeconds") or 0)
        if end and d["createdAt"] - duration >= end:
            continue
        if len(clips) == limit:
            has_more = True
            break
        clips.append(_partner_clip(doc.id, d, out_tz))
        last_id = doc.id
    return {"clips": clips, "next_cursor": last_id if has_more else None}


@app.get("/v1/clips/{clip_id}")
def v1_clip(clip_id: str):
    if _firestore_db is None:
        raise HTTPException(404, "clip not found")
    snap = _firestore_db.collection(FIRESTORE_COLLECTION).document(clip_id).get()
    d = snap.to_dict() if snap.exists else None
    if not d or not d.get("videoUrl") or d.get("source") == "seed":
        raise HTTPException(404, "clip not found")
    return _partner_clip(snap.id, d, PARTNER_TZ)


@app.get("/api/status")
def api_status():
    """Lightweight heartbeat the page polls to show the server is alive."""
    branch = CFG.get("branch", {})
    return {
        "ok": True,
        "time": time.time(),
        "cameras": len([c for c in CFG.get("cameras", []) if c.get("enabled")]),
        "branchId": branch.get("id"),
        "branchName": branch.get("name"),
        "ingestEnabled": INGEST_ENABLED,
        "ingestPending": ingest_pending(),  # clips not yet registered with the central API
    }


@app.post("/api/trigger")
def api_trigger(req: TriggerReq, request: Request):
    """
    One endpoint for ALL buttons — on-screen, phone, and the real ESP32 in the
    court. Responds immediately with a claim code (fast button feedback);
    cutting the clip, uploading it, and writing Firestore all happen in a
    background thread so the button doesn't wait on any of that.
    """
    # record WHO pressed: ESP32 sends a token, the on-screen/phone pages don't.
    # Logged for every attempt (including rejected ones) so a "ghost" trigger
    # can be traced to a device IP and a bouncing button shows up as a burst.
    src_ip = request.client.host if request.client else "?"
    src_kind = "esp32/token" if req.token is not None else "web/no-token"
    src_ua = (request.headers.get("user-agent") or "-")[:80]
    log.info("trigger request court=%s from=%s kind=%s ua=%s", req.court, src_ip, src_kind, src_ua)

    courts = CFG.get("courts", {})
    court = courts.get(req.court)
    if not court:
        raise HTTPException(404, f"unknown court: {req.court}")

    # on-screen/phone buttons send no token (see the IP check below); a real ESP32 court button sends one, and if it's
    # wrong it's rejected rather than silently treated as anonymous — catches
    # a misconfigured or spoofed device without breaking the tokenless flow
    if req.token is not None and req.token != court.get("button_token"):
        raise HTTPException(403, "invalid button token")

    # tokenless (on-screen) presses are only trusted from the server PC itself
    # or from IPs listed in system.trigger_allow_ips — otherwise anyone on the
    # same WiFi (e.g. a guest phone opening http://<pc>:8000) could fire clips
    if req.token is None:
        allowed = {"127.0.0.1", "::1", "localhost"}
        allowed.update(str(ip).strip() for ip in (CFG["system"].get("trigger_allow_ips") or []))
        if src_ip not in allowed:
            log.warning("trigger REJECTED court=%s from=%s: no token and IP not in trigger_allow_ips",
                        req.court, src_ip)
            raise HTTPException(403, "this device is not allowed to capture (no button token)")

    # refuse up front if the camera hasn't buffered a full clip yet (just
    # started / restarted) — otherwise the button says "captured" but the
    # background cut finds nothing and the claim code leads nowhere
    cam_id = court.get("primary_cam")
    if cam_id:
        seg_seconds = CFG["system"]["segment_seconds"]
        needed = -(-CFG["system"]["clip_seconds"] // seg_seconds) + 1  # +1: newest is still being written
        have = len(list((Path(CFG["system"]["buffer_dir"]) / cam_id).glob("seg*.mp4")))
        if have < needed:
            raise HTTPException(409, f"camera warming up: wait {(needed - have) * seg_seconds}s")

    now = time.time()
    cooldown = CFG["system"]["cooldown_seconds"]
    since = now - _last_trigger.get(req.court, 0)
    if since < cooldown:
        remain = cooldown - since
        raise HTTPException(429, f"cooldown: wait {remain:.0f}s")

    _last_trigger[req.court] = now
    claim = f"{int(now) % 10000:04d}"
    log.info("TRIGGER court=%s  cam=%s  claim=%s  from=%s kind=%s", req.court, cam_id, claim, src_ip, src_kind)

    if cam_id:
        threading.Thread(
            target=process_clip, args=(cam_id, req.court, claim), daemon=True,
        ).start()
    else:
        log.warning("claim %s: court %s has no primary_cam configured", claim, req.court)

    return {"ok": True, "court": req.court, "claimCode": claim}


# ---- helpers --------------------------------------------------------------
def lan_ip() -> str:
    """Best-effort LAN IP so we can print a URL your phone can open."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def main():
    import uvicorn

    port = CFG["system"].get("http_port", 8000)
    ip = lan_ip()
    log.info("=" * 56)
    log.info("KROSS Replay server starting")
    log.info("  on this machine : http://localhost:%d", port)
    log.info("  from your phone : http://%s:%d/m   (same WiFi)", ip, port)
    log.info("=" * 56)
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="warning")


if __name__ == "__main__":
    main()
