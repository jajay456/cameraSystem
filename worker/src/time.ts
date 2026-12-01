import { detail } from "./env";

export interface ParsedTime {
  ms: number;        // epoch milliseconds
  offsetMin: number; // the caller's UTC offset, reused when formatting output
}

// Accepts what Python's datetime.fromisoformat (3.11) accepts in practice:
// 2026-11-22T11:00:00+07:00, 2026-11-22T11:00+07:00, ...T11:00:00.123Z,
// basic form 20261122T110000+0700. Date-only or no offset -> "must include
// a timezone offset", like the old API.
const ISO =
  /^(\d{4})-?(\d{2})-?(\d{2})(?:[Tt](\d{2})(?::?(\d{2})(?::?(\d{2})(?:[.,](\d{1,9}))?)?)?)?(Z|z|[+-]\d{2}(?::?\d{2})?)?$/;

/** Same rules and messages as _parse_iso() in the old app/main.py. */
export function parseIso(raw: string, name: string): ParsedTime {
  // an unencoded "+07:00" arrives as " 07:00" (form decoding turns + into a space)
  const value = raw.trim().replace(/ /g, "+");
  const bad = detail(400, `${name} must be ISO 8601, e.g. 2026-11-03T18:00:00+07:00`);
  const m = ISO.exec(value);
  if (!m) throw bad;
  const [, y, mo, d, h, mi, s, frac, tz] = m;
  if (h === undefined && tz !== undefined) throw bad; // "2026-11-22+07:00" is not valid
  const year = +y, month = +mo, day = +d;
  const hour = h ? +h : 0, minute = mi ? +mi : 0, second = s ? +s : 0;
  const ms = frac ? Math.floor(+`0.${frac}` * 1000) : 0;
  if (month < 1 || month > 12 || hour > 23 || minute > 59 || second > 59) throw bad;
  const local = Date.UTC(year, month - 1, day, hour, minute, second, ms);
  const check = new Date(local);
  if (check.getUTCFullYear() !== year || check.getUTCMonth() !== month - 1 || check.getUTCDate() !== day) {
    throw bad; // e.g. Feb 30
  }
  if (tz === undefined) throw detail(400, `${name} must include a timezone offset, e.g. +07:00`);

  let offsetMin = 0;
  if (tz !== "Z" && tz !== "z") {
    const digits = tz.slice(1).replace(":", "");
    const oh = +digits.slice(0, 2);
    const om = digits.length > 2 ? +digits.slice(2, 4) : 0;
    if (oh > 23 || om > 59) throw bad;
    offsetMin = (tz[0] === "-" ? -1 : 1) * (oh * 60 + om);
  }
  return { ms: local - offsetMin * 60_000, offsetMin };
}

const pad = (n: number) => String(n).padStart(2, "0");

/** Python's dt.astimezone(tz).isoformat(timespec="seconds"): 2026-11-22T11:38:02+07:00 */
export function formatIso(epochMs: number, offsetMin: number): string {
  // truncate (not round) to whole seconds, like timespec="seconds"
  const t = new Date(Math.floor(epochMs / 1000) * 1000 + offsetMin * 60_000);
  const sign = offsetMin < 0 ? "-" : "+";
  const abs = Math.abs(offsetMin);
  return (
    `${t.getUTCFullYear()}-${pad(t.getUTCMonth() + 1)}-${pad(t.getUTCDate())}` +
    `T${pad(t.getUTCHours())}:${pad(t.getUTCMinutes())}:${pad(t.getUTCSeconds())}` +
    `${sign}${pad(Math.floor(abs / 60))}:${pad(abs % 60)}`
  );
}

export const BANGKOK_OFFSET_MIN = 7 * 60;
