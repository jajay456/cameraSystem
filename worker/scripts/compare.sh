#!/usr/bin/env bash
# Side-by-side check: old tunnel API vs new Worker. Read-only (GET/HEAD only).
#
#   brew install jq   # once
#   OLD=https://api.krosshighlight.com \
#   NEW=https://kross-highlight-api.<subdomain>.workers.dev \
#   KEY=<an API key that is valid on BOTH> \
#   bash worker/scripts/compare.sh ['/v1/clips?...' ...]
#
# Signed URLs always differ (signature + time), so the diff replaces them with
# true/false (present or not) and separately checks that a new URL plays.
set -uo pipefail
: "${OLD:=https://api.krosshighlight.com}"
: "${NEW:?set NEW=https://kross-highlight-api.<subdomain>.workers.dev}"
: "${KEY:?set KEY=<api key valid on both>}"
command -v jq >/dev/null || { echo "needs jq: brew install jq"; exit 1; }

DAY=$(TZ=Asia/Bangkok date +%Y-%m-%d)
if [ $# -gt 0 ]; then
  QUERIES=("$@")
else
  QUERIES=(
    "/v1/clips?club=onnut&court=1&from=${DAY}T00:00:00%2B07:00&to=${DAY}T23:59:59%2B07:00"
    "/v1/clips?club=onnut&from=${DAY}T00:00:00%2B07:00&to=${DAY}T23:59:59%2B07:00"
    "/v1/clips?club=onnut&court=1&from=${DAY}T00:00:00%2B07:00&to=${DAY}T23:59:59%2B07:00&limit=1"
    "/v1/clips?updated_since=${DAY}T00:00:00%2B07:00"
    "/v1/clips?club=onnut"
    "/v1/clips?from=yesterday&to=${DAY}T12:00:00%2B07:00"
    "/v1/clips?from=${DAY}T12:00:00%2B07:00&to=${DAY}T11:00:00%2B07:00"
    "/v1/clips/does-not-exist"
  )
fi

NORMALIZE='def urls: .video_url = (.video_url != null) | .thumbnail_url = (.thumbnail_url != null);
  if type == "object" and has("clips") then .clips |= map(urls)
  elif type == "object" and has("video_url") then urls else . end'

get() { # base path -> "<status>\n<json>"
  curl -s -w '\n%{http_code}' -H "Authorization: Bearer $KEY" "$1$2"
}

fail=0
for q in "${QUERIES[@]}"; do
  o=$(get "$OLD" "$q"); n=$(get "$NEW" "$q")
  os=${o##*$'\n'}; ns=${n##*$'\n'}
  ob=$(printf '%s' "${o%$'\n'*}" | jq -S "$NORMALIZE" 2>/dev/null || printf '%s' "${o%$'\n'*}")
  nb=$(printf '%s' "${n%$'\n'*}" | jq -S "$NORMALIZE" 2>/dev/null || printf '%s' "${n%$'\n'*}")
  if [ "$os" = "$ns" ] && [ "$ob" = "$nb" ]; then
    printf 'SAME  %s  %s\n' "$os" "$q"
  else
    fail=1
    printf 'DIFF  old=%s new=%s  %s\n' "$os" "$ns" "$q"
    diff <(printf '%s\n' "$ob") <(printf '%s\n' "$nb") | sed 's/^/      /' | head -40
  fi
done

echo
echo "--- auth (expect 401 {\"error\":...} on both)"
for b in "$OLD" "$NEW"; do printf '%-60s ' "$b"; curl -s -w ' [%{http_code}]\n' "$b/v1/clips"; done

echo
echo "--- HEAD (old: 501, new: 200) and x-served-by (only new)"
for b in "$OLD" "$NEW"; do
  printf '%-60s ' "$b"
  curl -s -I -H "Authorization: Bearer $KEY" "$b${QUERIES[0]}" | tr -d '\r' \
    | awk 'NR==1{s=$2} tolower($1)=="x-served-by:"{x=$2} END{print s, (x?x:"(no x-served-by)")}'
done

echo
echo "--- a signed video URL from the NEW API actually plays (expect 206 video/mp4)"
url=$(curl -s -H "Authorization: Bearer $KEY" "$NEW${QUERIES[0]}" | jq -r '.clips[0].video_url // empty')
if [ -n "$url" ]; then
  curl -s -o /dev/null -r 0-0 -w '%{http_code} %{content_type}\n' "$url"
else
  echo "(no clip in the first query's window; pass a query with clips as an argument)"
fi

exit $fail
