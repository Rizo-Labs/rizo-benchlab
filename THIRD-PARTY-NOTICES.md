# Third-party notices

Rizo BenchLab includes, links or redistributes the components below. Each remains under its own licence. This file
covers the source tree, the container image, and the agent bundles the server publishes.

## Vendored in the source tree

| Component | Version | Licence | Location |
|---|---|---|---|
| Chart.js | 4.6.2 | MIT | `static/vendor/chart.umd.js` (licence: `static/vendor/LICENSE-Chart.js.txt`) |
| IBM Plex Sans (variable, Latin subset), via `@fontsource-variable/ibm-plex-sans` | 5.3.0 | SIL OFL 1.1 | `static/vendor/fonts/` (licence: `LICENSE-IBM-Plex-OFL.txt`) |
| IBM Plex Mono 400/500/600 (Latin subset), via `@fontsource/ibm-plex-mono` | 5.3.0 | SIL OFL 1.1 | `static/vendor/fonts/` |

The native benchmark helpers (`benchcore/native/*.c`) and the Windows service host (`agent/windows/rizobench-svc.c`)
are original BenchLab code. `membw` implements kernels in the style of John McCalpin's STREAM benchmark (copy, scale,
add, triad), but it is not STREAM. Its results are reported as "STREAM-style" and are not STREAM benchmark results in
the sense of the STREAM run rules.

## Python packages (server; installed from PyPI with pinned hashes, `requirements.lock`)

| Package | Licence | Package | Licence |
|---|---|---|---|
| fastapi | MIT | starlette | BSD-3-Clause |
| pydantic, pydantic-core | MIT | uvicorn | BSD-3-Clause |
| argon2-cffi, argon2-cffi-bindings (bundles libargon2: CC0-1.0 / Apache-2.0) | MIT | httptools | MIT |
| uvloop | MIT / Apache-2.0 | watchfiles | MIT |
| websockets | BSD-3-Clause | anyio | MIT |
| h11 | MIT | idna | BSD-3-Clause |
| click | BSD-3-Clause | python-dotenv | BSD-3-Clause |
| pyyaml | MIT | cffi | MIT-0 |
| pycparser | BSD-3-Clause | typing-extensions | PSF-2.0 |
| typing-inspection, annotated-types, annotated-doc | MIT | opentelemetry-api | Apache-2.0 |

Development and test only (not redistributed): pytest (MIT), playwright (Apache-2.0), httpx and httpcore
(BSD-3-Clause), certifi (MPL-2.0), pluggy (MIT), iniconfig (MIT), packaging (Apache-2.0 OR BSD-2-Clause), pygments
(BSD-2-Clause) and greenlet (MIT AND PSF-2.0).

The Linux agent uses the Python standard library only.

## Redistributed in agent bundles

| Bundle | Component | Licence | Notes |
|---|---|---|---|
| Linux (`rizobench-agent-*.tar.gz`) | GNU C Library, statically linked into `bin/memlat`, `bin/membw`, `bin/cpubench` and `bin/aarch64/*` | LGPL-2.1-or-later | `licenses/LGPL-2.1.txt` and `licenses/copyright.libc6-dev*` in the bundle; source: see "Static glibc" below. |
| Linux | libgcc (static) | GPL-3.0 with the GCC Runtime Library Exception | The exception permits redistribution of the linked helpers. Text: `licenses/copyright.libgcc-*`. |
| Windows (`rizobench-agent-win64-*.zip`) | CPython 3.15 embeddable distribution, pinned in `agent/windows/python-embed.json` | PSF-2.0, plus component licences | `python\LICENSE.txt` (from python.org) carries the PSF licence and the texts for bzip2, libffi, Zstandard, OpenSSL (Apache-2.0) and Tcl/Tk. `python\licenses\` adds CPython's notices for incorporated software (expat, libmpdec, mimalloc, zlib and others; `Doc/license.rst` of 3.15.2) and HACL* (MIT). SQLite is public domain; xz/liblzma (0BSD) and libtommath (Unlicense) require no notice. |
| Windows | MinGW-w64 runtime and winpthreads, statically linked into `*.exe` | ZPL-2.1 / MIT / BSD, with some public-domain parts | Notices: `licenses\copyright.mingw-w64-x86-64-dev` and, for libgcc, `licenses\copyright.gcc-mingw-w64-x86-64-posix` in the bundle. |
| macOS (`rizobench-agent-macos-arm64-*.tar.gz`) | CPython 3.12 from python-build-standalone, pinned in `scripts/build-agent-macos-bundle.sh` | PSF-2.0 | Complete CPython licence including incorporated software. |
| macOS | Statically linked into that runtime: OpenSSL 3.5 (Apache-2.0), SQLite (public domain), expat (MIT), mpdecimal (BSD-2-Clause), xz/liblzma (0BSD), bzip2 (bzip2-1.0.6), libffi (MIT), libuuid (BSD-3-Clause), HACL* (MIT) | as listed | One text per component in `python/licenses/`, indexed with exact versions in `python/licenses/README.txt` and the bundle's `manifest.json`. zlib, ncurses and libedit are used from macOS, not shipped. Tcl/Tk and pip are not included. |

### Static glibc

The Linux helpers are linked statically so that one bundle runs on every supported distribution. They are built in
the pinned Debian 13 image named in the `Dockerfile` (`DEBIAN_IMAGE`), both for the released bundles and for those
inside the server image. Each Linux bundle records the exact Debian packages it was linked against in
`licenses/SOURCES.txt` (the x86-64 C library from the `glibc` source package; the AArch64 one from
`cross-toolchain-base`, built from the `glibc` version named in its `built-using` field) and carries the LGPL-2.1 text
and those packages' copyright files.

The complete corresponding source of that C library is attached to every GitHub release as
`rizo-benchlab-glibc-source-<version>.tar`: the Debian source packages (`.dsc`, upstream tarball and Debian patches) of
each glibc version used and of `cross-toolchain-base`, with a README listing their SHA-256 sums. To satisfy LGPL-2.1
§6, the complete source of the helpers and their exact build commands are in this repository
(`benchcore/native/` and `scripts/build-agent-bundle.sh`), so you can relink them against a modified C library.

### The GPU helper and OpenCL

`bin/gpubench` is the one Linux helper that is linked dynamically, against the host's own C library, because a
statically linked program cannot load a GPU vendor's OpenCL driver. It contains no part of the GNU C Library beyond
the start-up files, which glibc licenses for unrestricted linking.

BenchLab ships no OpenCL implementation, loader or header. `gpubench` declares the handful of OpenCL functions and
constants it uses itself and opens the OpenCL runtime that is already installed on the machine (the vendor's driver,
Mesa, or the macOS framework) at run time. Those runtimes are not redistributed and are never installed by BenchLab.

## Tools installed on agent hosts (not redistributed)

The agent invokes these as separate processes. They come from the operating system's signed package repositories and
are never bundled: sysbench (GPL-2.0), fio (GPL-2.0), stress-ng (GPL-2.0), OpenSSL (Apache-2.0), numactl (GPL-2.0 /
LGPL-2.1) and dmidecode (GPL-2.0).

## Container image

The server image is based on the official `python:3.13-slim` image (Debian 13 packages under their respective
licences). The Compose stack also runs the official `caddy` image (Apache-2.0). Package and licence inventories for
each published image are attached to its release as an SPDX SBOM.
