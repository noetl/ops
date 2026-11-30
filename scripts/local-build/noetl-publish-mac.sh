#!/usr/bin/env bash
# noetl-publish-mac.sh — build and publish the Apple Silicon / macOS release artifacts
# on the Mac Studio instead of GitHub's paid macOS and arm64 runners.
#
# Build placement policy (owner decision 2026-11-28, "macOS builds on the Mac"):
#   * cli     -> noetl-v<version>-darwin-arm64.tar.gz  (noetl + ntl, aarch64-apple-darwin)
#   * server  -> ghcr.io/noetl/server:<version>-arm64   (linux/arm64 image, native in the podman VM)
#   * worker  -> ghcr.io/noetl/worker:<version>-arm64   (linux/arm64 image, native in the podman VM)
# The release workflows in those repos skip these jobs on GitHub unless the repo variable
# MACOS_BUILDS_ON_GITHUB (cli) / ARM_BUILDS_ON_GITHUB (server, worker) is 'true'.
#
# Safe by default: without --upload / --push nothing leaves this machine.
#
# checksums.txt (cli): `--upload` also adds/replaces one line in the release's checksums.txt:
#     <sha256>  dist/bins-darwin-arm64/noetl-vX.Y.Z-darwin-arm64.tar.gz
# Same two-space `sha256sum` format and the same `dist/bins-<target>/<file>` naming that release.yml writes for
# the other assets (CI's paths are artifact-download dirs, so the file is verified by basename: the sha is
# checked against the real tarball, and the line is re-read from the release after upload). The original is
# kept in <out>/checksums.txt.orig-<stamp>; other lines are never touched; a download failure or any line
# that is not `<64 hex>  <path>` aborts without uploading. NOETL_CHECKSUMS_DIR_PREFIX overrides the prefix.
#
# Usage (Mac Studio only; Apple Silicon):
#   scripts/local-build/noetl-publish-mac.sh --repo cli|server|worker (--version X.Y.Z | --latest) [options]
#
#   --repo NAME         cli | server | worker
#   --version X.Y.Z     release to build (builds the git tag vX.Y.Z from a fresh shallow clone)
#   --latest            use the latest published GitHub release of the repo
#   --upload            cli: upload the tarball + .sha256 to the GitHub release (gh release upload --clobber)
#   --push              server/worker: push the -arm64 image to GHCR, then dispatch the repo's
#                       assemble-multiarch-manifest workflow (metadata only, ~1 min on GitHub)
#   --create-release    cli --upload: create the release (with generated notes) if it does not exist yet
#   --checksums-only    cli: build nothing; (re)write the darwin-arm64 line of the release's checksums.txt from the
#                       darwin-arm64 tarball + .sha256 already attached to the release (idempotent). With
#                       --dry-run it only shows the diff; without it the new checksums.txt is uploaded (--clobber).
#   --out DIR           output directory (default ~/noetl-build/out/publish-<repo>-<version>-<UTC stamp>)
#   --dry-run           print the plan, build nothing (with --checksums-only: read-only, shows the checksums.txt diff)
#   -h | --help
#
# Credentials (never passed on the command line, never printed):
#   --upload  needs `gh auth login` with the `repo` scope (already the case for kadyapam).
#   --push    needs `podman login ghcr.io` with a token that has write:packages on the noetl packages.
set -euo pipefail

REPO=""; VERSION=""; LATEST=false; UPLOAD=false; PUSH=false; CREATE_RELEASE=false; CHECKSUMS_ONLY=false; OUT=""; DRY=false
ORG="${NOETL_GH_ORG:-noetl}"
usage() { sed -n '2,48p' "$0" | sed 's/^# \{0,1\}//'; }
while [ $# -gt 0 ]; do
  case "$1" in
    --repo) REPO="$2"; shift 2;;
    --version) VERSION="${2#v}"; shift 2;;
    --latest) LATEST=true; shift;;
    --upload) UPLOAD=true; shift;;
    --push) PUSH=true; shift;;
    --create-release) CREATE_RELEASE=true; shift;;
    --checksums-only) CHECKSUMS_ONLY=true; shift;;
    --out) OUT="$2"; shift 2;;
    --dry-run) DRY=true; shift;;
    -h|--help) usage; exit 0;;
    *) echo "unknown option: $1" >&2; usage >&2; exit 2;;
  esac
