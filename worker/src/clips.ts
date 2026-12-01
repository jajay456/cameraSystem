import { ClipRow, Env, HttpError, detail } from "./env";
import { signedUrl } from "./presign";
import { BANGKOK_OFFSET_MIN, ParsedTime, formatIso, parseIso } from "./time";

/** FastAPI takes the LAST value when a query param is repeated. */
function param(q: URLSearchParams, name: string): string | null {
  const all = q.getAll(name);
  return all.length ? all[all.length - 1] : null;
}

/** "court_3" and "3" both mean court "3" (stored without the prefix). */
export function normalizeCourt(court: string): string {
  return court.startsWith("court_") ? court.slice("court_".length) : court;
}

/**
 * Max clips per page. The old API allowed 500; on the Workers Free plan
 * (10 ms CPU) signing 2 URLs x 500 clips can exceed the limit, so pages are
 * capped at 200. Callers asking for more just get next_cursor sooner.
 */
export const MAX_LIMIT = 200;

/** FastAPI's 422 body for a non-integer `limit`, so error handling stays identical. */
function parseLimit(raw: string | null): number {
  if (raw === null) return 100;
  if (!/^\s*[+-]?\d+\s*$/.test(raw)) {
    throw new HttpError(422, {
      detail: [{
        type: "int_parsing",
        loc: ["query", "limit"],
        msg: "Input should be a valid integer, unable to parse string as an integer",
        input: raw,
      }],
    });
  }
  return Math.max(1, Math.min(parseInt(raw, 10), MAX_LIMIT));
}

/** Same field names, order, types and formats as _partner_clip() in the old API. */
async function toPartnerClip(env: Env, row: ClipRow, offsetMin: number) {
  const [video_url, thumbnail_url] = await Promise.all([
    signedUrl(env, row.r2_key, row.video_url),
    signedUrl(env, row.r2_thumb_key, row.thumbnail_url),
  ]);
  return {
    id: row.id,
    club: row.club,
    court: normalizeCourt(row.court ?? ""),
    start_at: formatIso(row.start_ms, offsetMin),
    end_at: formatIso(row.end_ms, offsetMin),
    duration_seconds: row.duration_seconds,
    video_url,
    thumbnail_url,
    updated_at: formatIso(row.updated_ms, offsetMin),
  };
}

/**
 * GET /v1/clips — clips whose recording overlaps [from, to), or everything
 * after `updated_since`. club and court are optional filters. Pass
 * next_cursor back as `cursor` for the next page.
 */
export async function listClips(url: URL, env: Env): Promise<unknown> {
  const q = url.searchParams;
  // empty strings count as "not given", like Python's truthiness checks
  const fromRaw = param(q, "from") || null;
  const toRaw = param(q, "to") || null;
  const sinceRaw = param(q, "updated_since") || null;
  const club = param(q, "club") || null;
  const court = param(q, "court") || null;
  const cursor = param(q, "cursor") || null;
  const limit = parseLimit(param(q, "limit")); // FastAPI validates params before the body runs

  if (!(fromRaw && toRaw) && !sinceRaw) throw detail(400, "from and to (or updated_since) are required");
  const start: ParsedTime | null = fromRaw ? parseIso(fromRaw, "from") : null;
  const end: ParsedTime | null = toRaw ? parseIso(toRaw, "to") : null;
  const since: ParsedTime | null = sinceRaw ? parseIso(sinceRaw, "updated_since") : null;
  if ((start === null) !== (end === null)) throw detail(400, "from and to must be given together");
  if (start && end && end.ms <= start.ms) throw detail(400, "to must be after from");

  const lower = Math.max(start?.ms ?? -Infinity, since?.ms ?? -Infinity);
  const where: string[] = ["end_ms > ?", "(r2_key IS NOT NULL OR video_url IS NOT NULL)"];
  const binds: (string | number)[] = [lower];
  if (end) {
    where.push("start_ms < ?"); // overlaps the window: starts before `to`, ends after `from`
    binds.push(end.ms);
  }
  if (club) {
    where.push("club = ?");
    binds.push(club);
  }
  if (court) {
    where.push("court = ?");
    binds.push(normalizeCourt(court));
  }
  if (cursor) {
    const last = await env.DB.prepare("SELECT end_ms FROM clips WHERE id = ?").bind(cursor).first<{ end_ms: number }>();
    if (!last) throw detail(400, "cursor is invalid or expired");
    where.push("(end_ms > ? OR (end_ms = ? AND id > ?))");
    binds.push(last.end_ms, last.end_ms, cursor);
  }

  const sql = `SELECT * FROM clips WHERE ${where.join(" AND ")} ORDER BY end_ms, id LIMIT ?`;
  const { results } = await env.DB.prepare(sql).bind(...binds, limit + 1).all<ClipRow>();
  const hasMore = results.length > limit;
  const page = results.slice(0, limit);

  // times come back in the offset of `from` (else updated_since), as before
  const offsetMin = (start ?? since)?.offsetMin ?? BANGKOK_OFFSET_MIN;
  const clips = await Promise.all(page.map((row) => toPartnerClip(env, row, offsetMin)));
  return { clips, next_cursor: hasMore ? page[page.length - 1].id : null };
}

/** GET /v1/clips/{id} */
export async function getClip(id: string, env: Env): Promise<unknown> {
  const row = await env.DB.prepare(
    "SELECT * FROM clips WHERE id = ? AND (r2_key IS NOT NULL OR video_url IS NOT NULL)",
  ).bind(id).first<ClipRow>();
  if (!row) throw detail(404, "clip not found");
  return toPartnerClip(env, row, BANGKOK_OFFSET_MIN);
}
