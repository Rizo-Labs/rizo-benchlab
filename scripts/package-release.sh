#!/usr/bin/env bash
# Assemble the release artefacts from a clean checkout.
#
#   scripts/package-release.sh OUTDIR [MACOS_BUNDLE_DIR]
#
# Produces in OUTDIR:
#   rizo-benchlab-<label>.tar.gz                 source tree (git archive of HEAD)
#   rizo-benchlab-compose-<label>.tar.gz         deploy/docker files plus the documentation needed to run them
#   rizo-benchlab-agent-bundles-<label>.tar.gz   Linux (x86-64 + AArch64 helpers), Windows x64 and, if given, macOS arm64
#                                                bundles with their manifests, laid out for install-server.sh --bundles
#   SHA256SUMS
# <label> is the release label from the compose file's default image tag (for example 2.7.0-beta).
# Needs: git, gcc + static libc, x86_64-w64-mingw32-gcc-posix, aarch64-linux-gnu-gcc (set RIZOBENCH_REQUIRE_AARCH64=0
# to allow a bundle without AArch64 helpers).
set -euo pipefail
OUT=${1:?usage: package-release.sh OUTDIR [MACOS_BUNDLE_DIR]}
MACOS=${2:-}
ROOT=$(cd "$(dirname "$0")/.." && pwd)
cd "$ROOT"

git diff --quiet HEAD && git diff --cached --quiet || { echo "package-release.sh: commit or stash changes first" >&2; exit 1; }
LABEL=$(sed -nE 's|.*ghcr\.io/[^:]+:([0-9][0-9A-Za-z.-]*)\}.*|\1|p' deploy/docker/compose.yaml | head -1)
[ -n "$LABEL" ] || { echo "package-release.sh: cannot read the release label from compose.yaml" >&2; exit 1; }
if grep -q 'ghcr\.io/OWNER/' deploy/docker/compose.yaml && [ -z "${ALLOW_OWNER_PLACEHOLDER:-}" ]; then
  echo "package-release.sh: compose.yaml still names ghcr.io/OWNER (not a valid image); run scripts/set-owner.sh first" >&2
  exit 1
fi
export SOURCE_DATE_EPOCH=${SOURCE_DATE_EPOCH:-$(git log -1 --format=%ct)}
export RIZOBENCH_REQUIRE_LICENCES=1   # every released bundle carries its C runtime's licences and source record
mkdir -p "$OUT"
OUT=$(cd "$OUT" && pwd)
W=$(mktemp -d); trap 'rm -rf "$W"' EXIT
TAROPTS=(--sort=name --mode='u+rwX,go+rX,go-w' --owner=0 --group=0 --numeric-owner --mtime="@$SOURCE_DATE_EPOCH")

# Source tree.
git archive --format=tar --prefix="rizo-benchlab-$LABEL/" HEAD | gzip -n -9 > "$OUT/rizo-benchlab-$LABEL.tar.gz"

# Compose kit.
C="$W/rizo-benchlab-compose-$LABEL"
mkdir -p "$C/certs"
# Every top-level document and docs/ go in, so the kit's documentation has no dead links.
git archive --format=tar HEAD deploy/docker docs LICENSE NOTICE $(git ls-files -- '*.md' ':!:*/*') | tar -x -C "$W"
cp -a "$W/deploy/docker/." "$C/"
cp "$W"/*.md "$W/LICENSE" "$W/NOTICE" "$C/"
cp -a "$W/docs" "$C/"
rm -rf "$C/no-macos-bundle" "$C/entrypoint.sh" "$C/seed_bundles.py" "$C/benchlab"   # image internals
# Without the build context the compose file must use the published image only.
python3 -I - "$C/compose.yaml" <<'PY'
import re, sys
p = sys.argv[1]; s = open(p).read()
s2 = re.sub(r"\n    build:\n(?:      .*\n)+", "\n", s)
open(p, "w").write(s2)
PY
python3 -I - "$C" <<'PY'
import pathlib, re, sys
root = pathlib.Path(sys.argv[1]); dead = []
for md in root.rglob("*.md"):
    for link in re.findall(r"\]\(([^)#\s]+)", md.read_text()):
        if not re.match(r"[a-z]+:", link) and not (md.parent / link).exists():
            dead.append(f"{md.relative_to(root)}: {link}")
if dead:
    sys.exit("package-release.sh: dead links in the compose kit:\n  " + "\n  ".join(dead))
PY
tar "${TAROPTS[@]}" -C "$W" -czf "$OUT/rizo-benchlab-compose-$LABEL.tar.gz" "rizo-benchlab-compose-$LABEL"

# Agent bundles.
B="$W/rizo-benchlab-agent-bundles-$LABEL"
mkdir -p "$B"
RIZOBENCH_REQUIRE_AARCH64=${RIZOBENCH_REQUIRE_AARCH64:-1} scripts/build-agent-bundle.sh "$B" all
if [ -n "$MACOS" ]; then
  [ -f "$MACOS/manifest.json" ] || { echo "package-release.sh: $MACOS has no manifest.json" >&2; exit 1; }
  mkdir -p "$B/macos"
  cp "$MACOS"/rizobench-agent-macos-arm64-*.tar.gz "$MACOS/manifest.json" "$B/macos/"
fi
tar "${TAROPTS[@]}" -C "$W" -czf "$OUT/rizo-benchlab-agent-bundles-$LABEL.tar.gz" "rizo-benchlab-agent-bundles-$LABEL"

cd "$OUT"
sha256sum rizo-benchlab-*"$LABEL".tar.gz > SHA256SUMS
cat SHA256SUMS