done

if [ "$(uname -s)/$(uname -m)" != "Darwin/arm64" ]; then
  echo "noetl-publish-mac: this script builds the Apple Silicon artifacts and must run on the Mac Studio (Darwin/arm64)." >&2
  echo "  Linux/amd64 artifacts are built on the AMD box (scripts/local-build/noetl-local-build.sh)." >&2
  exit 2
fi
case "$REPO" in cli|server|worker) ;; *) echo "--repo must be cli, server or worker" >&2; exit 2;; esac
if $CHECKSUMS_ONLY && [ "$REPO" != cli ]; then echo "--checksums-only applies to --repo cli only" >&2; exit 2; fi
export PATH="$HOME/.cargo-queue/bin:/opt/homebrew/bin:$HOME/.cargo/bin:$HOME/go/bin:$PATH"
command -v gh >/dev/null || { echo "gh not found" >&2; exit 2; }

if $LATEST; then
  [ -z "$VERSION" ] || { echo "use --version or --latest, not both" >&2; exit 2; }
  VERSION="$(gh release view -R "$ORG/$REPO" --json tagName --jq .tagName)"; VERSION="${VERSION#v}"
fi
[ -n "$VERSION" ] || { echo "need --version X.Y.Z or --latest" >&2; exit 2; }
TAG="v$VERSION"
LATEST_TAG="$(gh release view -R "$ORG/$REPO" --json tagName --jq .tagName 2>/dev/null || true)"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
[ -n "$OUT" ] || OUT="$HOME/noetl-build/out/publish-$REPO-$VERSION-$STAMP"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/noetl-publish-$REPO.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT

# ---- checksums.txt maintenance (cli) ---------------------------------------------------------------------
CHK_PREFIX="${NOETL_CHECKSUMS_DIR_PREFIX-dist/bins-darwin-arm64/}"
CHK_RE='^[0-9a-f]{64}  [^[:space:]]+$'

# merge_checksums OLD NEW NAME SHA: NEW = OLD without any line for asset NAME, plus the fresh NAME line (appended).
# Returns 1 (and writes nothing useful) when OLD is not a plain `sha256sum` listing.
merge_checksums() {
  local old="$1" new="$2" name="$3" sha="$4" line n=0
  [ -s "$old" ] || { echo "checksums.txt is empty" >&2; return 1; }
  while IFS= read -r line || [ -n "$line" ]; do
    [[ "$line" =~ $CHK_RE ]] || { echo "unexpected line in checksums.txt (not '<sha256>  <path>'): ${line:0:100}" >&2; return 1; }
    n=$((n + 1))
  done < "$old"
  [ "$n" -gt 0 ] || { echo "checksums.txt has no entries" >&2; return 1; }
  awk -v name="$name" '{ f = $2; sub(/^.*\//, "", f); if (f != name) print }' "$old" > "$new"
  printf '%s  %s%s\n' "$sha" "$CHK_PREFIX" "$name" >> "$new"
  # never lose another asset's line
  while IFS= read -r line || [ -n "$line" ]; do
    case "${line#*  }" in "$name"|*/"$name") continue;; esac
    grep -qxF -- "$line" "$new" || { echo "internal error: line for another asset would be lost" >&2; return 1; }
  done < "$old"
}

