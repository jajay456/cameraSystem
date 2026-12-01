import { Env } from "./env";

const BATCH = 200;      // rows per round
const MAX_ROUNDS = 25;  // <= 5000 clips per cron run; the rest go next run
const D1_PARAMS = 90;   // D1 allows 100 bound parameters per statement

interface Expired {
  id: string;
  club: string;
  r2_key: string | null;
  r2_thumb_key: string | null;
  created_ms: number;
}

function chunks<T>(arr: T[], size: number): T[][] {
  const out: T[][] = [];
  for (let i = 0; i < arr.length; i += size) out.push(arr.slice(i, i + size));
  return out;
}

/**
 * Deletes clips older than RETENTION_DAYS: the R2 video + thumbnail first,
 * then the D1 row (if an R2 delete throws, the row stays and is retried
 * next run). Replaces the per-branch cleanup that used to run on every PC.
 *
 * Dry run (CLEANUP_DRY_RUN != "false") only logs what would be deleted.
 */
export async function runCleanup(env: Env, now = Date.now()) {
  const days = Number(env.RETENTION_DAYS || "15");
  if (!Number.isFinite(days) || days < 1) {
    console.error(`cleanup: RETENTION_DAYS=${env.RETENTION_DAYS} is invalid; refusing to run`);
    return { dryRun: true, cutoff: null, rows: 0, objects: 0 };
  }
  const dryRun = env.CLEANUP_DRY_RUN !== "false";
  const cutoff = now - days * 86_400_000;
  const cutoffIso = new Date(cutoff).toISOString();

  if (dryRun) {
    const count = await env.DB.prepare("SELECT COUNT(*) AS n FROM clips WHERE created_ms < ?")
      .bind(cutoff).first<{ n: number }>();
    const { results } = await env.DB.prepare(
      "SELECT id, club, r2_key, r2_thumb_key, created_ms FROM clips WHERE created_ms < ? ORDER BY created_ms LIMIT 20",
    ).bind(cutoff).all<Expired>();
    console.log(`cleanup DRY RUN: ${count?.n ?? 0} clip(s) older than ${days} days (before ${cutoffIso}) would be deleted`);
    for (const r of results) {
      console.log(`  would delete id=${r.id} club=${r.club} created=${new Date(r.created_ms).toISOString()} ` +
        `r2=${r.r2_key ?? "-"} thumb=${r.r2_thumb_key ?? "-"}`);
    }
    return { dryRun, cutoff: cutoffIso, rows: count?.n ?? 0, objects: 0 };
  }

  let rows = 0;
  let objects = 0;
  for (let round = 0; round < MAX_ROUNDS; round++) {
    const { results } = await env.DB.prepare(
      "SELECT id, club, r2_key, r2_thumb_key, created_ms FROM clips WHERE created_ms < ? ORDER BY created_ms LIMIT ?",
    ).bind(cutoff, BATCH).all<Expired>();
    if (!results.length) break;

    const ids = results.map((r) => r.id);
    let keys = [...new Set(results.flatMap((r) => [r.r2_key, r.r2_thumb_key]).filter((k): k is string => !!k))];

    // never delete an object a row we are KEEPING still points at
    const stillUsed = new Set<string>();
    for (const part of chunks(keys, D1_PARAMS / 2)) {
      const marks = part.map(() => "?").join(",");
      const { results: used } = await env.DB.prepare(
        `SELECT r2_key AS k FROM clips WHERE created_ms >= ? AND r2_key IN (${marks})
         UNION SELECT r2_thumb_key AS k FROM clips WHERE created_ms >= ? AND r2_thumb_key IN (${marks})`,
      ).bind(cutoff, ...part, cutoff, ...part).all<{ k: string }>();
      used.forEach((u) => stillUsed.add(u.k));
    }
    if (stillUsed.size) {
      console.warn(`cleanup: keeping ${stillUsed.size} object(s) still used by newer rows`);
      keys = keys.filter((k) => !stillUsed.has(k));
    }

    for (const part of chunks(keys, 1000)) await env.BUCKET.delete(part);
    objects += keys.length;

    for (const part of chunks(ids, D1_PARAMS)) {
      await env.DB.prepare(`DELETE FROM clips WHERE id IN (${part.map(() => "?").join(",")})`).bind(...part).run();
    }
    rows += ids.length;
    if (results.length < BATCH) break;
  }
  console.log(`cleanup: deleted ${rows} row(s) and ${objects} R2 object(s) older than ${days} days (before ${cutoffIso})`);
  return { dryRun, cutoff: cutoffIso, rows, objects };
}
