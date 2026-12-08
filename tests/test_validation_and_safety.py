"""Job validation, the tool allow-list, storage guards and the agent's local safety policy."""
import os
import threading

import pytest

from benchcore import benchmarks as b
from benchcore.runner import Ctx, ToolError, tool_path
from rizobench_agent.policy import HostBusy, Policy, PolicyError, render_default

GOOD = {"duration": 5, "storage_mb": 256, "mem_mb": 64, "max_threads": 2, "tests": ["cpu.int_single"]}


def test_valid_config_roundtrip():
    out = b.validate_config(GOOD)
    assert out["tests"] == ["cpu.int_single"] and out["scratch"] == "default"


@pytest.mark.parametrize("patch", [
    {"duration": 0}, {"duration": 61}, {"duration": "5"}, {"duration": True}, {"storage_mb": 70000}, {"storage_mb": 1},
    {"mem_mb": 100000}, {"max_threads": 0}, {"max_threads": 10_000}, {"tests": []}, {"tests": ["rm -rf /"]},
    {"tests": "cpu.int_single"}, {"scratch": "../etc"}, {"scratch": "/dev/sda"}, {"command": "id"}])
def test_limits_enforced(patch):
    with pytest.raises(ValueError):
        b.validate_config({**GOOD, **patch})


def test_threads_capped_by_host_limit():
    with pytest.raises(ValueError):
        b.validate_config({**GOOD, "max_threads": 9}, ncpu_limit=8)


def test_tool_allowlist_blocks_arbitrary_commands(tmp_path):
    for bad in ("bash", "sh", "rm", "python3", "../bin/sh", "curl"):
        with pytest.raises(ToolError):
            tool_path(bad, tmp_path)


def test_ctx_exec_refuses_non_allowlisted(tmp_path):
    c = Ctx(tmp_path / "w", GOOD, bin_dir=tmp_path, scratch_root=tmp_path, abort=lambda: None)
    with pytest.raises(ToolError):
        c.exec(["bash", "-c", "echo pwned"], 5)
    with pytest.raises(ToolError):
        c.exec(["sysbench", "cpu", "run"], 5, prefix=["sh", "-c"])


@pytest.fixture
def tmp_path(tmp_path_factory):
    """Storage guards refuse tmpfs (/tmp is tmpfs on many distributions), so these tests use a directory on the real test disk."""
    import uuid
    from tests.conftest import TEST_ROOT
    d = TEST_ROOT / ("st-" + uuid.uuid4().hex[:8])
    d.mkdir(parents=True)
    yield d
    import shutil
    shutil.rmtree(d, ignore_errors=True)


def _ctx(tmp_path, **policy):
    return Ctx(tmp_path / "job", GOOD, bin_dir=tmp_path, scratch_root=tmp_path / "job", abort=lambda: None,
               min_free_gb=1, policy=policy)


def test_storage_guard_stays_inside_scratch_and_never_overwrites(tmp_path):
    ctx = _ctx(tmp_path)
    (tmp_path / "job").mkdir()
    with pytest.raises(ToolError, match="escapes"):
        b.storage_guard(ctx, "/etc/passwd", 64)
    with pytest.raises(ToolError, match="escapes"):
        b.storage_guard(ctx, str(tmp_path / "job" / ".." / "x"), 64)
    existing = tmp_path / "job" / "fio-x.dat"
    existing.write_text("precious")
    with pytest.raises(ToolError, match="overwrite"):
        b.storage_guard(ctx, existing, 64)
    assert existing.read_text() == "precious"
    link = tmp_path / "job" / "fio-link.dat"
    os.symlink("/etc/hostname", link)
    with pytest.raises(ToolError):
        b.storage_guard(ctx, link, 64)


def test_storage_guard_policy_cap_and_free_space(tmp_path):
    (tmp_path / "job").mkdir()
    with pytest.raises(ToolError, match="policy limit"):
        b.storage_guard(_ctx(tmp_path, max_storage_mb=128), tmp_path / "job" / "f", 256)
    c = _ctx(tmp_path)
    c.min_free_gb = 10_000_000
    with pytest.raises(ToolError, match="insufficient free space"):
        b.storage_guard(c, tmp_path / "job" / "f", 64)


def test_fio_never_targets_block_devices():
    import inspect
    src = inspect.getsource(b._fio)
    assert "/dev/" not in src and "storage_guard" in src and "--filename" in src


def test_thread_ladder():
    assert b.thread_ladder(12) == [1, 2, 4, 8, 12]
    assert b.thread_ladder(1) == [1]


