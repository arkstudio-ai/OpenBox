#!/usr/bin/env bash
# Before switching the backend: does the new image carry the desktop code the desktops run? When the
# backend assigns a desktop, channel installation puts the image's /container code there: the Action
# Server modules when their digests differ (managed cache on), the stream patch of action_server.py,
# and dev-browser when the desktop's browser runtime fails its check (RUNBOOK.md, Desktop code in the
# backend image). Compares every file under /container of IMAGE with REFERENCE, by default the image of
# the running backend container, and exits 1 listing the files that differ. Read-only: sha256sum runs
# in throwaway containers of the two images, without network, and nothing is pulled.
#
#   check-desktop-container.sh IMAGE [REFERENCE]
set -euo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

image=
reference=
while [ $# -gt 0 ]; do
  case "$1" in
    -h | --help)
      usage
      exit 0
      ;;
    -*) die "unknown argument: $1 (see --help)" ;;
    *)
      if [ -z "$image" ]; then
        image=$1
      elif [ -z "$reference" ]; then
        reference=$1
      else
        die "unexpected argument: $1 (see --help)"
      fi
      shift
      ;;
  esac
done
[ -n "$image" ] || die "name the new backend image (see --help)"
if [ -z "$reference" ]; then
  running=$(container_id backend)
  [ -n "$running" ] || die "no backend container in $OPENBOX_DIR; name the reference image"
  reference=$(docker inspect -f '{{.Image}}' "$running") || die "cannot read the image of the backend container"
fi

# listing IMAGE: "<sha256>  container/<path>" for every file under /container, in byte order.
listing() {
  docker run --rm --pull never --network none --entrypoint /bin/sh "$1" -c \
    'cd / && find container -type f -print0 | LC_ALL=C sort -z | xargs -0 -r sha256sum'
}

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
listing "$image" >"$work/new" || die "cannot list /container in $image"
listing "$reference" >"$work/reference" || die "cannot list /container in $reference"
[ -s "$work/new" ] || die "$image has no files under /container"
if cmp -s "$work/reference" "$work/new"; then
  log "$image carries the same $(wc -l <"$work/new" | tr -d ' ') files under /container as $reference"
  exit 0
fi
# sha256sum prints 64 hex digits and two spaces before the path.
awk 'NR == FNR { old[substr($0, 67)] = substr($0, 1, 64); next }
  { path = substr($0, 67); seen[path] = 1
    if (!(path in old)) print "added    " path; else if (old[path] != substr($0, 1, 64)) print "changed  " path }
  END { for (path in old) if (!(path in seen)) print "removed  " path }' "$work/reference" "$work/new" |
  LC_ALL=C sort -b -k2
die "$image would put different desktop code on newly assigned desktops than $reference (RUNBOOK.md, Desktop code in the backend image)"
