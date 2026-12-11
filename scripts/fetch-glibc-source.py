#!/usr/bin/env python3
"""Collect the complete corresponding source of the GNU C Library linked statically into the Linux agent helpers.

    scripts/fetch-glibc-source.py OUT.tar SOURCES.txt [SOURCES.txt ...]

Each SOURCES.txt is written by scripts/toolchain-licences.sh into a Linux bundle's licenses/ directory. From it this
script takes every glibc source version used (libc6-dev's source package, and the glibc a cross libc6-dev was built
from, per its Built-Using field) and the cross-toolchain-base source that packaged the cross library. It downloads each
Debian source package (.dsc and the files it lists) from the Debian archive, or from snapshot.debian.org for versions
no longer in the archive, verifies every file against the SHA-256 sums in its .dsc, and writes one uncompressed tar
(the parts are already compressed) with a README listing what is included and where it came from.
"""
import hashlib
import io
import json
import re
import sys
import tarfile
import time
import urllib.request

ARCHIVES = ["https://deb.debian.org/debian", "https://security.debian.org/debian-security"]
SNAPSHOT = "https://snapshot.debian.org"
UA = {"User-Agent": "rizo-benchlab-release/1 (source collection)"}


def get(url, tries=4):
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=120) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            err = e
        except OSError as e:
            err = e
        time.sleep(5 * (i + 1))
    raise SystemExit(f"fetch-glibc-source: {url}: {err}")


def wanted(paths):
    """(source package, version) pairs needed, from toolchain-licences.sh records."""
    need = set()
    for p in paths:
        for line in open(p):
            m = re.match(r"(\S+) (\S+) source=(\S+) (\S+) built-using=(.*)$", line.strip())
            if not m:
                continue
            pkg, _, src, srcver, built = m.groups()
            if pkg == "libc6-dev" and src == "glibc":
                need.add(("glibc", srcver))
            elif re.fullmatch(r"libc6-dev-[a-z0-9]+-cross", pkg):
                need.add((src, srcver))      # the packaging that built the cross library
                g = re.search(r"\bglibc \(= ([^)]+)\)", built)
                if not g:
                    raise SystemExit(f"fetch-glibc-source: {pkg} records no glibc in Built-Using")
                need.add(("glibc", g.group(1)))
    if not any(s == "glibc" for s, _ in need):
        raise SystemExit("fetch-glibc-source: no glibc found in the SOURCES.txt files")
    return sorted(need)


def dsc_files(dsc):
    """[(name, sha256, size)] from the Checksums-Sha256 field of a .dsc."""
    text = dsc.decode("utf-8", "replace")
    m = re.search(r"^Checksums-Sha256:\n((?: .+\n?)+)", text, re.M)
    if not m:
        raise SystemExit("fetch-glibc-source: .dsc has no Checksums-Sha256")
    return [(n, h, int(s)) for h, s, n in (l.split() for l in m.group(1).splitlines())]


def locate(src, ver):
    """Base URL holding src_ver.dsc: the archive pools first, then snapshot.debian.org."""
    prefix = src[:4] if src.startswith("lib") else src[0]
    name = f"{src}_{ver.split(':')[-1]}.dsc"
    for a in ARCHIVES:
        for sect in ("pool/main", "pool/updates/main"):
            base = f"{a}/{sect}/{prefix}/{src}"
            dsc = get(f"{base}/{name}")
            if dsc:
                return dsc, {n: f"{base}/{n}" for n, _, _ in dsc_files(dsc)}, base
    info = get(f"{SNAPSHOT}/mr/package/{src}/{ver}/srcfiles?fileinfo=1")
    if not info:
        raise SystemExit(f"fetch-glibc-source: {src} {ver} not found in the archive or on snapshot.debian.org")
    j = json.loads(info)
    byname = {fi["name"]: f"{SNAPSHOT}/file/{h}" for h, fis in j["fileinfo"].items() for fi in fis}
    dsc = get(byname[name])
    return dsc, byname, f"{SNAPSHOT}/package/{src}/{ver}/"


def main():
    if len(sys.argv) < 3:
        raise SystemExit(__doc__)
    out, records = sys.argv[1], sys.argv[2:]
    readme = ["Corresponding source for the GNU C Library (LGPL-2.1-or-later) statically linked into the Rizo BenchLab",
              "Linux agent helpers (bin/memlat, bin/membw, bin/cpubench, bin/aarch64/*), as Debian source packages. Unpack one with",
              "`dpkg-source -x <package>_<version>.dsc`. Each bundle's licenses/SOURCES.txt names the packages it was built",
              "with; the build commands are scripts/build-agent-bundle.sh in the BenchLab source release.", "",
              "Included (file, SHA-256, origin):"]
    members = {}
    for src, ver in wanted(records):
        dsc, urls, origin = locate(src, ver)
        name = f"{src}_{ver.split(':')[-1]}.dsc"
        members[name] = dsc
        readme.append(f"  {name}  {hashlib.sha256(dsc).hexdigest()}  {origin}")
        for n, sha, size in dsc_files(dsc):
            if n in members:
                continue
            data = get(urls[n])
            if data is None or len(data) != size or hashlib.sha256(data).hexdigest() != sha:
                raise SystemExit(f"fetch-glibc-source: {n} is missing or does not match its .dsc")
            members[n] = data
            readme.append(f"  {n}  {sha}  {origin}")
    members["README.txt"] = ("\n".join(readme) + "\n").encode()
    with tarfile.open(out, "w", format=tarfile.PAX_FORMAT) as t:
        for n in sorted(members):
            ti = tarfile.TarInfo(n)
            ti.size, ti.mtime, ti.mode, ti.uname, ti.gname = len(members[n]), 315532800, 0o644, "root", "root"
            t.addfile(ti, io.BytesIO(members[n]))
    print("\n".join(readme))


if __name__ == "__main__":
    main()
