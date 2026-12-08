#!/usr/bin/env bash
# Publish the release-signed APK and advance the public manifest.
set -euo pipefail

if [[ $# != 2 ]]; then
  echo "Usage: $0 /path/to/release.apk YYYY-MM-DD" >&2
  exit 2
fi

apk="$(cd "$(dirname "$1")" && pwd -P)/$(basename "$1")"
published_at=$2
bucket=bossip-app-releases-sh
region=cn-shanghai
manifest_url=https://$bucket.oss-$region.aliyuncs.com/android/latest.json
apk_origin=${APK_DOWNLOAD_ORIGIN:-}
if [[ ! "$apk_origin" =~ ^https://[a-zA-Z0-9.-]+$ ]]; then
  echo "Set APK_DOWNLOAD_ORIGIN to the OSS custom HTTPS origin for raw APK downloads." >&2
  exit 2
fi
release_certificate=161650a5683223010b68accbfa0894f21498746d5559a7e2e1baebbfff016196

signature="$("${APK_SIGNER:-apksigner}" verify --print-certs "$apk")"
grep -Fxq "Signer #1 certificate SHA-256 digest: $release_certificate" <<<"$signature"
test "$(grep -c 'certificate SHA-256 digest:' <<<"$signature")" -eq 1
badging="$("${AAPT:-aapt}" dump badging "$apk")"
package="$(sed -n "s/^package: name='\([^']*\)' versionCode='\([0-9]*\)' versionName='\([^']*\)'.*/\1 \2 \3/p" <<<"$badging")"
read -r package_name build version <<<"$package"
test "$package_name" = com.bossip.bipmobile
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ && "$build" =~ ^[1-9][0-9]*$ ]]

sha256="$(shasum -a 256 "$apk" | cut -d ' ' -f1)"
bytes="$(wc -c <"$apk" | tr -d '[:space:]')"
filename="BossIP-$version-$build.apk"
scratch="$(mktemp -d)"
trap 'rm -rf "$scratch"' EXIT
manifest="$scratch/latest.json"

python3 - "$version" "$build" "$bytes" "$published_at" "$sha256" >"$manifest" <<'PY'
import datetime
import json
import sys

version, build, size, release_date, sha256 = sys.argv[1:]
if datetime.date.fromisoformat(release_date).isoformat() != release_date:
    raise ValueError("Expected a YYYY-MM-DD release date")
print(json.dumps({
    "version": version, "build": int(build), "bytes": int(size),
    "publishedAt": release_date, "sha256": sha256,
}, indent=2))
PY

# A missing manifest is expected only for the first public release.
previous="$(curl -sS --max-time 15 -w '\n%{http_code}' "$manifest_url")"
status="${previous##*$'\n'}"
case "$status" in
  200)
    python3 - "$build" "$sha256" "${previous%$'\n'*}" <<'PY'
import json
import sys

build, checksum, current = sys.argv[1:]
current = json.loads(current)
if current["build"] > int(build) or (current["build"] == int(build) and current["sha256"] != checksum):
    raise SystemExit("Refusing to replace the published manifest with an older or conflicting release")
PY
    ;;
  403|404)
    # A private bucket can return 403 anonymously for a key that does not exist.
    if probe="$(aliyun ossutil api head-object --bucket "$bucket" --region "$region" --key android/latest.json 2>&1)" ||
       ! grep -Fq 'Error Code: NoSuchKey.' <<<"$probe"; then
      echo "Cannot confirm that the public release manifest is absent" >&2
      exit 1
    fi
    ;;
  *) echo "Cannot verify the current release manifest (HTTP $status)" >&2; exit 1 ;;
esac

# Keep versioned packages immutable. Verify the signed APK through the public endpoint.
if ! head_result="$(aliyun ossutil api head-object --bucket "$bucket" --region "$region" --key "android/$filename" 2>&1)"; then
  if ! grep -Fq 'Error Code: NoSuchKey.' <<<"$head_result"; then
    echo "Cannot determine whether the versioned APK already exists." >&2
    exit 1
  fi
  aliyun ossutil api put-object --bucket "$bucket" --region "$region" --key "android/$filename" \
    --body "file://$apk" --object-acl public-read --forbid-overwrite \
    --content-type application/vnd.android.package-archive \
    --content-disposition "attachment; filename=\"$filename\"" \
    --cache-control 'public, max-age=31536000, immutable'
fi

apk_url="$apk_origin/android/$filename"
website_redirect="$(curl -fsS --max-time 15 -o /dev/null -w '%{http_code} %{redirect_url}' \
  "https://ai.bossipai.com.cn/api/downloads/android/$filename")"
if [[ "$website_redirect" != "302 $apk_url" ]]; then
  echo "The website download route must redirect to the configured APK origin before publication." >&2
  exit 1
fi
curl -fsS --retry 2 --max-time 240 "$apk_url" -o "$scratch/verified.apk"
downloaded_sha="$(shasum -a 256 "$scratch/verified.apk" | cut -d ' ' -f1)"
test "$downloaded_sha" = "$sha256"

# Advance the public pointer only after the anonymous download has passed the hash check.
aliyun ossutil api put-object --bucket "$bucket" --region "$region" --key android/latest.json \
  --body "file://$manifest" --object-acl public-read --content-type application/json \
  --cache-control 'no-cache, must-revalidate'
curl -fsS --max-time 15 "$manifest_url" | cmp - "$manifest"
printf 'Verified public APK: %s\nAPK SHA-256: %s\n' "$apk_url" "$sha256"
