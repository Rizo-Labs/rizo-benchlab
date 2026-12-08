# Licence texts added to the agent bundles' Python runtimes

Texts for third-party software incorporated in CPython that the upstream runtime archives do not carry themselves.

| File | Used by | Source |
|---|---|---|
| `LICENSE.hacl-star.txt` | macOS and Windows bundles | Header of `Modules/_hacl/*.c` in CPython 3.12.16 and 3.15.2 (MIT). Not listed in CPython's own licence document. |
| `cpython-3.15.2-license.rst` | Windows bundle | `Doc/license.rst` at CPython tag v3.15.2, unmodified (SHA-256 `0d4c04850f7320219853c3c9d20cf9d2c6916524030e147f220f2b96b5ae8aeb`). Its "Licenses and Acknowledgements for Incorporated Software" section (expat, libmpdec, mimalloc, zlib, cfuhash and others) is not in the embeddable distribution's `LICENSE.txt`. |

The macOS bundle takes the other texts from the matching python-build-standalone full distribution at build time
(`scripts/macos_runtime_licences.py`); the Windows bundle build checks the pinned digest and version. When a runtime pin changes, refresh these files from the new version.