# update_checksums NAME SHA [dry]: download, back up, merge, show diff, upload (unless dry), re-read to verify.
update_checksums() {
  local name="$1" sha="$2" dry="${3:-}" d="$OUT/checksums-work"
  rm -rf "$d"; mkdir -p "$d/dl" "$d/up"
  if ! gh release download "$TAG" -R "$ORG/cli" -p checksums.txt -D "$d/dl" >/dev/null 2>&1 || [ ! -f "$d/dl/checksums.txt" ]; then
    echo "could not download checksums.txt from $ORG/cli $TAG; nothing changed" >&2; return 7
  fi
  cp "$d/dl/checksums.txt" "$OUT/checksums.txt.orig-$STAMP"
  merge_checksums "$d/dl/checksums.txt" "$d/up/checksums.txt" "$name" "$sha" || { echo "checksums.txt left untouched (backup: $OUT/checksums.txt.orig-$STAMP)" >&2; return 7; }
  if cmp -s "$d/dl/checksums.txt" "$d/up/checksums.txt"; then echo "checksums.txt already lists $name with the right sha; nothing to do" >&2; return 0; fi
  echo "--- checksums.txt change:" >&2
  diff -u "$d/dl/checksums.txt" "$d/up/checksums.txt" >&2 || true
  if [ "$dry" = dry ]; then echo "(dry run: not uploaded; new file at $d/up/checksums.txt)" >&2; return 0; fi
  gh release upload "$TAG" "$d/up/checksums.txt" -R "$ORG/cli" --clobber >&2 \
    || { echo "upload of checksums.txt failed; backup: $OUT/checksums.txt.orig-$STAMP" >&2; return 7; }
  rm -rf "$d/chk"; mkdir -p "$d/chk"
  if ! gh release download "$TAG" -R "$ORG/cli" -p checksums.txt -D "$d/chk" >/dev/null 2>&1 || ! cmp -s "$d/chk/checksums.txt" "$d/up/checksums.txt"; then
    echo "checksums.txt re-read from the release differs from what was uploaded; backup: $OUT/checksums.txt.orig-$STAMP" >&2; return 7
  fi
  echo "checksums.txt updated on $TAG (backup: $OUT/checksums.txt.orig-$STAMP)" >&2
}

echo "=== $REPO $TAG on $(hostname -s): out=$OUT upload=$UPLOAD push=$PUSH dry-run=$DRY" >&2
if $CHECKSUMS_ONLY; then
  command -v shasum >/dev/null || { echo "shasum not found" >&2; exit 2; }
  mkdir -p "$OUT/asset"
  NAME="noetl-$TAG-darwin-arm64.tar.gz"
  gh release download "$TAG" -R "$ORG/cli" -p "$NAME" -p "$NAME.sha256" -D "$OUT/asset" --clobber >/dev/null 2>&1 \
    && [ -f "$OUT/asset/$NAME" ] && [ -f "$OUT/asset/$NAME.sha256" ] \
    || { echo "$NAME (+ .sha256) is not attached to $ORG/cli $TAG yet; build and upload it first (no --checksums-only)" >&2; exit 6; }
  REAL="$(shasum -a 256 "$OUT/asset/$NAME" | cut -d' ' -f1)"
  LISTED="$(cut -d' ' -f1 "$OUT/asset/$NAME.sha256")"
  [ "$REAL" = "$LISTED" ] || { echo "$NAME.sha256 ($LISTED) does not match the tarball ($REAL); not touching checksums.txt" >&2; exit 7; }
  if $DRY; then update_checksums "$NAME" "$REAL" dry; else update_checksums "$NAME" "$REAL"; fi
  exit $?
fi

