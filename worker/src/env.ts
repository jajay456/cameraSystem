export interface Env {
  DB: D1Database;
  BUCKET: R2Bucket;

  // [vars] in wrangler.toml
  R2_BUCKET: string;
  R2_ACCOUNT_ID: string;
  SIGNED_URL_SECONDS: string;
  CORS_ALLOW_ORIGIN: string;
  RETENTION_DAYS: string;
  CLEANUP_DRY_RUN: string;

  // secrets (`wrangler secret put`)
  R2_ACCESS_KEY_ID?: string;
  R2_SECRET_ACCESS_KEY?: string;
  API_KEYS?: string;      // JSON {"consumer name": "key"}
  INGEST_TOKENS?: string; // JSON {"club id": "token"}
}

/** An error that becomes a JSON response with this exact status and body. */
export class HttpError extends Error {
  constructor(public status: number, public body: unknown) {
    super(typeof body === "object" ? JSON.stringify(body) : String(body));
  }
}

/** FastAPI-style error: {"detail": "..."} — what the old API returned for 4xx. */
export function detail(status: number, message: string): HttpError {
  return new HttpError(status, { detail: message });
}

export interface ClipRow {
  id: string;
  club: string;
  court: string;
  claim_code: string | null;
  camera_id: string | null;
  start_ms: number;
  end_ms: number;
  duration_seconds: number;
  r2_key: string | null;
  r2_thumb_key: string | null;
  video_url: string | null;
  thumbnail_url: string | null;
  source: string;
  created_ms: number;
  updated_ms: number;
}
