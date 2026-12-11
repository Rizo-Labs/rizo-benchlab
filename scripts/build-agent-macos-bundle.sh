#!/usr/bin/env bash
# Build a self-contained, Apple Silicon BenchLab agent bundle on macOS arm64.
# CPython comes from the pinned python-build-standalone release and is verified
# by the upstream SHA-256 before it enters the bundle.
set -euo pipefail

OUT=${1:?usage: build-agent-macos-bundle.sh OUTDIR}
ROOT=$(cd "$(dirname "$0")/.." && pwd)
cd "$ROOT"
[ "$(uname -s)/$(uname -m)" = "Darwin/arm64" ] || { echo "build on macOS Apple Silicon (Darwin/arm64)" >&2; exit 1; }
command -v clang >/dev/null || { echo "Xcode Command Line Tools (clang) are required" >&2; exit 1; }

# Immutable upstream release asset and digest. Update these together only after
# verifying the release metadata and qualifying the new runtime on supported Macs.
PYTHON_VERSION=3.12.16
PYTHON_BUILD=20261123
PYTHON_ARCHIVE="cpython-${PYTHON_VERSION}+${PYTHON_BUILD}-aarch64-apple-darwin-install_only.tar.gz"
PYTHON_SHA256=4068a8a2355083e29f84138c1c6ce70654e5833424bbe79e63289031a11fd8b2
PYTHON_URL="https://github.com/astral-sh/python-build-standalone/releases/download/${PYTHON_BUILD}/${PYTHON_ARCHIVE}"
# The full distribution of the same build carries the per-component licence texts and the link metadata
# (PYTHON.json) that the install_only archive lacks. Only those two are taken from it.
PYTHON_FULL="cpython-${PYTHON_VERSION}+${PYTHON_BUILD}-aarch64-apple-darwin-pgo+lto-full.tar.zst"
PYTHON_FULL_SHA256=bd15d3af8503c9af532f492c058cafc7fc2918698259eb643fe81cec7f1f9a84
PYTHON_FULL_URL="https://github.com/astral-sh/python-build-standalone/releases/download/${PYTHON_BUILD}/${PYTHON_FULL//+/%2B}"
command -v zstd >/dev/null || { echo "zstd is required (brew install zstd)" >&2; exit 1; }

COMMIT=$(git rev-parse --short=12 HEAD)
DIRTY=""; git diff --quiet HEAD -- benchcore rizobench_agent agent scripts || DIRTY="-dirty"
VERSION=$(python3 -c 'import re;print(re.search(r"\"(.+?)\"", open("rizobench_agent/__init__.py").read().split("AGENT_VERSION")[1]).group(1))')
NAME="rizobench-agent-macos-arm64-${VERSION}-${COMMIT}${DIRTY}.tar.gz"
W=$(mktemp -d); trap 'rm -rf "$W"' EXIT

curl -fL --proto '=https' --tlsv1.2 --retry 3 --max-time 300 "$PYTHON_URL" -o "$W/$PYTHON_ARCHIVE"
printf '%s  %s\n' "$PYTHON_SHA256" "$W/$PYTHON_ARCHIVE" | shasum -a 256 -c -
curl -fL --proto '=https' --tlsv1.2 --retry 3 --max-time 600 "$PYTHON_FULL_URL" -o "$W/$PYTHON_FULL"
printf '%s  %s\n' "$PYTHON_FULL_SHA256" "$W/$PYTHON_FULL" | shasum -a 256 -c -
mkdir -p "$W/full"
zstd -dc "$W/$PYTHON_FULL" | tar -x -C "$W/full" python/PYTHON.json python/licenses
mkdir -p "$W/src" "$W/stage/bin" "$W/stage/python" "$W/python"
if [ -n "$DIRTY" ]; then
  cp -a benchcore rizobench_agent agent scripts LICENSE NOTICE THIRD-PARTY-NOTICES.md "$W/src/"
else
  git archive HEAD benchcore rizobench_agent agent scripts LICENSE NOTICE THIRD-PARTY-NOTICES.md | tar -x -C "$W/src"
fi

