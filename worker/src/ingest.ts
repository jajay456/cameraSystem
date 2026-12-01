import { requireIngestToken } from "./auth";
import { Env, detail } from "./env";
import { normalizeCourt } from "./clips";
import { parseIso } from "./time";

const MAX_BODY_BYTES = 16 * 1024;
const SAFE_SEGMENT = /^[A-Za-z0-9_-]{1,64}$/;

function str(body: Record<string, unknown>, name: string, opts: { required?: boolean; max?: number } = {}): string | null {
  const v = body[name];
  if (v === undefined || v === null || v === "") {
    if (opts.required) throw detail(422, `${name} is required`);
    return null;
  }
  if (typeof v !== "string") throw detail(422, `${name} must be a string`);
  if (v.length > (opts.max ?? 512)) throw detail(422, `${name} is too long`);
  return v;
}

function r2Key(body: Record<string, unknown>, name: string, club: string, ext: string): string | null {
  const key = str(body, name);
  if (key === null) return null;
  if (!key.startsWith(`kross/${club}/`) || key.includes("..") || key.includes("//") || !key.endsWith(ext)) {
    throw detail(422, `${name} must look like kross/${club}/.../*${ext}`);
  }
  return key;
}

function httpsUrl(body: Record<string, unknown>, name: string): string | null {
  const v = str(body, name, { max: 2048 });
  if (v === null) return null;
  if (!/^https:\/\//.test(v)) throw detail(422, `${name} must be an https URL`);
  return v;
}

/**
 * POST /v1/ingest/clips — a branch PC registers one uploaded clip.
 * Idempotent: the PC's retry queue may send the same id again; it just
 * updates the row. A token can only write rows for its own club.
 */
export async function ingestClip(req: Request, env: Env): Promise<unknown> {
  const tokenClub = await requireIngestToken(req, env);

  const length = Number(req.headers.get("content-length") ?? "0");
  if (length > MAX_BODY_BYTES) throw detail(413, "body too large");
  const text = await req.text();
  if (text.length > MAX_BODY_BYTES) throw detail(413, "body too large");
  let body: Record<string, unknown>;
  try {
    const parsed = JSON.parse(text) as unknown;
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) throw new Error();
    body = parsed as Record<string, unknown>;
  } catch {
    throw detail(400, "body must be a JSON object");
  }

  const id = str(body, "id", { required: true })!;
  if (!/^[A-Za-z0-9_-]{8,64}$/.test(id)) throw detail(422, "id must be 8-64 characters [A-Za-z0-9_-]");
  const club = str(body, "club", { required: true })!;
  if (club !== tokenClub) throw detail(403, `this token can only write clips for club "${tokenClub}"`);
  const court = normalizeCourt(str(body, "court", { required: true })!);
  if (!SAFE_SEGMENT.test(court)) throw detail(422, "court must be [A-Za-z0-9_-]");

  const endAt = str(body, "end_at", { required: true })!;
  const end = parseIso(endAt, "end_at").ms;
  const now = Date.now();
  if (end > now + 10 * 60_000) throw detail(422, "end_at is in the future (check the branch PC clock)");

  const duration = body.duration_seconds;
  if (typeof duration !== "number" || !Number.isInteger(duration) || duration < 1 || duration > 600) {
    throw detail(422, "duration_seconds must be an integer 1-600");
  }

  const key = r2Key(body, "r2_key", club, ".mp4");
  const thumbKey = r2Key(body, "r2_thumb_key", club, ".jpg");
  const videoUrl = httpsUrl(body, "video_url");
  const thumbUrl = httpsUrl(body, "thumbnail_url");
  if (!key && !videoUrl) throw detail(422, "r2_key or video_url is required");

  // the PC uploads first, then calls this; refuse rows that point at nothing
  if (key && !(await env.BUCKET.head(key))) throw detail(422, `r2_key not found in bucket: ${key}`);

  const result = await env.DB.prepare(
    `INSERT INTO clips (id, club, court, claim_code, camera_id, start_ms, end_ms, duration_seconds,
                        r2_key, r2_thumb_key, video_url, thumbnail_url, source, created_ms, updated_ms)
     VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'branch', ?, ?)
     ON CONFLICT(id) DO UPDATE SET
       court = excluded.court, claim_code = excluded.claim_code, camera_id = excluded.camera_id,
       start_ms = excluded.start_ms, end_ms = excluded.end_ms, duration_seconds = excluded.duration_seconds,
       r2_key = excluded.r2_key, r2_thumb_key = excluded.r2_thumb_key,
       video_url = excluded.video_url, thumbnail_url = excluded.thumbnail_url,
       updated_ms = excluded.updated_ms
     WHERE clips.club = excluded.club`,
  ).bind(
    id, club, court, str(body, "claim_code", { max: 64 }), str(body, "camera_id", { max: 64 }),
    end - duration * 1000, end, duration, key, thumbKey, videoUrl, thumbUrl, now, now,
  ).run();

  if (result.meta.changes === 0) throw detail(409, "id already belongs to another club");
  console.log(`ingest club=${club} court=${court} id=${id} key=${key}`);
  return { ok: true, id };
}
