import json
from pathlib import Path

from benchcore import benchmarks as b
from benchcore.runner import Ctx


class FakeCtx(Ctx):
    def __init__(self, tmp_path, cfg, host, output=""):
        super().__init__(tmp_path, cfg, bin_dir=tmp_path, scratch_root=tmp_path, host=host,
                         policy={"max_mem_mb": 768, "min_free_mem_mb": 0})
        self.output = output
        self.argv = []

    def exec(self, argv, timeout, merge_stderr=False, prefix=None):
        self.argv.append(list(argv))
        return self.output, ""


def cfg(**changes):
    c = {"duration": 1, "storage_mb": 64, "mem_mb": 16, "stream_mb": 0, "repeats": 1,
         "max_threads": 2, "tests": ["mem.latency"], "scratch": "default"}
    c.update(changes)
    return c


def test_platform_catalogues_keep_macos_workloads_separate():
    assert "mac.cpu.native" in b.platform_test_ids("macos")
    assert "mem.stream" in b.platform_test_ids("macos")
    assert "mac.cpu.native" not in b.platform_test_ids("linux")
    assert "cpu.int_single" in b.platform_test_ids("linux")


def test_unknown_macos_cache_uses_conservative_guard_and_bounded_stream(tmp_path):
    host = {"platform": "macos", "mem_available_kib": 4 * 1024 * 1024}
    bound, basis, notes = b.cache_bound(host)
    assert bound == 64 * 1048576
    assert "64 MiB" in basis and notes
    ctx = FakeCtx(tmp_path, cfg(tests=["mem.stream"]), host)
    array, sizing = b.stream_size(ctx)
    assert array == 256
    assert 3 * array <= 768 and sizing["dram_qualified"]


def test_macos_memlat_uses_actual_pages_without_pin_or_thp(tmp_path):
    p = {"size_kb": 16, "ns": 1.8, "ns_min": 1.7, "ns_max": 1.9, "passes": 3, "page_bytes": 16384}
    ctx = FakeCtx(tmp_path, cfg(), {"platform": "macos", "page_bytes": 16384}, json.dumps(p))
    result = b.t_mem_latency(ctx)
    argv = ctx.argv[0]
    assert "--pages=system" in argv and "--pin" not in argv
    assert all("thp" not in k.lower() for k in result["series"])
    assert result["params"]["page_bytes"] == 16384
    assert result["params"]["placement"] == "scheduler-managed"


def test_macos_membw_is_not_requested_to_pin(tmp_path):
    output = "\n".join(json.dumps({"kernel": name, "mb_s": 1}) for name in
                       ("copy", "scale", "add", "triad"))
    ctx = FakeCtx(tmp_path, cfg(), {"platform": "macos"}, output)
    b._membw(ctx, 256, 2, 5)
    assert ctx.argv == [["membw", "256", "2", "5", "0"]]


def test_macbench_multi_worker_figures_are_aggregates():
    """v1 reported worker 0's rate as the multi-worker figure and overran a stack array (found on an M4 Pro)."""
    src = (Path(__file__).resolve().parent.parent / "benchcore/native/macbench.c").read_text()
    assert "r+n-1" not in src and "*multi+=m[i]" in src
    assert "n>MAXW" in src and "#define MAXW 64" in src and "n>2" not in src   # policy, not the binary, sets the ceiling
    assert b.TESTS["mac.cpu.native"]["v"] == 2 and b.TESTS["mac.compress.native"]["v"] == 2


def test_refusal_messages_name_the_installed_macos_policy_file():
    """Seen on a physical Mac: refusals pointed at a path the installer never writes."""
    from benchlab import scheduler
    inst = (Path(__file__).resolve().parent.parent / "agent/install-macos.sh").read_text()
    assert "ROOT=/Library/RizoBenchLab\nETC=$ROOT/etc" in inst
    assert scheduler.POLICY_FILE["macos"] == "/Library/RizoBenchLab/etc/policy.conf"
