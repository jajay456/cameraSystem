import { AwsClient } from "aws4fetch";
import { Env } from "./env";

let cached: { id: string; client: AwsClient } | null = null;

function client(env: Env): AwsClient | null {
  if (!env.R2_ACCESS_KEY_ID || !env.R2_SECRET_ACCESS_KEY) return null;
  if (cached?.id !== env.R2_ACCESS_KEY_ID) {
    cached = {
      id: env.R2_ACCESS_KEY_ID,
      client: new AwsClient({
        accessKeyId: env.R2_ACCESS_KEY_ID,
        secretAccessKey: env.R2_SECRET_ACCESS_KEY,
        service: "s3",
        region: "auto",
      }),
    };
  }
  return cached.client;
}

/**
 * Presigned GET URL for an R2 object (SigV4 query signing), valid for
 * SIGNED_URL_SECONDS (172800 = 48 h, same as the old API). Falls back to
 * `fallback` (e.g. an old Cloudinary URL) when there is no key, like _signed().
 */
export async function signedUrl(env: Env, key: string | null, fallback: string | null): Promise<string | null> {
  const c = key ? client(env) : null;
  if (!key || !c) {
    if (key) console.error("R2 S3 credentials are not set; returning the unsigned fallback URL");
    return fallback;
  }
  const path = key.split("/").map(encodeURIComponent).join("/");
  const url = new URL(`https://${env.R2_ACCOUNT_ID}.r2.cloudflarestorage.com/${env.R2_BUCKET}/${path}`);
  url.searchParams.set("X-Amz-Expires", env.SIGNED_URL_SECONDS || "172800");
  const signed = await c.sign(new Request(url, { method: "GET" }), { aws: { signQuery: true } });
  return signed.url;
}
