/**
 * KROSS Highlight API — central Cloudflare Worker for every branch.
 *
 *   GET|HEAD /v1/clips            list clips (same contract as the old tunnel API)
 *   GET|HEAD /v1/clips/{id}       one clip
 *   GET|HEAD /api/status          liveness
 *   POST     /v1/ingest/clips     branch PCs register an uploaded clip (ingest token)
 *   cron                          delete clips older than RETENTION_DAYS
 */
import { requireApiKey } from "./auth";
import { getClip, listClips } from "./clips";
import { Env, HttpError } from "./env";
import { ingestClip } from "./ingest";
import { runCleanup } from "./cleanup";

/** Sent on every response (incl. errors, HEAD, OPTIONS) so you can tell old from new. */
function corsHeaders(env: Env): Record<string, string> {
  return {
    "x-served-by": "kross-worker",
    "Access-Control-Allow-Origin": env.CORS_ALLOW_ORIGIN || "*",
    "Access-Control-Expose-Headers": "x-served-by",
    "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
    "Access-Control-Allow-Headers": "Authorization, X-API-Key, Content-Type",
    "Access-Control-Max-Age": "86400",
  };
}

function json(env: Env, status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", "Cache-Control": "no-store", ...corsHeaders(env) },
  });
}

async function route(req: Request, env: Env): Promise<Response> {
  const url = new URL(req.url);
  const method = req.method === "HEAD" ? "GET" : req.method;

  if (req.method === "OPTIONS") return new Response(null, { status: 204, headers: corsHeaders(env) });

  // branch write path: its own token, never an app/partner key
  if (url.pathname === "/v1/ingest/clips") {
    if (method !== "POST") return json(env, 405, { detail: "Method Not Allowed" });
    return json(env, 200, await ingestClip(req, env));
  }

  // like api-gateway.py: key check first, then only /v1/* and /api/* exist
  const consumer = await requireApiKey(req, env);
  let path = url.pathname;
  let i = path.indexOf("/v1/");
  if (i < 0) i = path.lastIndexOf("/api/");
  if (i < 0) return json(env, 404, { error: "Only /api and /v1 endpoints are exposed" });
  path = path.slice(i);

  const known = path === "/v1/clips" || path === "/v1/clips/" || /^\/v1\/clips\/[^/]+$/.test(path) || path === "/api/status";
  if (!known) return json(env, 404, { detail: "Not Found" });
  if (method !== "GET") return json(env, 405, { detail: "Method Not Allowed" });

  if (path === "/api/status") return json(env, 200, { ok: true, time: Date.now() / 1000, service: "kross-highlight-api" });
  if (path === "/v1/clips" || path === "/v1/clips/") {
    const body = await listClips(url, env);
    console.log(`list consumer=${consumer} ${url.search}`);
    return json(env, 200, body);
  }
  return json(env, 200, await getClip(decodeURIComponent(path.slice("/v1/clips/".length)), env));
}

export default {
  async fetch(req: Request, env: Env): Promise<Response> {
    let res: Response;
    try {
      res = await route(req, env);
    } catch (e) {
      if (e instanceof HttpError) {
        res = json(env, e.status, e.body);
      } else {
        console.error("unhandled error", e);
        res = json(env, 500, { detail: "Internal Server Error" });
      }
    }
    // HEAD: same status and headers as GET, no body (the old server returned 501)
    return req.method === "HEAD" ? new Response(null, { status: res.status, headers: res.headers }) : res;
  },

  async scheduled(_event: ScheduledController, env: Env, ctx: ExecutionContext): Promise<void> {
    ctx.waitUntil(runCleanup(env).then(() => undefined));
  },
} satisfies ExportedHandler<Env>;
