"""Check the packaged Linux, Windows and macOS bundles against the image before release."""
import hashlib
import json
from pathlib import Path
import re
import sys
import tarfile


def verify(archive, image, commit, label):
    version = label.split("-")[0]
    root = f"rizo-benchlab-agent-bundles-{label}"
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("expected full Git commit")
    expected = {}
    for manifest, platform, prefix, ext in (
        ("manifest.json", "linux", "rizobench-agent", "tar.gz"),
        ("manifest-win64.json", "windows", "rizobench-agent-win64", "zip"),
        ("macos/manifest.json", "macos-arm64", "rizobench-agent-macos-arm64", "tar.gz"),
    ):
        path = image / manifest
        data = path.read_bytes()
        meta = json.loads(data)
        filename = f"{prefix}-{version}-{commit[:12]}.{ext}"
        if (meta["platform"], meta["commit"], meta["version"], meta["file"]) != (
                platform, commit[:12], version, filename):
            raise ValueError(f"incorrect platform, revision, version or filename in {manifest}")
        bundle = path.with_name(filename)
        with bundle.open("rb") as f:
            digest = hashlib.file_digest(f, "sha256").hexdigest()
        if digest != meta["sha256"]:
            raise ValueError(f"checksum mismatch for {filename}")
        expected[manifest] = hashlib.sha256(data).hexdigest()
        expected[bundle.relative_to(image).as_posix()] = digest

    files = {p.relative_to(image).as_posix() for p in image.rglob("*") if not p.is_dir()}
    if files != set(expected):
        raise ValueError("unexpected files in image bundles")
    # Read the actual tar entries, including duplicate names, without extracting untrusted paths.
    with tarfile.open(archive, "r|gz") as tar:
        for entry in tar:
            if entry.isdir():
                continue
            folder, _, name = entry.name.partition("/")
            if not entry.isfile() or folder != root or name not in expected:
                raise ValueError(f"unexpected or duplicate release entry: {entry.name}")
            with tar.extractfile(entry) as f:
                if hashlib.file_digest(f, "sha256").hexdigest() != expected.pop(name):
                    raise ValueError(f"image and release differ for {name}")
    if expected:
        raise ValueError(f"missing release entries: {sorted(expected)}")


if __name__ == "__main__":
    archive, image, commit, label = sys.argv[1:]
    verify(Path(archive), Path(image), commit, label)
    print(f"Verified Linux, Windows and macOS bundles and manifests for {label} at {commit}")
