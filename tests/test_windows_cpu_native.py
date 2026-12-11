"""Native CPU kernels (cpubench) for Windows, Linux and macOS agents; capability-based dispatch; explicit per-host
skipping of tests a host cannot run; and regression checks for the macOS/native fixes of 2.5.0-beta."""
import json
import os
import platform
import shutil
import subprocess
from pathlib import Path

import pytest

from benchcore import benchmarks as b
from benchcore.runner import ToolError
from benchlab import agents, analysis, db, scheduler
from tests.conftest import FakeAgent, fake_inventory, issue_token

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "benchcore" / "native" / "cpubench.c"
MINGW = shutil.which("x86_64-w64-mingw32-gcc-posix") or shutil.which("x86_64-w64-mingw32-gcc")
linux = pytest.mark.skipif(platform.system() != "Linux" or not shutil.which("gcc"), reason="needs Linux + gcc")
CFLAGS = ["-O2", "-ffp-contract=off", "-pthread", "-Wall", "-Wextra", "-Werror"]


@pytest.fixture(scope="module")
def cpubench(tmp_path_factory):
    d = tmp_path_factory.mktemp("cpubench")
    subprocess.run(["gcc", *CFLAGS, "-o", str(d / "cpubench"), str(SRC), "-lm"], check=True)
    subprocess.run(["gcc", *CFLAGS, "-DCPUBENCH_TEST_TOPOLOGY", "-o", str(d / "cpubench-topo"), str(SRC), "-lm"], check=True)
    return d


def _run(exe, *args, env=None):
    p = subprocess.run([str(exe), *map(str, args)], capture_output=True, text=True, env=env)
    return p.returncode, p.stdout, p.stderr


# ------------------------------------------------------------------ the helper itself
@linux
def test_cpubench_aggregates_every_worker_and_pins_cores_first(cpubench):
    n = min(2, len(os.sched_getaffinity(0)))
    for kernel, unit in (("int", "ops"), ("fp", "flops")):
        rc, out, err = _run(cpubench / "cpubench", kernel, 1, n, 1)
        assert rc == 0, err
        r = b.parse_cpubench(out)
        assert r["kernel"] == kernel and r["unit"] == unit and r["workers"] == n and r["pinned"] is True
        assert r["placement"] == b.CPUBENCH_PLACEMENT[True] and r["compiler"].startswith("gcc ")
        # aggregation v2: the total is the sum over workers, not one worker's rate (the macbench v1 defect)
        assert r["total"] == pytest.approx(sum(r["rates"]), rel=1e-6) and len(set(r["cpus"])) == n
        assert all(0.99 <= s < 1.5 for s in r["ran_s"])
    rc, out, _ = _run(cpubench / "cpubench", "int", 1, 1, 0)
    r = json.loads(out)
    assert rc == 0 and r["pinned"] is False and r["cpus"] == [-1] and r["placement"] == "scheduler-managed"


@linux
@pytest.mark.parametrize("args", [("sh", 1, 1, 1), ("int", 0, 1, 1), ("int", 61, 1, 1), ("int", 1, 0, 1), ("int", 1, 1025, 1),
                                  ("int", 1, 1, 2), ("int", 1, 1)])
def test_cpubench_is_not_a_command_interpreter(cpubench, args):
    rc, out, _ = _run(cpubench / "cpubench", *args)
    assert rc == 2 and not out


def _topo(tmp_path, rows):
    f = tmp_path / "topo"
    f.write_text("".join(f"{c} {p} {k} {n}\n" for c, p, k, n in rows))
    return dict(os.environ, CPUBENCH_TOPOLOGY=str(f))


