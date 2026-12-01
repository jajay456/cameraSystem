# KROSS Highlight API — Cloudflare Worker

Deploy / switch-over / rollback steps: see [RUNBOOK.th.md](RUNBOOK.th.md).

One central API for every branch. Branch PCs only record, upload to R2 and
register each clip here; nothing on a branch PC serves the API.

```
App / partners ──GET /v1/clips──▶ Worker ──▶ D1 (clip metadata)
                                    │ └──▶ presigned R2 URLs (48 h)
Branch PC ──upload──▶ R2 kross-clips
          └─POST /v1/ingest/clips (per-branch token)──▶ Worker ──▶ D1
Cron 03:00 Bangkok ──▶ delete clips older than RETENTION_DAYS (R2 + D1)
```

| Endpoint | Auth | Notes |
|---|---|---|
| `GET/HEAD /v1/clips` | API key | Same contract as the old tunnel API: `club`, `court`, `from`, `to`, `updated_since`, `limit`, `cursor` |
| `GET/HEAD /v1/clips/{id}` | API key | |
| `GET/HEAD /api/status` | API key | `{"ok":true,...}` |
| `POST /v1/ingest/clips` | ingest token | Branch PCs only; a token can write only its own club |

API key: `Authorization: Bearer <key>` or `x-api-key: <key>`.
Errors: 401 `{"error":...}`, 4xx `{"detail":...}` (same as before).
Every response carries `x-served-by: kross-worker` (the old tunnel API doesn't),
so `curl -sI` shows which backend answered.

**Page size:** `limit` defaults to 100 and is capped at **200** (the old API
allowed 500). We're on the Workers Free plan (10 ms CPU per request), and each
clip needs 2 signed URLs. A caller asking for more just gets `next_cursor`
sooner and follows it, so pagination stays correct. To raise the cap, move to
Workers Paid and change `MAX_LIMIT` in `src/clips.ts`.

## One-time setup

```bash
cd worker
npm install
npx wrangler login

# 1. D1 database — copy the printed database_id into wrangler.toml
npx wrangler d1 create kross-clips
npm run migrate:remote

# 2. Secrets (each command prompts for the value; nothing is stored in git)
#    Generate random values with:  openssl rand -hex 32
npx wrangler secret put R2_ACCESS_KEY_ID        # R2 S3 token, read access is enough for signing
npx wrangler secret put R2_SECRET_ACCESS_KEY
npx wrangler secret put API_KEYS                # {"kross-app":"<key>","bookandgo":"<key>","test":"<key>"}
npx wrangler secret put INGEST_TOKENS           # {"onnut":"<token>","asoke":"<token>",...}

# 3. Deploy to *.workers.dev (api.krosshighlight.com is NOT touched)
npm run deploy
```

To reuse today's keys so the app keeps working unchanged, put the current
`API_KEY` / `TEST_API_KEY` / `PARTNER_API_KEYS` values from the Onnut PC's
`.env` into `API_KEYS` with one name each.

**Revoke one consumer:** run `wrangler secret put API_KEYS` again without that
entry. **New branch:** add `"<club>":"<token>"` to `INGEST_TOKENS` and put
the same token in that PC's `.env` as `KROSS_INGEST_TOKEN`.

## Backfill existing clips from Firestore

Read-only on Firestore. Produces a SQL file and a report; nothing is written
to D1 until you run the second command.

```bash
# from the repo root
.venv/bin/python worker/scripts/backfill.py            # add --end-at created for byte-identical comparisons
cat worker/backfill-out/overwritten.csv                 # older docs whose R2 file was overwritten (not migrated)
cd worker && npx wrangler d1 execute kross-clips --remote --file backfill-out/backfill.sql
```

Safe to re-run: existing rows (e.g. written by branch PCs during dual-write)
are never overwritten.

## Expired-clip cleanup (cron)

Runs daily at 03:00 Bangkok. Deletes the R2 video + thumbnail, then the D1
row, for clips older than `RETENTION_DAYS` (15, same as the branch's old `CLIP_RETENTION_DAYS`). It never deletes an R2
object that a newer row still points at.

It starts in **dry-run** (`CLEANUP_DRY_RUN = "true"` in `wrangler.toml`): it
only logs what it would delete. Watch it with `npx wrangler tail`, or in
Dashboard → Workers → kross-highlight-api → Logs. When the list looks
right, set `CLEANUP_DRY_RUN = "false"` and `npm run deploy`.

## Local development

```bash
cp .dev.vars.example .dev.vars          # fill in test values
npm run migrate:local
npx wrangler dev --test-scheduled
curl -H "Authorization: Bearer <key from .dev.vars>" \
  "http://127.0.0.1:8787/v1/clips?club=onnut&court=1&from=2026-11-22T11:00:00%2B07:00&to=2026-11-22T12:00:00%2B07:00"
curl "http://127.0.0.1:8787/__scheduled?cron=0+20+*+*+*"   # run the cleanup once
```

`npm run typecheck` checks the TypeScript.