tar -xzf "$W/$PYTHON_ARCHIVE" -C "$W/python"
PYROOT=$(find "$W/python" -type f -path '*/bin/python3.12' -print -quit | sed 's#/bin/python3.12$##')
[ -n "$PYROOT" ] || { echo "upstream Python archive has an unexpected layout" >&2; exit 1; }
cp -a "$PYROOT"/. "$W/stage/python/"
# The agent uses neither Tcl/Tk (tkinter, IDLE, turtle) nor pip; leave them out so that every third-party
# component that remains is one whose licence text ships with the bundle.
P="$W/stage/python"; PL="$P/lib/python3.12"
rm -rf "$P"/lib/libtcl9* "$P"/lib/tcl9* "$P"/lib/tk9* "$P"/lib/itcl* "$P"/lib/thread* "$P"/lib/pkgconfig/tcl* "$P"/lib/pkgconfig/tk* \
  "$P"/include/tcl* "$P"/include/tk* "$P"/bin/idle3* "$P"/bin/pip* "$P"/share/man/man1/idle* \
  "$PL"/tkinter "$PL"/idlelib "$PL"/turtledemo "$PL"/turtle.py "$PL"/lib-dynload/_tkinter.* \
  "$PL"/site-packages/pip "$PL"/site-packages/pip-*.dist-info "$PL"/ensurepip/_bundled/*.whl
PYTHON_LICENCES=$(python3 "$W/src/scripts/macos_runtime_licences.py" "$P" "$W/full/python" "$W/src/agent/runtime-licences" "$PYTHON_BUILD")

cp -a "$W/src/benchcore" "$W/src/rizobench_agent" "$W/stage/"
cp -a "$W/src/agent/rizobench-agent" "$W/stage/"
cp "$W/src/agent/install-macos.sh" "$W/stage/install.sh"
cp "$W/src/agent/uninstall-macos.sh" "$W/stage/uninstall.sh"
cp -a "$W/src/agent/macos" "$W/stage/"
cp "$W/src/LICENSE" "$W/src/NOTICE" "$W/src/THIRD-PARTY-NOTICES.md" "$W/stage/"   # Apache-2.0 §4
find "$W/stage" -name __pycache__ -prune -exec rm -rf {} +

CC=${CC:-clang}
CFLAGS="-O2 -Wall -Wextra -Werror -pthread -mmacosx-version-min=12.0"
"$CC" $CFLAGS -o "$W/stage/bin/memlat" "$W/src/benchcore/native/memlat.c" -lm
"$CC" $CFLAGS -o "$W/stage/bin/membw" "$W/src/benchcore/native/membw.c" -lm
"$CC" $CFLAGS -o "$W/stage/bin/macbench" "$W/src/benchcore/native/macbench.c" -lm -lz
"$CC" $CFLAGS -ffp-contract=off -o "$W/stage/bin/cpubench" "$W/src/benchcore/native/cpubench.c" -lm
"$CC" $CFLAGS -o "$W/stage/bin/darwin_guard" "$W/src/benchcore/native/darwin_guard.c"
"$CC" $CFLAGS -o "$W/stage/bin/gpubench" "$W/src/benchcore/native/gpubench.c" -lm
strip "$W/stage/bin/memlat" "$W/stage/bin/membw" "$W/stage/bin/macbench" "$W/stage/bin/cpubench" "$W/stage/bin/gpubench" "$W/stage/bin/darwin_guard"
printf '%s\n%s\n' "$VERSION" "$COMMIT$DIRTY" > "$W/stage/VERSION"

mkdir -p "$OUT"
tar --uid 0 --gid 0 --uname root --gname wheel -czf "$OUT/$NAME" -C "$W/stage" .
SHA=$(shasum -a 256 "$OUT/$NAME" | awk '{print $1}')
python3 - "$OUT" "$NAME" "$VERSION" "$SHA" "$COMMIT$DIRTY" "$PYTHON_VERSION" "$PYTHON_BUILD" "$PYTHON_SHA256" "$PYTHON_LICENCES" <<'PY'
import json, os, sys, time
out, name, ver, sha, commit, pyver, pybuild, pysha, lic = sys.argv[1:]
data = {
    "platform": "macos-arm64", "version": ver, "file": name,
    "sha256": sha, "commit": commit, "built": time.time(),
    "python": {"version": pyver, "distribution": "astral-sh/python-build-standalone",
               "release": pybuild, "sha256": pysha, "components": json.loads(lic)},
}
tmp = os.path.join(out, ".manifest-macos.json.tmp")
with open(tmp, "w") as f:
    json.dump(data, f, indent=2); f.write("\n")
os.replace(tmp, os.path.join(out, "manifest.json"))
print(json.dumps(data))
PY
