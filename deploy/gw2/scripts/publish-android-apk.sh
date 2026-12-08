#!/usr/bin/env bash
# Publish a ZIP containing the release-signed APK and advance the public manifest.
set -euo pipefail

if [[ $# != 2 ]]; then
  echo "Usage: $0 /path/to/release.apk YYYY-MM-DD" >&2
  exit 2
fi

apk="$(cd "$(dirname "$1")" && pwd -P)/$(basename "$1")"
published_at=$2
bucket=bossip-app-releases-sh
region=cn-shanghai
public_url=https://$bucket.oss-$region.aliyuncs.com/android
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
archive_name="${filename%.apk}.zip"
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
previous="$(curl -sS --max-time 15 -w '\n%{http_code}' "$public_url/latest.json")"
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

# Keep archives immutable. Verify the downloaded APK even when reusing an existing archive.
if ! curl -fsSI --max-time 15 "$public_url/$archive_name" >/dev/null; then
  python3 - "$apk" "$filename" "$scratch/$archive_name" <<'PY'
import sys
from zipfile import ZipFile

apk, filename, archive = sys.argv[1:]
with ZipFile(archive, "w") as package:
    package.write(apk, filename)
PY
  aliyun ossutil api put-object --bucket "$bucket" --region "$region" --key "android/$archive_name" \
    --body "file://$scratch/$archive_name" --object-acl public-read --forbid-overwrite \
    --content-type application/zip \
    --content-disposition "attachment; filename=\"$archive_name\"" \
    --cache-control 'public, max-age=31536000, immutable'
fi

curl -fsS --retry 2 --max-time 240 "$public_url/$archive_name" -o "$scratch/verified.zip"
downloaded_sha="$(unzip -p "$scratch/verified.zip" "$filename" | shasum -a 256 | cut -d ' ' -f1)"
test "$downloaded_sha" = "$sha256"

# Advance the public pointer only after the anonymous download has passed the hash check.
aliyun ossutil api put-object --bucket "$bucket" --region "$region" --key android/latest.json \
  --body "file://$manifest" --object-acl public-read --content-type application/json \
  --cache-control 'no-cache, must-revalidate'
curl -fsS --max-time 15 "$public_url/latest.json" | cmp - "$manifest"
printf 'Verified public ZIP: %s/%s\nAPK SHA-256: %s\n' "$public_url" "$archive_name" "$sha256"