# Dell R440, 2 × Xeon Gold 5118 (12 cores / 24 threads each), numbered the way Windows does (siblings adjacent,
# package 0 = CPUs 0-23) and the way Linux does (cores of both packages first, siblings from 24).
R440_WIN = [(c, c // 24, (c % 24) // 2, c // 24) for c in range(48)]
R440_LX = [(c, (c // 12) % 2, c % 12, (c // 12) % 2) for c in range(48)]
NUC_1135G7 = [(c, 0, c // 2, 0) for c in range(8)]       # i5-1135G7: 4 cores / 8 threads, one node (Windows numbering)


@linux
@pytest.mark.parametrize("rows", [R440_WIN, R440_LX], ids=["windows-numbering", "linux-numbering"])
def test_dual_socket_placement_alternates_packages_and_fills_cores_before_smt(cpubench, tmp_path, rows):
    env = _topo(tmp_path, rows)
    node = {c: n for c, _, _, n in rows}
    core = {c: (p, k) for c, p, k, _ in rows}
    for n, smt in ((2, 0), (4, 0), (24, 0), (26, 2), (48, 24)):
        rc, out, err = _run(cpubench / "cpubench-topo", "int", 1, n, 1, env=env)
        assert rc == 0, err
        r = json.loads(out)
        assert r["permitted_cpus"] == 48 and not r["oversubscribed"] and r["smt_shared_cores"] == smt
        assert [node[c] for c in r["cpus"]] == [i % 2 for i in range(n)] == r["nodes"]   # 0,1,0,1…: even split
        assert len({core[c] for c in r["cpus"]}) == min(n, 24)                            # SMT siblings only after 24
        assert len(set(r["cpus"])) == n
    # first 24 workers are exactly one CPU of every physical core
    r = json.loads(_run(cpubench / "cpubench-topo", "int", 1, 24, 1, env=env)[1])
    assert {core[c] for c in r["cpus"]} == set(core.values())


@linux
def test_single_socket_smt_placement_and_oversubscription(cpubench, tmp_path):
    env = _topo(tmp_path, NUC_1135G7)
    r = json.loads(_run(cpubench / "cpubench-topo", "int", 1, 8, 1, env=env)[1])
    assert r["cpus"] == [0, 2, 4, 6, 1, 3, 5, 7] and r["smt_shared_cores"] == 4 and r["nodes_used"] == 1
    r = json.loads(_run(cpubench / "cpubench-topo", "int", 1, 10, 1, env=env)[1])
    assert r["oversubscribed"] is True and r["cpus"][8:] == [0, 2]


@pytest.mark.skipif(not MINGW, reason="MinGW-w64 cross-compiler not installed")
def test_cpubench_cross_compiles_for_windows_cleanly(tmp_path):
    exe = tmp_path / "cpubench.exe"
    subprocess.run([MINGW, "-O2", "-march=x86-64-v2", "-ffp-contract=off", "-Wall", "-Wextra", "-Werror", "-static",
                    "-o", str(exe), str(SRC), "-lm"], check=True)
    assert exe.read_bytes()[:2] == b"MZ"
    objdump = shutil.which("x86_64-w64-mingw32-objdump")
    if objdump:
        dlls = {l.split(":")[1].strip().upper() for l in subprocess.run([objdump, "-p", str(exe)], capture_output=True,
                                                                        text=True, check=True).stdout.splitlines() if "DLL Name" in l}
        assert dlls <= {"KERNEL32.DLL", "MSVCRT.DLL"}, dlls


def test_bundles_build_and_ship_cpubench():
    lx = (ROOT / "scripts" / "build-agent-bundle.sh").read_text()
    assert '-ffp-contract=off -o "$S/bin/cpubench"' in lx and '-ffp-contract=off -o "$WS/bin/cpubench.exe"' in lx
    assert '-ffp-contract=off -o "$W/stage/bin/cpubench"' in (ROOT / "scripts" / "build-agent-macos-bundle.sh").read_text()
    assert '"$REL.tmp/bin/cpubench"' in (ROOT / "agent" / "install.sh").read_text()   # x86-64 build removed elsewhere


def test_cpubench_reuses_the_macbench_integer_kernel():
    squash = lambda t: "".join(t.split())
    mac, cpu = squash((ROOT / "benchcore" / "native" / "macbench.c").read_text()), squash(SRC.read_text())
    kernel = squash("x=0x123456789abcdefULL; do { for(int i=0;i<2048;i++){x ^= x<<13; x ^= x>>7; x ^= x<<17; n++;} }")
    assert kernel in mac and kernel in cpu


# ------------------------------------------------------------------ the 2.5.0-beta native fixes stay fixed
def test_macbench_aggregation_and_memlat_initialisation_fixes_are_present():
    mac = (ROOT / "benchcore" / "native" / "macbench.c").read_text()
    assert "#define MAXW 64" in mac and "for(int i=0;i<n;i++)*multi+=m[i]" in mac and "r+n-1" not in mac
    assert "void *raw = NULL; size_t maplen = 0;" in (ROOT / "benchcore" / "native" / "memlat.c").read_text()
    assert b.TESTS["mac.cpu.native"]["v"] == 2 and b.TESTS["mac.compress.native"]["v"] == 2
    assert b.TESTS["mac.crypto.native"]["v"] == 1           # single worker: unaffected, so not bumped


# ------------------------------------------------------------------ Python wrappers
class _Ctx:
    def __init__(self, bin_dir, host, cfg):
        self.bin_dir, self.host, self.cfg, self.notes, self.calls = bin_dir, host, cfg, [], []

    def exec(self, argv, timeout, merge_stderr=False, prefix=None):
        self.calls.append(argv)
        p = subprocess.run([str(Path(self.bin_dir) / argv[0]), *argv[1:]], capture_output=True, text=True, timeout=timeout)
        if p.returncode:
            raise ToolError(p.stderr)
        return p.stdout, p.stderr

    def status(self, msg):
        pass

    def note(self, msg):
        self.notes.append(msg)


@linux
def test_cpu_native_and_scaling_tests_on_the_real_helper(cpubench):
    n = min(2, len(os.sched_getaffinity(0)))
    ctx = _Ctx(cpubench, {"platform": "linux", "physical_cores": 1, "numa": []}, {"duration": 1, "max_threads": n})
    r = b.t_cpu_native(ctx)
    m = {x["key"]: x["value"] for x in r["metrics"]}
    assert set(m) == {"int_single", "int_multi", "fp_single", "fp_multi", "int_speedup", "int_imbalance"}
    assert m["int_multi"] >= m["int_single"] * 0.9 and r["params"]["placement"] == b.CPUBENCH_PLACEMENT[True]
    assert [c[1] for c in ctx.calls] == ["int", "int", "fp", "fp"] and all(c[4] == "1" for c in ctx.calls)
    w = r["series"]["workers"]["points"]                 # per-worker record (2.6.1): CPU, node and both kernels' rates
    assert [p["x"] for p in w] == list(range(n)) and [p["cpu"] for p in w] == r["params"]["cpus"]
    assert sum(p["int_ops"] for p in w) == pytest.approx(m["int_multi"], rel=1e-3) and all(p["fp_flops"] > 0 for p in w)
    s = b.t_cpu_native_scaling(ctx)
    pts = s["series"]["scaling"]["points"]
    assert all(len(p["rates"]) == len(p["cpus"]) == p["x"] for p in pts)
    assert [p["x"] for p in pts] == b.thread_ladder(n, [1]) and pts[0]["speedup"] == 1
    keys = {x["key"] for x in s["metrics"]}
    assert {"peak_ops", "scale_eff", "speedup_max"} <= keys and ("smt_gain" in keys) == (n > 1)


def test_macos_runs_the_native_kernels_scheduler_managed():
    calls = []

    class C(_Ctx):
        def exec(self, argv, timeout, merge_stderr=False, prefix=None):
            calls.append(argv)
            w = int(argv[3])
            return json.dumps({"cpubench": 1, "platform": "macos", "kernel": argv[1], "unit": "ops", "workers": w, "seconds": 1,
                               "compiler": "clang 17", "pinned": False, "placement": "scheduler-managed", "permitted_cpus": 0,
                               "oversubscribed": False, "smt_shared_cores": 0, "nodes_used": 0, "total": 10.0 * w, "min": 10,
                               "max": 10, "imbalance": 1, "cpus": [-1] * w, "nodes": [-1] * w, "rates": [10.0] * w,
                               "ran_s": [1.0] * w}), ""
    r = b.t_cpu_native(C(None, {"platform": "macos"}, {"duration": 1, "max_threads": 2}))
    assert all(c[4] == "0" for c in calls) and r["params"]["placement"] == "scheduler-managed"


def _fake(w, rates, cpus=None, nodes=None):
    return {"cpubench": 1, "platform": "win32", "kernel": "int", "unit": "ops", "workers": w, "seconds": 1, "compiler": "gcc",
            "pinned": True, "placement": b.CPUBENCH_PLACEMENT[True], "permitted_cpus": 48, "oversubscribed": False,
            "smt_shared_cores": 0, "nodes_used": 2, "total": sum(rates), "min": min(rates), "max": max(rates),
            "imbalance": max(rates) / min(rates), "cpus": cpus or list(range(w)), "nodes": nodes or [i % 2 for i in range(w)],
            "rates": rates, "ran_s": [1.0] * w}


def test_slow_workers_are_named_with_cpu_and_node():
    """A dual-socket Xeon showed 1.2-1.4x imbalance without SMT sharing: the note must say which CPUs were slow."""
    ctx = _Ctx(None, {}, {})
    cpus = [0, 24, 2, 26, 4, 28, 6, 30]
    b._slow_workers_note(ctx, _fake(8, [70.0, 100, 100, 100, 100, 85, 100, 100], cpus), "Integer")
    assert ctx.notes == ["Integer, 8 workers: 2 below 90 % of the median worker: CPU 0 (node 0) 70 %, CPU 28 (node 1) 85 %"]
    ctx.notes.clear()
    b._slow_workers_note(ctx, _fake(4, [100.0, 95, 92, 100]), "Integer")      # within 10 %: no note
    b._slow_workers_note(ctx, _fake(1, [1.0]), "Integer")
    assert ctx.notes == []
    b._slow_workers_note(ctx, _fake(2, [10.0, 100], [-1, -1], [-1, -1]), "FP64")   # macOS: no CPU to name
    assert ctx.notes == ["FP64, 2 workers: 1 below 90 % of the median worker: worker 0 10 %"]


@pytest.mark.parametrize("out", ["", "not json", '{"cpubench": 2, "rates": [], "workers": 0, "total": 1}',
                                 '{"cpubench": 1, "rates": [1], "workers": 2, "total": 1}',
                                 '{"cpubench": 1, "rates": [0], "workers": 1, "total": 0}'])
def test_parse_cpubench_refuses_anything_else(out):
    with pytest.raises(ToolError):
        b.parse_cpubench(out)


# ------------------------------------------------------------------ catalogue and capability
def test_windows_catalogue_has_native_cpu_and_never_the_linux_tool_ids():
    win = set(b.platform_test_ids("windows"))
    assert win == {"cpu.native", "cpu.native_scaling", "mem.stream", "mem.stream_scaling", "mem.latency",
                   "gpu.compute", "gpu.memory", "gpu.sustained"}
    assert not win & {"cpu.int_single", "cpu.int_multi", "cpu.scaling", "cpu.float", "cpu.compress", "cpu.crypto"}
    for t in ("cpu.native", "cpu.native_scaling"):
        assert b.TESTS[t]["tool"] == "cpubench" and b.TESTS[t]["advertised"] and b.supported(t, "linux") and b.supported(t, "macos")
    cat = {c["id"]: c for c in b.catalogue()}
    assert cat["cpu.native"]["platforms"] == ["linux", "windows", "macos"] and cat["cpu.native"]["advertised"]
    assert "cpu.native" in b.BUILTIN_PROFILES["cpu-only"][0]["tests"] and "cpu.native" in b.BUILTIN_PROFILES["quick"][0]["tests"]
    assert b.is_saturating(b.validate_config({"tests": ["cpu.native"], "max_threads": 48}, 48), 48)


def test_host_tests_dispatch_by_what_the_agent_reports_not_by_version():
    ok, why = b.host_tests("windows", None)                                   # 2.4.0 agent: reports nothing
    assert ok == ["mem.stream", "mem.stream_scaling", "mem.latency"]
    assert why["cpu.native"] == "needs agent 2.6.0 or later" and why["cpu.int_single"] == "not available on windows"
    ok, why = b.host_tests("windows", b.platform_test_ids("windows"))
    assert ok[:2] == ["cpu.native", "cpu.native_scaling"]
    ok, why = b.host_tests("linux", ["cpu.int_single"])                       # an agent may report less (missing helper)
    assert ok == ["cpu.int_single"] and why["cpu.native"] == "not offered by this host's agent version"


def test_agent_advertises_only_tests_whose_native_helper_is_installed(tmp_path, monkeypatch):
    monkeypatch.setattr(b, "PLATFORM", "linux")
    (tmp_path / "membw").write_text("")
    os.chmod(tmp_path / "membw", 0o755)
    adv = b.advertised_tests(tmp_path)
    assert "mem.stream" in adv and "cpu.native" not in adv and "mem.latency" not in adv and "cpu.int_single" in adv


def test_server_keeps_only_known_advertised_test_ids():
    p = agents.clean_policy({"max_workers": 4, "tests": ["cpu.native", "rm -rf", 3, "mem.stream"]})
    assert p["tests"] == ["cpu.native", "mem.stream"]


# ------------------------------------------------------------------ scheduling: explicit skips, recorded on the run
def _enroll_windows(c, version="2.6.0", tests=None):
    tok, _ = issue_token(c, name="win-2socket", classification="standalone")
    pol = {"classification": "standalone", "production": True, "max_workers": 48, "allow_saturation": True,
           "allowed_categories": ["cpu", "memory", "storage"], "max_storage_mb": 2048, "max_mem_mb": 4096,
           "max_job_seconds": 7200, "scratch": {"default": r"C:\ProgramData\RizoBench\scratch"}}
    if tests is not None:
        pol["tests"] = tests
    inv = fake_inventory(48, "win2s", platform="windows", virt="bare metal")
    e = c.post("/api/agent/v1/enroll", json={"token": tok, "agent_version": version, "protocol": 1, "hostname": "win2s",
                                             "platform": "windows", "inventory": inv, "policy": pol, "machine_hash": f"win2s-{version}"})
    assert e.status_code == 200, e.text
    j = e.json()
    return FakeAgent(c, j["agent_id"], j["secret"], j["host_id"]), pol


def test_old_windows_agent_is_never_sent_native_cpu(authed, bundle):
    a, _ = _enroll_windows(authed, "2.4.0")
    h = authed.get(f"/api/hosts/{a.host_id}").json()
    assert h["limits"]["unavailable"]["cpu.native"] == "needs agent 2.6.0 or later"
    r = authed.post("/api/runs", json={"profile": "cpu-only", "host_ids": [a.host_id], "skip_unavailable": True})
    assert r.status_code == 422 and "none of the selected tests can run" in r.text
    r = authed.post("/api/runs", json={"profile": "cpu-only", "host_ids": [a.host_id], "overrides": {"tests": ["cpu.native"]}})
    assert r.status_code == 422 and "needs agent 2.6.0" in r.text and "upgrade the agent" in r.text


def test_profile_on_windows_runs_native_cpu_and_records_every_skipped_test(authed, bundle):
    a, pol = _enroll_windows(authed, "2.6.0", b.platform_test_ids("windows"))
    assert a.poll(cpu_busy_pct=2.0, loadavg=None, agent_version="2.6.0", policy=pol).status_code == 200
    # strict (explicit tests / API default): refused, as before
    r = authed.post("/api/runs", json={"profile": "standard", "host_ids": [a.host_id]})
    assert r.status_code == 422 and "tests unavailable on windows" in r.text
    est = authed.post("/api/estimate", json={"config": {**b.BUILTIN_PROFILES["standard"][0], "max_threads": 24},
                                             "host_ids": [a.host_id], "skip_unavailable": True}).json()
    hc = est["hosts"][0]["config"]
    assert est["valid"] and hc["tests"] == ["cpu.native", "mem.latency", "mem.stream"]
    assert hc["skipped"]["cpu.int_single"] == "not available on windows"
    r = authed.post("/api/runs", json={"profile": "standard", "host_ids": [a.host_id], "overrides": {"max_threads": 24},
                                       "skip_unavailable": True})
    assert r.status_code == 200, r.text
    rid = r.json()["id"]
    rows = {t["test_id"]: t for t in db.query("SELECT test_id, status, error FROM run_tests WHERE run_id=?", (rid,))}
    assert rows["cpu.native"]["status"] == "queued" and rows["sto.rand"]["status"] == "skipped"
    assert rows["cpu.int_single"]["error"] == "skipped for this host: not available on windows"
    job = a.poll(agent_version="2.6.0", policy=pol).json()["job"]
    assert job["config"]["tests"] == ["cpu.native", "mem.latency", "mem.stream"] and "skipped" not in job["config"]
    # "Run again" re-submits the recorded config, which carries the skipped map
    run = authed.get(f"/api/runs/{rid}").json()
    assert "skipped" in run["config"]
    r2 = authed.post("/api/runs", json={"profile": "standard", "host_ids": [a.host_id], "overrides": run["config"]})
    assert r2.status_code == 200, r2.text


# ------------------------------------------------------------------ comparison eligibility
def _crun(rid, host_id, platform_, placement, compiler="gcc 14", virt="bare metal", value=100.0, smt=0):
    return {"id": rid, "host_id": host_id, "host": f"h{host_id}", "host_display": f"h{host_id}", "host_class": "physical",
            "config": {"duration": 5, "max_threads": 8}, "env": {"tool_versions": {"cpubench": b.CPUBENCH_VERSION}, "facts": {"platform": platform_}},
            "host_summary": {"threads": 8, "virt": virt, "platform": platform_}, "snapshot": None, "hw_annotation": {},
            "tests_by_id": {"cpu.native": {"test_id": "cpu.native", "workload_v": 1, "tool_version": None, "metrics": [],
                                           "params": {"threads": 8, "placement": placement, "compiler": compiler,
                                                      "cpubench_platform": platform_, "smt_shared_cores": smt,
                                                      "method": "xorshift64 integer loop; 8 dependent FP64 multiply-add chains"}}}}


def test_native_cpu_compares_across_platforms_only_with_matching_placement():
    pinned, free = b.CPUBENCH_PLACEMENT[True], b.CPUBENCH_PLACEMENT[False]
    ok, reasons, ctx = analysis.comparability(_crun(1, 1, "win32", pinned, "gcc 14.2-win32", "root partition"),
                                              _crun(2, 2, "linux", pinned, "gcc 14.2", "wsl"), "cpu.native")
    assert ok, reasons
    assert any("platform differs" in c for c in ctx) and any("different compilers" in c for c in ctx)
    assert any("execution environment differs" in c for c in ctx)
    ok, reasons, _ = analysis.comparability(_crun(1, 1, "win32", pinned), _crun(3, 3, "macos", free, "clang 17"), "cpu.native")
    assert not ok and any("placement differs" in r for r in reasons)
    a, c = _crun(1, 1, "linux", pinned), _crun(4, 1, "linux", pinned, smt=4)
    assert any("SMT siblings" in x for x in analysis.comparability(a, c, "cpu.native")[2])
    c["tests_by_id"]["cpu.native"]["workload_v"] = 2
    assert "workload definition changed (v1 vs v2)" in analysis.comparability(a, c, "cpu.native")[1]


def test_server_core_and_agent_share_one_version():
    from benchcore import __version__ as core
    from benchlab import __version__ as server
    from rizobench_agent import AGENT_VERSION
    assert AGENT_VERSION == server == core == "2.7.0" and scheduler._ver(AGENT_VERSION) > (2, 5, 0)


def test_ui_fingerprint_changes_with_the_ui_files(tmp_path, monkeypatch):
    """The browser reloads after a deploy only if this value changes when any UI file does (version alone is not enough)."""
    from benchlab import app as appmod
    from benchlab import config
    (tmp_path / "js").mkdir()
    f = tmp_path / "js" / "runner.js"
    f.write_text("old")
    monkeypatch.setattr(config, "STATIC_DIR", tmp_path)
    a = appmod.ui_build()
    assert a == appmod.ui_build() and a.startswith(appmod.__version__ + "+")
    f.write_text("new runner")
    assert appmod.ui_build() != a
