#!/usr/bin/env python3
"""Collect the licence texts for the CPython runtime staged into the macOS agent bundle, and refuse to build if the
runtime contains anything they do not cover.

    macos_runtime_licences.py STAGED_PYTHON_DIR FULL_DIST_PYTHON_DIR EXTRA_LICENCE_DIR RELEASE

STAGED_PYTHON_DIR is the bundle's ``python/`` directory after pruning. FULL_DIST_PYTHON_DIR is the ``python/``
directory of the matching python-build-standalone *full* distribution (same release, same build), which carries
``PYTHON.json`` (per-extension link and licence metadata) and ``licenses/``. EXTRA_LICENCE_DIR holds texts this
repository supplies itself (software incorporated in CPython's source that upstream's licence file omits).

Checks, each fatal:
  * every extension module present in the staged runtime (built in or in lib-dynload) links only static libraries
    named in COMPONENTS below and system libraries or frameworks named in SYSTEM_LINKS;
  * the versions the runtime reports for OpenSSL, SQLite, expat and libmpdec equal the pinned versions;
  * every Mach-O file in the staged runtime links only macOS system libraries or the bundled libpython, and the only
    shared libraries shipped are libpython and lib-dynload extension modules.
Output: ``python/licenses/`` with one text per component and ``python/licenses/README.txt`` indexing them; the
component list is also printed as JSON for the bundle manifest.
"""
import json
import os
import shutil
import subprocess
import sys

# Static libraries that python-build-standalone links into the runtime: link name -> component. Versions are those
# pinned by python-build-standalone release 20261123 (pythonbuild/downloads.json); update them together with the
# runtime pin in build-agent-macos-bundle.sh.
COMPONENTS = {
    "ssl": ("OpenSSL", "3.5.9", "Apache-2.0", "LICENSE.openssl-3.txt"),
    "crypto": ("OpenSSL", "3.5.9", "Apache-2.0", "LICENSE.openssl-3.txt"),
    "sqlite3": ("SQLite", "3.54.1", "blessing (public domain)", "LICENSE.sqlite.txt"),
    "expat": ("expat", "2.10.0", "MIT", "LICENSE.expat.txt"),
    "mpdec": ("mpdecimal (libmpdec)", "4.0.0", "BSD-2-Clause", "LICENSE.mpdecimal.txt"),
    "lzma": ("xz (liblzma)", "5.8.4", "0BSD", "LICENSE.liblzma.txt"),
    "bz2": ("bzip2 (libbzip2)", "1.0.8", "bzip2-1.0.6", "LICENSE.bzip2.txt"),
    "ffi": ("libffi", "3.8.1", "MIT", "LICENSE.libffi.txt"),
    "uuid": ("libuuid", "1.0.3", "BSD-3-Clause", "LICENSE.libuuid.txt"),
}
# Always present: the interpreter itself (its full licence, including the "Licenses and Acknowledgements for
# Incorporated Software" section that the install_only archive's LICENSE.txt lacks) and HACL* (CPython's built-in
# hash implementations in Modules/_hacl, MIT, not listed in CPython 3.12's licence file).
ALWAYS = [
    ("CPython", None, "PSF-2.0 (with incorporated software)", "LICENSE.cpython.txt", "full"),
    ("HACL* (CPython Modules/_hacl)", "as in CPython 3.12", "MIT", "LICENSE.hacl-star.txt", "extra"),
]
# Linked from macOS itself and not redistributed.
SYSTEM_LINKS = {"dl", "pthread", "m", "c", "z", "ncurses", "panel", "edit", "readline",
                "CoreFoundation", "SystemConfiguration", "Security", "Carbon"}
PROBE = r"""
import json, os, sys, ssl, sqlite3, pyexpat, decimal
dyn = sorted(n.split(".")[0] for n in os.listdir(os.path.join(sys.prefix, "lib", "python%d.%d" % sys.version_info[:2], "lib-dynload")))
print(json.dumps({"python": "%d.%d.%d" % sys.version_info[:3], "builtin": sorted(sys.builtin_module_names), "dynload": dyn,
                  "OpenSSL": ssl.OPENSSL_VERSION.split()[1], "SQLite": sqlite3.sqlite_version,
                  "expat": pyexpat.EXPAT_VERSION.split("_", 1)[1], "mpdecimal (libmpdec)": decimal.__libmpdec_version__}))
"""


