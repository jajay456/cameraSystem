-- Clip metadata for every branch. One row per highlight clip.
-- Times are epoch milliseconds (UTC). The API formats them in the caller's
-- offset (+07:00 by default).
CREATE TABLE IF NOT EXISTS clips (
  id               TEXT    PRIMARY KEY,          -- same id as the Firestore doc during dual-write
  club             TEXT    NOT NULL,             -- "onnut", "asoke", ...
  court            TEXT    NOT NULL,             -- API form: "1" (Firestore stored "court_1")
  claim_code       TEXT,
  camera_id        TEXT,
  start_ms         INTEGER NOT NULL,             -- end_ms - duration_seconds * 1000
  end_ms           INTEGER NOT NULL,             -- when the footage ends
  duration_seconds INTEGER NOT NULL,
  r2_key           TEXT,                         -- signed into video_url when set
  r2_thumb_key     TEXT,
  video_url        TEXT,                         -- fallback (old Cloudinary clips)
  thumbnail_url    TEXT,
  source           TEXT    NOT NULL DEFAULT 'branch', -- 'branch' | 'backfill'
  created_ms       INTEGER NOT NULL,             -- when the row was written; retention uses this
  updated_ms       INTEGER NOT NULL
);

-- /v1/clips?club=&court=&from=&to=  (the main query)
CREATE INDEX IF NOT EXISTS idx_clips_club_court_end ON clips (club, court, end_ms, id);
-- /v1/clips without club, or updated_since only
CREATE INDEX IF NOT EXISTS idx_clips_end ON clips (end_ms, id);
-- retention cron
CREATE INDEX IF NOT EXISTS idx_clips_created ON clips (created_ms);
