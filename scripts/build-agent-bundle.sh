#!/usr/bin/env bash
# Build the agent bundles served by the central server, each with a manifest carrying its SHA-256:
#   linux: stdlib-only Python agent + statically linked native helpers (memlat, membw, cpubench) -> manifest.json
#   win64: the same Python packages + the pinned CPython embeddable runtime + MinGW-built memlat.exe, membw.exe, cpubench.exe and
#          the rizobench-svc.exe service host + install.ps1/uninstall.ps1                    -> manifest-win64.json
# Requires Linux x86_64 with gcc and static glibc; win64 also needs gcc-mingw-w64-x86-64-posix. The CPython zip is
# downloaded once per pinned version into $RIZOBENCH_BUILD_CACHE (default ~/.cache/rizobench-build) and must match the
# SHA-256 in agent/windows/python-embed.json; nothing from it is executed on the build host.
#
#   scripts/build-agent-bundle.sh OUTDIR [linux|win64|all]     (default: linux)
#
# Built from committed files only (git archive of HEAD) so the bundle corresponds to an identifiable commit. Outside a git
# checkout (release source tarball, container build) the working tree is used and RIZOBENCH_SOURCE_COMMIT names the
# commit (default: "release"); SOURCE_DATE_EPOCH, if set, fixes archive and manifest timestamps for reproducible output.
set -euo pipefail
OUT=${1:?usage: build-agent-bundle.sh OUTDIR [linux|win64|all]}
TARGET=${2:-linux}
case "$TARGET" in linux|win64|all) ;; *) echo "unknown target $TARGET" >&2; exit 2 ;; esac
ROOT=$(cd "$(dirname "$0")/.." && pwd)
cd "$ROOT"
[ "$(uname -s)/$(uname -m)" = "Linux/x86_64" ] || { echo "build on Linux x86_64" >&2; exit 1; }
if git rev-parse --is-inside-work-tree >/dev/null 2>&1 && [ "$(git rev-parse --show-toplevel)" = "$ROOT" ]; then
  INGIT=1
  COMMIT=$(git rev-parse --short=12 HEAD)
  DIRTY=""; git diff --quiet HEAD -- benchcore rizobench_agent agent || DIRTY="-dirty"
else
  INGIT=0
  COMMIT=${RIZOBENCH_SOURCE_COMMIT:-release}
  case "$COMMIT" in *[!0-9A-Za-z.]*|"") echo "RIZOBENCH_SOURCE_COMMIT must be alphanumeric" >&2; exit 2 ;; esac
  COMMIT=${COMMIT:0:12}
  DIRTY=""