def test_saturation_detection():
    assert b.is_saturating({"max_threads": 8, "tests": ["cpu.int_multi"]}, 8)
    assert not b.is_saturating({"max_threads": 4, "tests": ["cpu.int_multi"]}, 8)
    assert not b.is_saturating({"max_threads": 8, "tests": ["cpu.int_single", "mem.latency", "sto.seq"]}, 8)


def test_duplicate_tests_are_collapsed():
    assert b.validate_config({**GOOD, "tests": ["cpu.int_single"] * 2})["tests"] == ["cpu.int_single"]


# ---------------------------------------------------------------- local policy (agent side)
def _policy(tmp_path, klass="vm", extra="", logical=16, mem_kib=32 * 1048576):
    text = render_default(klass, str(tmp_path / "scratch"))
    p = tmp_path / "policy.conf"
    p.write_text(text.replace("[scratch]", extra + "\n[scratch]") if extra else text)
    return Policy.load(p, logical=logical, mem_total_kib=mem_kib)


FACTS = {"logical_cpus": 16, "mem_total_kib": 32 * 1048576, "mem_available_kib": 24 * 1048576, "loadavg": [0.1, 0.1, 0.1]}


def _job(**cfg):
    return {"config": {"duration": 2, "storage_mb": 64, "mem_mb": 32, "tests": ["cpu.int_multi"], "max_threads": 4} | cfg,
            "confirm_saturation": False}


def test_physical_defaults_allow_full_topology_with_confirmation(tmp_path):
    # Generation-2 policy: a physical host may use every logical CPU and its scratch storage, but because it is production
    # every saturating or storage job must carry the operator's explicit confirmation.
    p = _policy(tmp_path, "physical")
    assert p.d["production"] and p.d["max_workers"] == 16 and p.d["allow_saturation"] and p.d["policy_generation"] == 2
    assert set(p.d["allowed_categories"]) == {"cpu", "memory", "storage"}
    with pytest.raises(PolicyError, match="production"):
        p.check_job(_job(tests=["sto.seq"]), FACTS)
    assert p.check_job(dict(_job(tests=["sto.seq"]), confirm_production=True), FACTS)["tests"] == ["sto.seq"]
    with pytest.raises(PolicyError, match="confirm"):
        p.check_job(_job(max_threads=16), FACTS)
    assert p.check_job(dict(_job(max_threads=16), confirm_saturation=True), FACTS)["max_threads"] == 16


def test_local_policy_can_still_restrict(tmp_path):
    text = render_default("physical", str(tmp_path / "scratch")).replace("allow_saturation = yes", "allow_saturation = no") \
        .replace("allowed_categories = cpu,memory,storage", "allowed_categories = cpu,memory")
    f = tmp_path / "restricted.conf"
    f.write_text(text.replace("[scratch]", "max_workers = 8\n[scratch]"))
    r = Policy.load(f, logical=16, mem_total_kib=32 * 1048576)
    assert r.d["max_workers"] == 8 and not r.d["allow_saturation"]
    with pytest.raises(PolicyError):
        r.check_job(dict(_job(tests=["sto.seq"]), confirm_production=True), FACTS)
    with pytest.raises(PolicyError):
        r.check_job(dict(_job(max_threads=9), confirm_saturation=True), FACTS)


def test_saturation_needs_local_permission_and_confirmation(tmp_path):
    p = _policy(tmp_path, "vm")
    j = _job(max_threads=16)
    with pytest.raises(PolicyError, match="confirm"):
        p.check_job(j, FACTS)
    assert p.check_job(dict(j, confirm_saturation=True), FACTS)["max_threads"] == 16
    f = tmp_path / "nosat.conf"
    f.write_text(render_default("vm", str(tmp_path / "scratch")).replace("allow_saturation = yes", "allow_saturation = no"))
    no = Policy.load(f, logical=16, mem_total_kib=32 * 1048576)
    with pytest.raises(PolicyError, match="not permitted"):
        no.check_job(dict(j, confirm_saturation=True), FACTS)   # a local "no" can never be overridden by a request


def test_busy_host_is_refused_transiently(tmp_path):
    p = _policy(tmp_path, "vm")
    with pytest.raises(HostBusy):
        p.check_job(_job(), dict(FACTS, loadavg=[40.0, 40.0, 40.0]))
    with pytest.raises(HostBusy):
        p.check_job(_job(tests=["mem.seq"]), dict(FACTS, mem_available_kib=512 * 1024))


def test_unknown_scratch_and_bad_policy_paths(tmp_path):
    p = _policy(tmp_path, "vm")
    with pytest.raises(PolicyError):
        p.check_job(_job(scratch="other", tests=["sto.seq"]), FACTS)
    bad = tmp_path / "bad.conf"
    bad.write_text("[policy]\nclassification = vm\n[scratch]\ndefault = /dev/sda\n")
    with pytest.raises(ValueError):
        Policy.load(bad)
