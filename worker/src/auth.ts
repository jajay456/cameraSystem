import { Env, HttpError } from "./env";

const enc = new TextEncoder();

async function digest(s: string): Promise<ArrayBuffer> {
  return crypto.subtle.digest("SHA-256", enc.encode(s));
}

const parsedCache = new Map<string, Record<string, string>>();

/** Secrets are JSON objects {"name": "secret"}; parse once per isolate. */
function parseSecretMap(raw: string | undefined, secretName: string): Record<string, string> {
  if (!raw) return {};
  let map = parsedCache.get(raw);
  if (!map) {
    try {
      const obj = JSON.parse(raw) as unknown;
      if (!obj || typeof obj !== "object" || Array.isArray(obj)) throw new Error("not an object");
      map = {};
      for (const [k, v] of Object.entries(obj)) {
        if (typeof v === "string" && v.trim()) map[k] = v.trim();
      }
    } catch (e) {
      console.error(`${secretName} is not valid JSON {"name":"value"}: ${(e as Error).message}`);
      map = {};
    }
    parsedCache.set(raw, map);
  }
  return map;
}

/**
 * Returns the name whose secret equals `presented`, or null. Compares SHA-256
 * digests with timingSafeEqual and always checks every entry, so timing does
 * not reveal which key (or how much of it) matched.
 */
async function matchSecret(presented: string, map: Record<string, string>): Promise<string | null> {
  if (!presented) return null;
  const got = await digest(presented);
  let found: string | null = null;
  for (const [name, secret] of Object.entries(map)) {
    const want = await digest(secret);
    if (crypto.subtle.timingSafeEqual(got, want) && found === null) found = name;
  }
  return found;
}

/** Same header rules as the old api-gateway.py: "Bearer <key>", else x-api-key. */
export function presentedKey(req: Request): string {
  const auth = req.headers.get("authorization") ?? "";
  if (auth.toLowerCase().startsWith("bearer ")) return auth.slice(7).trim();
  return (req.headers.get("x-api-key") ?? "").trim();
}

/** Read access for the app / partners. Returns the consumer name (for logs). */
export async function requireApiKey(req: Request, env: Env): Promise<string> {
  const name = await matchSecret(presentedKey(req), parseSecretMap(env.API_KEYS, "API_KEYS"));
  if (!name) throw new HttpError(401, { error: "A valid API key is required" });
  return name;
}

/** Write access for a branch PC. Returns the club id the token belongs to. */
export async function requireIngestToken(req: Request, env: Env): Promise<string> {
  const club = await matchSecret(presentedKey(req), parseSecretMap(env.INGEST_TOKENS, "INGEST_TOKENS"));
  if (!club) throw new HttpError(401, { error: "A valid ingest token is required" });
  return club;
}
