"""Process control for benchmark tools (timeouts, cancellation, orphan reaping) and local job execution (Linux)."""
import shutil
import subprocess
import sys
import time

import pytest

from benchcore import benchmarks
from benchcore.runner import Cancelled, Ctx, StepTimeout, kill_group, reap_orphans
from rizobench_agent.executor import JobRunner
from rizobench_agent.policy import Policy, render_default
from tests.conftest import procs_with_cwd_under

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux") or not shutil.which("sysbench"), reason="Linux tools")
CFG = {"duration": 1, "storage_mb": 64, "mem_mb": 16, "stream_mb": 0, "max_threads": 1, "scratch": "default", "tests": ["cpu.int_single"]}


def test_step_timeout_kills_process_group(tmp_path):
    ctx = Ctx(tmp_path / "t", CFG, bin_dir=tmp_path, scratch_root=tmp_path, abort=lambda: None)
    with pytest.raises(StepTimeout):
        ctx.exec(["sysbench", "cpu", "--threads=2", "--time=30", "run"], timeout=1)
    time.sleep(0.3)
    assert procs_with_cwd_under(tmp_path / "t") == []


def test_abort_kills_running_tool(tmp_path):
    t0 = time.time()
    ctx = Ctx(tmp_path / "a", CFG, bin_dir=tmp_path, scratch_root=tmp_path, abort=lambda: "stop" if time.time() - t0 > 1 else None)
    with pytest.raises(Cancelled):
        ctx.exec(["sysbench", "cpu", "--threads=2", "--time=30", "run"], timeout=60)
    assert time.time() - t0 < 10 and procs_with_cwd_under(tmp_path / "a") == []


def test_reap_kills_orphaned_tool_but_never_a_recycled_pid(tmp_path):
    bench = subprocess.Popen(["sysbench", "cpu", "--time=120", "run"], cwd=tmp_path, start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    other = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        time.sleep(0.3)
        assert reap_orphans([bench.pid, other.pid]) == [bench.pid]
        bench.wait(5)
        assert other.poll() is None
    finally:
        kill_group(other.pid)
        other.wait()


def _runner(tmp_path, cfg, monkeypatch=None):
    (tmp_path / "policy.conf").write_text(render_default("vm", str(tmp_path / "scratch")))
    pol = Policy.load(tmp_path / "policy.conf", logical=4, mem_total_kib=8 * 1048576)
    (tmp_path / "scratch").mkdir(exist_ok=True)
    P = {"state_dir": tmp_path, "state": tmp_path / "state.json", "spool": tmp_path / "spool", "bin": tmp_path,
         "power": tmp_path / "power.json", "priv_inventory": tmp_path / "priv.json", "credential": tmp_path / "c.json"}
    (tmp_path / "spool").mkdir(exist_ok=True)
    return JobRunner({"run_id": 7, "lease": "x", "timeout_s": 120}, dict(CFG, **cfg), pol, P, {"logical_cpus": 4})


def test_failed_tool_recorded_and_other_tests_continue(tmp_path, monkeypatch):
    def boom(ctx):
        raise benchmarks.ToolError("simulated tool failure")
    monkeypatch.setitem(benchmarks.TESTS["cpu.int_multi"], "fn", boom)
    r = _runner(tmp_path, {"tests": ["cpu.int_multi", "cpu.int_single"]})
    r.run()
    st = {t["test_id"]: t["status"] for t in r.result["tests"]}
    assert st == {"cpu.int_multi": "failed", "cpu.int_single": "done"} and r.result["status"] == "partial"
    assert not (tmp_path / "scratch" / "rizobench-job-7").exists()


def test_missing_native_helper_is_a_clear_failure_not_a_crash(tmp_path):
    r = _runner(tmp_path, {"tests": ["mem.latency"]})
    r.run()
    t = r.result["tests"][0]
    assert t["status"] == "failed" and "native helper" in t["error"]


def test_job_deadline_times_out(tmp_path):
    r = _runner(tmp_path, {"duration": 30, "tests": ["cpu.int_single"]})
    r.deadline = time.time() + 2
    r.timeout_s = 2
    r.run()
    assert r.result["status"] == "timeout"
    assert procs_with_cwd_under(tmp_path / "scratch") == []
