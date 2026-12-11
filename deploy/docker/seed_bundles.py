"""Copy the agent bundles built into the image into BENCHLAB_BUNDLE_DIR (the data volume).

Bundle filenames include version and commit, but a rebuild can produce different bytes under the same name. A manifest
is only replaced after its bundle file is in place and verified. Existing files with a different checksum are replaced
atomically before the manifest is published. Bundles the operator added (for example a macOS bundle under macos/) are left
alone unless the image carries one too. Older bundle files are kept so the UI can still identify older agents.
"""
import hashlib
import json
import os
import shutil
import sys
from pathlib import Path

SRC = Path(os.environ.get("BENCHLAB_IMAGE_BUNDLES", "/opt/benchlab/bundles"))
DATA = Path(os.environ.get("BENCHLAB_DATA", "/data"))
DST = Path(os.environ.get("BENCHLAB_BUNDLE_DIR", str(DATA / "agent-bundle")))
MANIFESTS = [("", "manifest.json"), ("", "manifest-win64.json"), ("macos", "manifest.json")]


def sha256(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def seed_one(sub, name):
    src_m = SRC / sub / name
    if not src_m.is_file():
        return None
    m = json.loads(src_m.read_text())
    fname = m.get("file", "")
    if not fname or "/" in fname or fname.startswith("."):
        raise SystemExit(f"seed: malformed manifest {src_m}")
    src_b, dst_dir = SRC / sub / fname, DST / sub
    if sha256(src_b) != m.get("sha256"):
        raise SystemExit(f"seed: {src_b} does not match its manifest checksum")
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst_b, dst_m = dst_dir / fname, dst_dir / name
    if not dst_b.is_file() or sha256(dst_b) != m["sha256"]:
        tmp = dst_dir / f".{fname}.part"
        shutil.copyfile(src_b, tmp)
        os.replace(tmp, dst_b)
    try:
        current = json.loads(dst_m.read_text())
    except (OSError, ValueError):
        current = {}
    if current.get("sha256") == m["sha256"]:
        return f"{sub or 'linux/windows'}:{name} unchanged ({m['version']})"
    tmp = dst_dir / f".{name}.part"
    tmp.write_text(json.dumps(m, indent=1))
    os.replace(tmp, dst_m)
    return f"{sub or 'linux/windows'}:{name} -> {fname}"


def main():
    if not SRC.is_dir():
        print("seed: image carries no bundles", file=sys.stderr)
        return 0
    for sub, name in MANIFESTS:
        r = seed_one(sub, name)
        if r:
            print("seed:", r)
    return 0


if __name__ == "__main__":
    sys.exit(main())