if $DRY; then
  echo "+ git clone --depth 1 --branch $TAG https://github.com/$ORG/$REPO.git (temp dir)" >&2
  case "$REPO" in
    cli) echo "+ cargo build --release --bins --features duckdb-integration  (through cargo-queue)"
         echo "+ tar noetl ntl -> noetl-$TAG-darwin-arm64.tar.gz (+ .sha256)"
         $UPLOAD && echo "+ gh release upload $TAG <tarball> <sha256> -R $ORG/cli --clobber"
         $UPLOAD && echo "+ update checksums.txt of $TAG: add/replace '<sha>  ${CHK_PREFIX}noetl-$TAG-darwin-arm64.tar.gz' (backup kept, other lines untouched)";;
    *)   echo "+ ci/stamp-version.sh $VERSION; podman build --platform linux/arm64 -t ghcr.io/$ORG/$REPO:$VERSION-arm64  (through cargo-queue)"
         $PUSH && echo "+ podman push ghcr.io/$ORG/$REPO:$VERSION-arm64; gh workflow run assemble-multiarch-manifest.yml -R $ORG/$REPO -f version=$VERSION";;
  esac >&2
  exit 0
fi

# Refuse to publish before checking we are allowed to, so a long build is not wasted.
if $UPLOAD; then gh auth status >/dev/null 2>&1 || { echo "gh is not logged in (gh auth login, repo scope)" >&2; exit 3; }; fi
if $PUSH; then
  podman login --get-login ghcr.io >/dev/null 2>&1 || { echo "podman is not logged in to ghcr.io. Needed: a GitHub token with write:packages (podman login ghcr.io)." >&2; exit 3; }
fi

# Since the 2026-11-25 CLT update the selected Xcode.app linker could not read the CLT SDK; the owner
# fixed it with `xcode-select -s /Library/Developer/CommandLineTools` (verified 2026-11-28). Keep the
# probe as a fallback so a regression gives a clear message instead of a wall of tapi errors.
if [ -z "${DEVELOPER_DIR:-}" ]; then
  printf 'int main(void){return 0;}\n' > "$WORK/t.c"
  if ! cc "$WORK/t.c" -o "$WORK/t" >/dev/null 2>&1; then
    if DEVELOPER_DIR=/Library/Developer/CommandLineTools cc "$WORK/t.c" -o "$WORK/t" >/dev/null 2>&1; then
      export DEVELOPER_DIR=/Library/Developer/CommandLineTools
      echo "NOTE: default linker broken; using DEVELOPER_DIR=$DEVELOPER_DIR" >&2
    else
      echo "WARNING: a trivial C link fails on this Mac; the build will likely fail" >&2
    fi
  fi
fi

# Heavy commands go through the machine-wide build queue (ai-meta agents/rules/build-queue.md).
gate() { if command -v cargo-queue >/dev/null 2>&1 && [ -z "${CARGO_QUEUE_HELD:-}" ]; then cargo-queue run "$@"; else "$@"; fi; }

mkdir -p "$OUT"
SRC="$WORK/src"
echo "--- fetching $ORG/$REPO $TAG" >&2
git -c advice.detachedHead=false clone -q --depth 1 --branch "$TAG" "https://github.com/$ORG/$REPO.git" "$SRC" \
  || { echo "tag $TAG not found in $ORG/$REPO" >&2; exit 4; }
SHA="$(git -C "$SRC" rev-parse --short HEAD)"
t0=$(date +%s)