fi
VERSION=$(python3 -c 'import re;print(re.search(r"\"(.+?)\"", open("rizobench_agent/__init__.py").read().split("AGENT_VERSION")[1]).group(1))')
NAME="rizobench-agent-$VERSION-$COMMIT$DIRTY.tar.gz"
W=$(mktemp -d); trap 'rm -rf "$W"' EXIT
if [ "$INGIT" -eq 1 ]; then
  git archive HEAD benchcore rizobench_agent agent LICENSE NOTICE THIRD-PARTY-NOTICES.md | tar -x -C "$W"
  MTIME=${SOURCE_DATE_EPOCH:-$(git log -1 --format=%ct)}
  if [ -n "$DIRTY" ]; then   # development builds: take the working tree (marked -dirty, never deployed to production)
    rm -rf "$W"/*; cp -a benchcore rizobench_agent agent LICENSE NOTICE THIRD-PARTY-NOTICES.md "$W"/
  fi
else
  cp -a benchcore rizobench_agent agent LICENSE NOTICE THIRD-PARTY-NOTICES.md "$W"/
  MTIME=${SOURCE_DATE_EPOCH:-315532800}
fi

build_linux() {
S="$W/stage"; mkdir -p "$S/bin"
cp -a "$W/benchcore" "$W/rizobench_agent" "$S"/
cp -a "$W/agent/rizobench-agent" "$W/agent/install.sh" "$W/agent/uninstall.sh" "$S"/
cp -a "$W/agent/systemd" "$S"/
cp "$W/LICENSE" "$W/NOTICE" "$W/THIRD-PARTY-NOTICES.md" "$S"/   # Apache-2.0 §4: licence and NOTICE travel with the bundle
find "$S" -name __pycache__ -prune -exec rm -rf {} +
CFLAGS="-O2 -march=x86-64-v2 -mtune=generic -static -pthread -Wall"
gcc $CFLAGS -o "$S/bin/memlat" "$W/benchcore/native/memlat.c" -lm
gcc $CFLAGS -o "$S/bin/membw" "$W/benchcore/native/membw.c" -lm
gcc $CFLAGS -ffp-contract=off -o "$S/bin/cpubench" "$W/benchcore/native/cpubench.c" -lm
# gpubench loads the OpenCL runtime with dlopen, so unlike the other helpers it is dynamically linked (libc and libm
# only). It must still start on every supported distribution: refuse a build that needs a glibc newer than 2.34.
gcc -O2 -Wall -Wextra -Werror -o "$S/bin/gpubench" "$W/benchcore/native/gpubench.c" -lm -ldl
NEED=$(objdump -T "$S/bin/gpubench" | grep -o 'GLIBC_[0-9.]*' | sort -Vu | tail -1)
[ "$(printf '%s\n' "$NEED" GLIBC_2.34 | sort -V | tail -1)" = GLIBC_2.34 ] || { echo "gpubench needs $NEED (limit GLIBC_2.34)" >&2; exit 1; }
strip "$S/bin/memlat" "$S/bin/membw" "$S/bin/cpubench" "$S/bin/gpubench"
# AArch64 helpers (Debian gcc-aarch64-linux-gnu + libc6-dev-arm64-cross); the installer selects them on aarch64 hosts.
ACC=$(command -v aarch64-linux-gnu-gcc || true)
if [ -n "$ACC" ]; then
  mkdir -p "$S/bin/aarch64"
  ACFLAGS="-O2 -march=armv8-a -mtune=generic -static -pthread -Wall"
  "$ACC" $ACFLAGS -o "$S/bin/aarch64/memlat" "$W/benchcore/native/memlat.c" -lm
  "$ACC" $ACFLAGS -o "$S/bin/aarch64/membw" "$W/benchcore/native/membw.c" -lm
  aarch64-linux-gnu-strip "$S/bin/aarch64/memlat" "$S/bin/aarch64/membw"
elif [ "${RIZOBENCH_REQUIRE_AARCH64:-0}" = 1 ]; then
  echo "aarch64 helpers required but aarch64-linux-gnu-gcc is not installed" >&2; exit 1
else
  echo "note: aarch64-linux-gnu-gcc not installed; the Linux bundle has x86-64 memory helpers only" >&2
fi
# Licences and exact source packages of the statically linked C runtime (glibc, libgcc) for each architecture.
bash "$ROOT/scripts/toolchain-licences.sh" "$S/licenses" gcc ${ACC:+"$ACC"}
printf '%s\n%s\n' "$VERSION" "$COMMIT$DIRTY" > "$S/VERSION"
mkdir -p "$OUT"
# Git archive and Docker COPY can assign different modes to the same source directories.
# Keep executable bits on scripts and helpers, and restrict writes to the owner.
tar --sort=name --mode='u+rwX,go+rX,go-w' --owner=0 --group=0 --numeric-owner --mtime="@$MTIME" -czf "$OUT/$NAME" -C "$S" .
SHA=$(sha256sum "$OUT/$NAME" | cut -d' ' -f1)
RB_STAGE="$S" python3 - "$OUT" "$NAME" "$VERSION" "$SHA" "$COMMIT$DIRTY" <<'PY'
import json, sys, time, os
out, name, ver, sha, commit = sys.argv[1:]
arches = ["x86_64"] + (["aarch64"] if os.path.isdir(os.path.join(os.environ["RB_STAGE"], "bin", "aarch64")) else [])
built = int(os.environ["SOURCE_DATE_EPOCH"]) if os.environ.get("SOURCE_DATE_EPOCH") else time.time()
m = {"version": ver, "file": name, "sha256": sha, "commit": commit, "built": built, "cflags": "-O2 -march=x86-64-v2 -static -lm",
     "platform": "linux", "native_arches": arches}
tmp = os.path.join(out, ".manifest.json.tmp")
open(tmp, "w").write(json.dumps(m, indent=1))
os.replace(tmp, os.path.join(out, "manifest.json"))
print(json.dumps(m))
PY
}

build_win64() {
MINGW=$(command -v x86_64-w64-mingw32-gcc-posix || true)
[ -n "$MINGW" ] || { echo "win64 target needs gcc-mingw-w64-x86-64-posix" >&2; exit 1; }
LOCK="$W/agent/windows/python-embed.json"
PYFILE=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["file"])' "$LOCK")
PYURL=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["url"])' "$LOCK")
PYSHA=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["sha256"])' "$LOCK")
CACHE=${RIZOBENCH_BUILD_CACHE:-$HOME/.cache/rizobench-build}
mkdir -p "$CACHE"
if ! echo "$PYSHA  $CACHE/$PYFILE" | sha256sum -c --status 2>/dev/null; then
  rm -f "$CACHE/$PYFILE.part"
  curl -fsSL --proto '=https' --tlsv1.2 -o "$CACHE/$PYFILE.part" "$PYURL"
  echo "$PYSHA  $CACHE/$PYFILE.part" | sha256sum -c --status || { rm -f "$CACHE/$PYFILE.part"; echo "CPython embeddable zip does not match the pinned SHA-256" >&2; exit 1; }
  mv "$CACHE/$PYFILE.part" "$CACHE/$PYFILE"
fi
WS="$W/win64"; mkdir -p "$WS/app" "$WS/bin"
cp -a "$W/benchcore" "$W/rizobench_agent" "$WS/app"/
rm -rf "$WS/app/benchcore/native"
find "$WS" -name __pycache__ -prune -exec rm -rf {} +
WFLAGS="-O2 -march=x86-64-v2 -mtune=generic -static -Wall"
"$MINGW" $WFLAGS -o "$WS/bin/memlat.exe" "$W/benchcore/native/memlat.c" -lm
"$MINGW" $WFLAGS -o "$WS/bin/membw.exe" "$W/benchcore/native/membw.c" -lm
"$MINGW" $WFLAGS -ffp-contract=off -o "$WS/bin/cpubench.exe" "$W/benchcore/native/cpubench.c" -lm
"$MINGW" $WFLAGS -Wextra -Werror -o "$WS/bin/gpubench.exe" "$W/benchcore/native/gpubench.c" -lm
"$MINGW" $WFLAGS -municode -o "$WS/bin/rizobench-svc.exe" "$W/agent/windows/rizobench-svc.c"
x86_64-w64-mingw32-strip "$WS/bin/"*.exe
bash "$ROOT/scripts/toolchain-licences.sh" "$WS/licenses" "$MINGW"   # MinGW-w64 runtime and libgcc notices
cp -a "$W/agent/windows/install.ps1" "$W/agent/windows/uninstall.ps1" "$WS"/
cp "$W/LICENSE" "$W/NOTICE" "$W/THIRD-PARTY-NOTICES.md" "$WS"/
# The embeddable distribution's LICENSE.txt omits CPython's "Incorporated Software" notices and HACL*; ship both.
LIC="$W/agent/runtime-licences"
echo "0d4c04850f7320219853c3c9d20cf9d2c6916524030e147f220f2b96b5ae8aeb  $LIC/cpython-3.15.2-license.rst" | sha256sum -c --status ||
  { echo "agent/runtime-licences/cpython-3.15.2-license.rst does not match its pinned SHA-256" >&2; exit 1; }
python3 -c 'import json,sys; v=json.load(open(sys.argv[1]))["version"]; sys.exit(0 if v == "3.15.2" else "python-embed.json pins %s; refresh agent/runtime-licences for it" % v)' "$LOCK"
mkdir -p "$WS/python/licenses"
cp "$LIC/cpython-3.15.2-license.rst" "$WS/python/licenses/CPython-incorporated-software.rst"
cp "$LIC/LICENSE.hacl-star.txt" "$WS/python/licenses/LICENSE.hacl-star.txt"
printf '%s\r\n%s\r\n' "$VERSION" "$COMMIT$DIRTY" > "$WS/VERSION"
WNAME="rizobench-agent-win64-$VERSION-$COMMIT$DIRTY.zip"
mkdir -p "$OUT"
python3 -I - "$WS" "$CACHE/$PYFILE" "$LOCK" "$OUT/$WNAME" "$MTIME" <<'PY'
# Deterministic zip: sorted entries, fixed timestamps. The CPython runtime goes under python\ with its ._pth extended
# by ..\app (paths in ._pth are relative to its directory), so `python.exe -I -m rizobench_agent` finds the agent while
# staying isolated from any other Python on the machine.
import json, os, sys, time, zipfile
stage, pyzip, lock, out, mtime = sys.argv[1:]
lk = json.load(open(lock))
ts = time.gmtime(max(int(mtime), 315532800))[:6]
entries = []
with zipfile.ZipFile(pyzip) as z:
    for n in z.namelist():
        if n.endswith("/") or ".." in n.split("/") or n.startswith("/"):
            continue
        data = z.read(n)
        if n == lk["pth"]:
            data = (f"{lk['pth'].replace('._pth', '.zip')}\r\n.\r\n..\\app\r\n\r\n# rizobench: site disabled (isolated runtime)\r\n#import site\r\n").encode()
        entries.append(("python/" + n, data))
for root, dirs, files in os.walk(stage):
    for f in files:
        p = os.path.join(root, f)
        entries.append((os.path.relpath(p, stage).replace(os.sep, "/"), open(p, "rb").read()))
tmp = out + ".part"
with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
    for name, data in sorted(entries):
        zi = zipfile.ZipInfo(name, ts)
        zi.compress_type = zipfile.ZIP_DEFLATED
        zi.external_attr = 0o644 << 16
        z.writestr(zi, data)
os.replace(tmp, out)
PY
WSHA=$(sha256sum "$OUT/$WNAME" | cut -d' ' -f1)
python3 - "$OUT" "$WNAME" "$VERSION" "$WSHA" "$COMMIT$DIRTY" "$LOCK" <<'PY'
import json, sys, time, os
out, name, ver, sha, commit, lock = sys.argv[1:]
lk = json.load(open(lock))
built = int(os.environ["SOURCE_DATE_EPOCH"]) if os.environ.get("SOURCE_DATE_EPOCH") else time.time()
m = {"version": ver, "file": name, "sha256": sha, "commit": commit, "built": built, "platform": "windows",
     "arch": "amd64", "python": {"version": lk["version"], "sha256": lk["sha256"]}, "cflags": "mingw-w64 -O2 -march=x86-64-v2 -static"}
tmp = os.path.join(out, ".manifest-win64.json.tmp")
open(tmp, "w").write(json.dumps(m, indent=1))
os.replace(tmp, os.path.join(out, "manifest-win64.json"))
print(json.dumps(m))
PY
}

case "$TARGET" in
  linux) build_linux ;;
  win64) build_win64 ;;
  all)   build_linux; build_win64 ;;
esac
