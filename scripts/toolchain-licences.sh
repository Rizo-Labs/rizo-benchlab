#!/usr/bin/env bash
# Record the licences and exact source packages of the C runtime libraries that a compiler links statically into the
# agent's native helpers, so that each bundle carries them (LGPL-2.1 §6 for glibc; notice requirements for libgcc and
# the MinGW-w64 runtime).
#
#   scripts/toolchain-licences.sh OUTDIR COMPILER [COMPILER...]
#
# For every static library the compiler resolves (libc.a, libpthread.a, libgcc.a, libgcc_eh.a, and for MinGW
# libwinpthread.a, libmingwex.a, libmsvcrt.a), finds the Debian/Ubuntu package that owns it and writes:
#   OUTDIR/copyright.<package>   that package's copyright file (licence texts and notices)
#   OUTDIR/LGPL-2.1.txt          when glibc is linked
#   OUTDIR/SOURCES.txt           one line per package: package, version, source package and version, Built-Using
# The release workflow reads SOURCES.txt to attach the corresponding glibc source. Without dpkg (a non-Debian build
# host) it writes a note instead, or fails when RIZOBENCH_REQUIRE_LICENCES=1 (release builds).
set -euo pipefail
OUT=${1:?usage: toolchain-licences.sh OUTDIR COMPILER [COMPILER...]}; shift
[ $# -ge 1 ] || { echo "toolchain-licences.sh: no compiler given" >&2; exit 2; }
mkdir -p "$OUT"
if ! command -v dpkg-query >/dev/null 2>&1; then
  [ "${RIZOBENCH_REQUIRE_LICENCES:-0}" = 1 ] && { echo "toolchain-licences.sh: dpkg is required for a release build" >&2; exit 1; }
  echo "Built without dpkg: the C runtime's licences were not collected. See THIRD-PARTY-NOTICES.md." > "$OUT/SOURCES.txt"
  exit 0
fi
pkgs=()
for cc in "$@"; do
  for lib in libc.a libpthread.a libgcc.a libgcc_eh.a libwinpthread.a libmingwex.a libmsvcrt.a; do
    p=$("$cc" -print-file-name="$lib" 2>/dev/null || true)
    [ -n "$p" ] && [ "$p" != "$lib" ] && [ -e "$p" ] || continue
    owner=$(dpkg-query -S "$(readlink -f "$p")" 2>/dev/null | head -1 | cut -d: -f1) || true
    [ -n "$owner" ] || { echo "toolchain-licences.sh: no package owns $p" >&2; exit 1; }
    pkgs+=("$owner")
  done
done
[ ${#pkgs[@]} -gt 0 ] || { echo "toolchain-licences.sh: no static runtime libraries found" >&2; exit 1; }
: > "$OUT/SOURCES.txt"
for pkg in $(printf '%s\n' "${pkgs[@]}" | sort -u); do
  c=/usr/share/doc/$pkg/copyright
  [ -r "$c" ] || { echo "toolchain-licences.sh: $c is missing" >&2; exit 1; }
  cp -L "$c" "$OUT/copyright.$pkg"
  dpkg-query -W -f='${Package} ${Version} source=${source:Package} ${source:Version} built-using=${Built-Using}\n' "$pkg" >> "$OUT/SOURCES.txt"
done
if grep -qE '^libc6-dev(-[a-z0-9]+-cross)? ' "$OUT/SOURCES.txt"; then
  [ -r /usr/share/common-licenses/LGPL-2.1 ] || { echo "toolchain-licences.sh: LGPL-2.1 text not found" >&2; exit 1; }
  cp /usr/share/common-licenses/LGPL-2.1 "$OUT/LGPL-2.1.txt"
fi