case "$REPO" in
cli)
  CV="$(grep -m1 -E '^version *= *"' "$SRC/Cargo.toml" | cut -d'"' -f2)"
  [ "$CV" = "$VERSION" ] || { echo "Cargo.toml says $CV but the tag is $VERSION (release.yml has the same check)" >&2; exit 4; }
  export CARGO_TARGET_DIR="${CARGO_TARGET_DIR:-$HOME/noetl-build/target/mac-cli}"
  mkdir -p "$CARGO_TARGET_DIR"
  echo "--- cargo build --release (target dir $CARGO_TARGET_DIR)" >&2
  # Same command as release.yml: duckdb-integration is part of every distributed binary.
  gate bash -c "cd '$SRC' && cargo build --release --bins --features duckdb-integration" >"$OUT/build.log" 2>&1 \
    || { echo "build failed, see $OUT/build.log" >&2; tail -20 "$OUT/build.log" >&2; exit 5; }
  got="$("$CARGO_TARGET_DIR/release/noetl" --version 2>&1 | head -1)"
  case "$got" in *"$VERSION"*) ;; *) echo "built binary reports '$got', expected $VERSION" >&2; exit 5;; esac
  TARBALL="$OUT/noetl-$TAG-darwin-arm64.tar.gz"
  tar -C "$CARGO_TARGET_DIR/release" -czf "$TARBALL" noetl ntl
  (cd "$OUT" && shasum -a 256 "$(basename "$TARBALL")" > "$(basename "$TARBALL").sha256")
  echo "built $TARBALL ($(basename "$TARBALL").sha256) in $(( $(date +%s) - t0 ))s; binary: $got" >&2
  if $UPLOAD; then
    if ! gh release view "$TAG" -R "$ORG/cli" >/dev/null 2>&1; then
      if $CREATE_RELEASE; then gh release create "$TAG" -R "$ORG/cli" --verify-tag --generate-notes --title "$TAG" >&2
      else echo "release $TAG does not exist yet (the release workflow creates it). Re-run later or add --create-release." >&2; exit 6; fi
    fi
    gh release upload "$TAG" "$TARBALL" "$TARBALL.sha256" -R "$ORG/cli" --clobber >&2
    echo "uploaded to https://github.com/$ORG/cli/releases/tag/$TAG" >&2
    update_checksums "$(basename "$TARBALL")" "$(cut -d' ' -f1 "$TARBALL.sha256")" || rc_chk=$?
  fi
  ;;
server|worker)
  [ -f "$SRC/Dockerfile" ] || { echo "no Dockerfile in $REPO $TAG" >&2; exit 4; }
  if [ -x "$SRC/ci/stamp-version.sh" ] || [ -f "$SRC/ci/stamp-version.sh" ]; then
    # Same as release.yml: the tag is authoritative, Cargo.toml in the tree is only a floor.
    (cd "$SRC" && bash ci/stamp-version.sh "$VERSION") >&2
  fi
  IMG="ghcr.io/$ORG/$REPO:$VERSION-arm64"
  echo "--- podman build --platform linux/arm64 $IMG" >&2
  gate podman build --platform linux/arm64 -t "$IMG" -f "$SRC/Dockerfile" "$SRC" >"$OUT/build.log" 2>&1 \
    || { echo "build failed, see $OUT/build.log" >&2; tail -20 "$OUT/build.log" >&2; exit 5; }
  arch="$(podman image inspect "$IMG" --format '{{.Architecture}}')"
  [ "$arch" = arm64 ] || { echo "image architecture is '$arch', expected arm64" >&2; exit 5; }
  echo "built $IMG ($arch, $(podman image inspect "$IMG" --format '{{.Size}}') bytes) in $(( $(date +%s) - t0 ))s" >&2
  if $PUSH; then
    podman push "$IMG" >&2
    ML=true; [ "$TAG" = "$LATEST_TAG" ] || ML=false
    gh workflow run assemble-multiarch-manifest.yml -R "$ORG/$REPO" -f version="$VERSION" -f move_latest="$ML" >&2 \
      || { echo "pushed $IMG, but could not dispatch assemble-multiarch-manifest.yml (not merged to main yet?). Run it by hand." >&2; exit 6; }
    echo "pushed $IMG; assemble-multiarch-manifest dispatched (move_latest=$ML)" >&2
  fi
  ;;
esac
printf '{"repo":"%s","version":"%s","commit":"%s","host":"%s","seconds":%s}\n' "$REPO" "$VERSION" "$SHA" "$(hostname -s)" "$(( $(date +%s) - t0 ))" > "$OUT/result.json"
echo "output: $OUT" >&2
exit "${rc_chk:-0}"
