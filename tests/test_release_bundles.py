import hashlib
import json
import tarfile

import pytest

from scripts.verify_release_bundles import verify


COMMIT = "a" * 40
LABEL = "2.7.1-beta"


@pytest.fixture
def sample(tmp_path):
    image = tmp_path / "image"
    image.mkdir()
    (image / "macos").mkdir()
    for platform, manifest, prefix, ext in (
        ("linux", "manifest.json", "rizobench-agent", "tar.gz"),
        ("windows", "manifest-win64.json", "rizobench-agent-win64", "zip"),
        ("macos-arm64", "macos/manifest.json", "rizobench-agent-macos-arm64", "tar.gz"),
    ):
        path = image / manifest
        name = f"{prefix}-2.7.1-{COMMIT[:12]}.{ext}"
        path.with_name(name).write_bytes(b"fixture")
        path.write_text(json.dumps(dict(file=name, commit=COMMIT[:12], platform=platform, version="2.7.1",
                                        sha256=hashlib.sha256(b"fixture").hexdigest())))
    archive = tmp_path / "release.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(image, arcname="rizo-benchlab-agent-bundles-" + LABEL)
    return archive, image


def test_valid_bundle_set(sample):
    verify(*sample, COMMIT, LABEL)


@pytest.mark.parametrize("name", ["manifest.json", "manifest-win64.json", "macos/manifest.json"])
def test_manifest_bytes_must_match(sample, name):
    manifest = sample[1] / name
    manifest.write_text(manifest.read_text() + "\n")
    with pytest.raises(ValueError, match="differ"):
        verify(*sample, COMMIT, LABEL)


def test_corrupt_archive_wrong_commit_and_extra_file(sample):
    with pytest.raises(ValueError, match="revision"):
        verify(*sample, "b" * 40, LABEL)
    extra = sample[1] / "stale.zip"
    extra.touch()
    with pytest.raises(ValueError, match="unexpected"):
        verify(*sample, COMMIT, LABEL)
    extra.unlink()
    next(sample[1].glob("*.zip")).write_bytes(b"tampered")
    with pytest.raises(ValueError, match="checksum"):
        verify(*sample, COMMIT, LABEL)


def test_missing_and_duplicate_entries(sample):
    archive, image = sample
    for count, reason in [(0, "missing"), (2, "duplicate")]:
        with tarfile.open(archive, "w:gz") as tar:
            for _ in range(count):
                tar.add(image / "manifest.json", arcname=f"rizo-benchlab-agent-bundles-{LABEL}/manifest.json")
        with pytest.raises(ValueError, match=reason):
            verify(archive, image, COMMIT, LABEL)