def die(msg):
    sys.exit("macos_runtime_licences: " + msg)


def macho_files(root):
    for d, _, files in os.walk(root):
        for f in files:
            p = os.path.join(d, f)
            if os.path.islink(p) or not os.path.isfile(p):
                continue
            with open(p, "rb") as fh:
                if fh.read(4) in (b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe"):
                    yield p


def main():
    stage, full, extra, release = sys.argv[1:5]
    meta = json.load(open(os.path.join(full, "PYTHON.json")))
    probe = json.loads(subprocess.check_output([os.path.join(stage, "bin", "python3"), "-I", "-c", PROBE], text=True))
    if probe["python"] != meta["python_version"]:
        die("staged runtime %s does not match the full distribution %s" % (probe["python"], meta["python_version"]))

    used = {}
    exts = meta["build_info"]["extensions"]
    present = set(probe["builtin"]) | set(probe["dynload"])
    for name in sorted(present & set(exts)):
        variants = exts[name]
        v = next((x for x in variants if x.get("variant") == "default"), variants[0])
        for link in v.get("links", []):
            if link.get("path_static"):
                if link["name"] not in COMPONENTS:
                    die("extension %s statically links %s, which has no licence entry" % (name, link["name"]))
                used.setdefault(link["name"], set()).add(name)
            elif link["name"] not in SYSTEM_LINKS:
                die("extension %s links %s, which is not a macOS system library; prune it or add its licence" % (name, link["name"]))
    for link in meta["build_info"]["core"].get("links", []):
        if link.get("path_static") or link["name"] not in SYSTEM_LINKS:
            die("the core links %s, which is not covered" % link["name"])

    for comp, ver, *_ in COMPONENTS.values():
        if comp in probe and probe[comp] != ver:
            die("%s reports %s but %s is pinned" % (comp, probe[comp], ver))

    libdir = os.path.join(stage, "lib")
    dynload = os.path.join(libdir, "python%s" % meta["python_major_minor_version"], "lib-dynload")
    libpython = "libpython%s.dylib" % meta["python_major_minor_version"]
    for p in macho_files(stage):
        if p.endswith((".dylib", ".so")) and not (p == os.path.join(libdir, libpython) or os.path.dirname(p) == dynload):
            die("unexpected shared library %s" % os.path.relpath(p, stage))
        deps = subprocess.check_output(["otool", "-L", p], text=True).splitlines()[1:]
        for dep in (d.strip().split(" (")[0] for d in deps):
            if dep.startswith(("/usr/lib/", "/System/Library/")) or dep.endswith("/" + libpython):
                continue
            die("%s links %s" % (os.path.relpath(p, stage), dep))

    out = os.path.join(stage, "licenses")
    os.makedirs(out, exist_ok=True)
    rows, seen = [], set()
    for comp, ver, spdx, fname, src in ALWAYS:
        shutil.copyfile(os.path.join(full if src == "full" else extra, fname if src == "extra" else "licenses/" + fname),
                        os.path.join(out, fname))
        rows.append((comp, ver or probe["python"], spdx, fname, "the interpreter" if src == "full" else "built into the interpreter"))
    for link in sorted(used, key=lambda k: COMPONENTS[k][0]):
        comp, ver, spdx, fname = COMPONENTS[link]
        if comp in seen:
            continue
        seen.add(comp)
        mods = sorted(set().union(*(used[k] for k in used if COMPONENTS[k][0] == comp)))
        shutil.copyfile(os.path.join(full, "licenses", fname), os.path.join(out, fname))
        rows.append((comp, ver, spdx, fname, "statically linked into " + ", ".join(mods)))
    with open(os.path.join(out, "README.txt"), "w") as f:
        f.write("Third-party software in this Python runtime (python-build-standalone %s, CPython %s, aarch64-apple-darwin).\n"
                "Each component's licence text is in the file named. Tcl/Tk, tkinter, IDLE and pip are not included.\n"
                "zlib, ncurses and libedit are used from macOS and are not redistributed.\n\n"
                % (release, probe["python"]))
        for r in rows:
            f.write("%-32s %-22s %-38s %-24s %s\n" % r)
    print(json.dumps([{"component": r[0], "version": r[1], "licence": r[2], "file": "python/licenses/" + r[3]} for r in rows]))


if __name__ == "__main__":
    main()
