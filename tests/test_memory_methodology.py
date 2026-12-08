"""Regression tests for memory methodology 2 (EPYC 7F52 / WSL2 investigation, 24 Nov 2026).

Defects covered:
* STREAM arrays were sized from the guest-reported LLC (16 MiB under WSL2 on a 256 MB-L3 EPYC 7F52), so the 192 MiB
  working set fitted in cache and run #26's 16-thread "DRAM" triad read 281 GB/s against a 153.6 GB/s physical peak.
* The scaling peak was a bare max() over the ladder, so a single cache-resident spike became the headline.
* Old and new methodology results must never compare as equivalent; historical results are qualified, not rewritten.
* Agents older than 2.1.0 must never be sent configuration keys they refuse.
"""
import json
import math
import os
import platform
import shutil
import subprocess
from pathlib import Path

import pytest

from benchcore import benchmarks as b
from benchcore.runner import Ctx
from benchlab import memassess

FX = Path(__file__).parent / "fixtures"
RUNS = {int(k): v for k, v in json.loads((FX / "memory_runs_20261124.json").read_text()).items()}
ROOT = Path(__file__).resolve().parent.parent
MiB = 1048576

EPYC_WSL = {"caches": {"L1d": 524288, "L1i": 524288, "L2": 8 * MiB, "L3": 16 * MiB}, "llc_bytes_total": 16 * MiB,
            "virt": "wsl", "container": "wsl", "cpu_model": "AMD EPYC 7F52 16-Core Processor", "physical_cores": 16,
            "logical_cpus": 32, "cache_detail": {"L3": {"size_bytes": 16 * MiB, "instances": 1, "total_bytes": 16 * MiB}}}
XEON_BARE = {"caches": {"L2": 10 * MiB, "L3": 14417920}, "llc_bytes_total": 14417920, "virt": None,
             "cpu_model": "Intel(R) Xeon(R) Silver 4114 CPU @ 2.20GHz", "physical_cores": 10}
EPYC_ANN = {19: dict(dimms="4 x 16 GB Micron DDR4-2666 RDIMM", channels=4, mt_s=3200),
            25: dict(dimms="8 x 8 GB Samsung M393A1G43DB0-CPB 2Rx8 DDR4-2133 RDIMM", channels=8, mt_s=2133),
            26: dict(dimms="8 x 8 GB Samsung M393A1G43DB0-CPB 2Rx8 DDR4-2133 RDIMM", channels=8, mt_s=2400)}


# ------------------------------------------------------------------ sizing
def test_wsl_epyc_cache_bound_is_the_physical_worst_case_not_the_reported_l3():
    bound, basis, notes = b.cache_bound(EPYC_WSL)
    assert bound == 16 * 16 * MiB + 8 * MiB              # 16 L3 instances x 16 MiB + L2 = 264 MiB
    assert "virtualised" in basis and notes


def test_bare_metal_topology_is_trusted_and_includes_l2():
    bound, basis, _ = b.cache_bound(XEON_BARE)
    assert bound == 10 * MiB + 14417920 and basis.startswith("reported")


def test_virtual_intel_bound_allows_for_a_second_socket():
    bound, _, _ = b.cache_bound(dict(XEON_BARE, virt="kvm"))
    assert bound == 2 * (10 * MiB + 14417920)


def test_v1_sizing_would_have_been_refused_for_run_26_facts():
    """The exact methodology-1 working set of run #26 (3 x 64 MiB) is below the new rule by a factor of ~16."""
    bound, _, _ = b.cache_bound(RUNS[26]["env"]["facts"] | {"virt": "wsl", "cpu": "AMD EPYC 7F52 16-Core Processor",
                                                         "physical_cores": 16})
    assert RUNS[26]["tests_by_id"]["mem.stream"]["params"]["array_mib"] * MiB < 4 * bound / 10


class FakeCtx(Ctx):
    """Ctx whose exec() returns canned tool output instead of running anything."""

    def __init__(self, tmp_path, cfg, host, policy, outputs=None):
        super().__init__(tmp_path, cfg, bin_dir=tmp_path, scratch_root=tmp_path, host=host, policy=policy)
        self.outputs = outputs or (lambda argv: "")
        self.argv = []

    def exec(self, argv, timeout, merge_stderr=False, prefix=None):
        self.argv.append(list(argv))
        self.commands.append(" ".join(map(str, argv)))
        return self.outputs(argv), ""


def _cfg(**kw):
    c = {"duration": 8, "storage_mb": 256, "mem_mb": 512, "stream_mb": 0, "repeats": 1, "max_threads": 31,
         "tests": ["mem.stream"], "scratch": "default"}
    c.update(kw)
    return c


def test_stream_size_for_wsl_epyc_is_cache_proof(tmp_path, monkeypatch):
    monkeypatch.setattr(b, "_mem_available_mb", lambda: 28000)
    ctx = FakeCtx(tmp_path, _cfg(), EPYC_WSL, {"max_mem_mb": 4096, "min_free_mem_mb": 4802})
    array, sizing = b.stream_size(ctx)
    assert array * MiB >= 4 * (264 * MiB) and array % 16 == 0
    assert sizing["dram_qualified"] and sizing["cache_bound_bytes"] == 264 * MiB


def test_budget_limited_working_set_is_labelled_not_dram(tmp_path, monkeypatch):
    monkeypatch.setattr(b, "_mem_available_mb", lambda: 28000)
    ctx = FakeCtx(tmp_path, _cfg(), EPYC_WSL, {"max_mem_mb": 1024, "min_free_mem_mb": 4802})
    array, sizing = b.stream_size(ctx)
    assert array == 341 and not sizing["dram_qualified"]
    assert any("not a sustained DRAM bandwidth measurement" in n for n in ctx.notes)


def test_floor_applies_when_caches_are_small_or_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr(b, "_mem_available_mb", lambda: 28000)
    ctx = FakeCtx(tmp_path, _cfg(), {"virt": None}, {"max_mem_mb": 4096, "min_free_mem_mb": 1024})
    array, sizing = b.stream_size(ctx)
    assert array == b.STREAM_FLOOR_MIB and sizing["cache_bound_bytes"] == 0


# ------------------------------------------------------------------ scaling peak
def _pts(run):
    return RUNS[run]["tests_by_id"]["mem.stream_scaling"]["series"]["scaling"]["points"]


def test_run_26_spike_is_detected():
    a = b.scaling_anomalies(_pts(26))
    assert [x["threads"] for x in a] == [16] and a[0]["value"] == pytest.approx(281096.8)


def test_plateau_and_web01_curve_have_no_anomaly():
    assert b.scaling_anomalies(_pts(22)) == []
    flat = [{"x": t, "triad_mbs": v} for t, v in ((1, 13000), (2, 24000), (4, 42000), (8, 56000), (16, 56500), (32, 55800))]
    assert b.scaling_anomalies(flat) == []


def _membw_out(triad, threads, array):
    """Synthetic v2 membw output whose kernels are consistent with STREAM byte counting."""
    n = array * MiB // 8
    lines = [json.dumps({"meta": {"membw": 2, "elements": n, "threads": threads, "pinned": True, "cpus": list(range(threads))}})]
    for k, bpe, scale in (("copy", 16, 1.1), ("scale", 16, 1.0), ("add", 24, 1.05), ("triad", 24, 1.0), ("read", 8, 1.2), ("write", 8, 0.6)):
        mbs = triad * scale
        lines.append(json.dumps({"kernel": k, "mb_s": mbs, "mb_s_median": mbs * 0.98, "best_s": bpe * n / mbs / 1e6, "cv": 0.01,
                                 "imbalance": 1.05, "array_mib": array, "threads": threads}))
    return "\n".join(lines)


def test_scaling_peak_excludes_a_cache_resident_spike(tmp_path, monkeypatch):
    monkeypatch.setattr(b, "_mem_available_mb", lambda: 28000)
    replay = {p["x"]: p["triad_mbs"] for p in _pts(26)}
    ctx = FakeCtx(tmp_path, _cfg(tests=["mem.stream_scaling"]), EPYC_WSL, {"max_mem_mb": 4096, "min_free_mem_mb": 4802},
                  lambda argv: _membw_out(replay[int(argv[2])], int(argv[2]), int(argv[1])))
    r = b.t_mem_stream_scaling(ctx)
    m = {x["key"]: x["value"] for x in r["metrics"]}
    assert m["peak_triad"] == pytest.approx(80490.5) and m["peak_threads"] == 8
    assert r["series"]["scaling"]["anomalies"][0]["threads"] == 16
    assert all(a[4] == "1" for a in ctx.argv), "membw must be asked to pin threads"
    assert all(int(a[1]) * MiB >= 4 * 264 * MiB for a in ctx.argv), "every ladder point uses the cache-proof working set"
    assert len({a[1] for a in ctx.argv}) == 1, "the working set must not change with the thread count"


def test_repeats_run_independent_trials_and_report_spread(tmp_path, monkeypatch):
    monkeypatch.setattr(b, "_mem_available_mb", lambda: 28000)
    vals = iter([60000, 62000, 59000, 61000, 70000])
    ctx = FakeCtx(tmp_path, _cfg(repeats=5), EPYC_WSL, {"max_mem_mb": 4096, "min_free_mem_mb": 4802},
                  lambda argv: _membw_out(next(vals), int(argv[2]), int(argv[1])))
    r = b.t_mem_stream(ctx)
    m = {x["key"]: x["value"] for x in r["metrics"]}
    assert len(ctx.argv) == 5
    assert m["triad_mbs"] == 61000                      # median of trials, not the best trial (70000)
    assert m["triad_min_mbs"] == 59000 and m["triad_max_mbs"] == 70000 and m["triad_trial_cv"] > 5
    assert r["params"]["dram_qualified"] and r["params"]["repeats"] == 5


# ------------------------------------------------------------------ parsing / byte accounting
def test_parse_membw_v2_keeps_meta_and_does_not_scale_values():
    out = _membw_out(50000.0, 4, 256)
    r = b.parse_membw(out)
    assert r["_meta"]["membw"] == 2 and r["triad"]["mb_s"] == 50000.0
    n = 256 * MiB // 8
    for k, bpe in (("copy", 16), ("scale", 16), ("add", 24), ("triad", 24)):
        assert r[k]["mb_s"] == pytest.approx(bpe * n / r[k]["best_s"] / 1e6)


def test_parse_memlat_v2_fields():
    out = '{"size_kb": 1048576, "ns": 120.5, "ns_min": 119.0, "ns_max": 124.0, "passes": 3, "steps": 1, "pages": "4k", "thp_pct": 0.0, "cpu": 3}'
    p = b.parse_memlat(out)[0]
    assert p["ns"] == 120.5 and p["pages"] == "4k" and p["thp_pct"] == 0.0


def test_memory_tests_are_versioned_2():
    for t in ("mem.stream", "mem.stream_scaling", "mem.numa", "mem.latency"):
        assert b.TESTS[t]["v"] == 2
    assert "repeats" in b.TESTS["mem.stream"]["compare"]
    cfg = b.validate_config(dict(b.BUILTIN_PROFILES["dram-qualification"][0], max_threads=4), ncpu_limit=8)
    assert cfg["repeats"] == 5 and cfg["mem_mb"] == 1024


# ------------------------------------------------------------------ qualification of stored results
def _assess(rid, ann=True):
    return memassess.assess(RUNS[rid], annotation=memassess.validate_annotation(dict(EPYC_ANN[rid], source="owner")) if ann and rid in EPYC_ANN else {})


def test_run_26_is_flagged_physically_implausible():
    a = _assess(26)
    assert a["theoretical_mbs"] == 153600
    assert a["classification"]["mem.stream_scaling"] == "implausible"
    crit = [f for f in a["flags"] if f["level"] == "crit"]
    assert crit and "281,097" in crit[0]["text"] and "83%" in crit[0]["text"]
    codes = {f["code"] for f in a["flags"]}
    assert {"scaling-spike", "slice-fits-l3", "working-set", "wsl"} <= codes


def test_run_19_scaling_exceeds_four_channel_peak():
    a = _assess(19)
    assert a["theoretical_mbs"] == 102400 and a["classification"]["mem.stream_scaling"] == "implausible"


def test_epyc_runs_are_cache_assisted_even_without_annotation():
    for rid in (19, 25, 26):
        a = _assess(rid, ann=False)
        assert a["theoretical_mbs"] is None
        assert a["classification"]["mem.stream"] == "cache-assisted"


def test_web01_result_remains_dram_dominated():
    a = _assess(22)
    assert a["classification"]["mem.stream"] == "dram (methodology 1)"
    assert not [f for f in a["flags"] if f["level"] in ("warn", "crit")]
    assert any(f["code"] == "working-set-minor" and "12%" in f["text"] for f in a["flags"])


def _v2_epyc_run(trials, timing=None):
    """A methodology-2 EPYC run shaped like production runs #31/#32 (24 Nov 2026), trial values copied from them."""
    def tr(triad, med, read, read_med):
        return {"triad": {"mb_s": triad, "mb_s_median": med, "cv": 0.03, "imbalance": 1.5},
                "read": {"mb_s": read, "mb_s_median": read_med, "cv": 0.04, "imbalance": 1.4}}
    params = {"threads": 31, "array_mib": 1056, "dram_qualified": True, "repeats": len(trials), "methodology": 2}
    if timing:
        params["timing"] = timing
    best = sorted(t[0] for t in trials)[len(trials) // 2]
    return {"env": {"facts": {"caches": {"L2": 8 * MiB, "L3": 16 * MiB}, "virt": "wsl",
                              "cache_detail": {"L3": {"size_bytes": 16 * MiB, "instances": 1}}}},
            "snapshot": {"summary": {"cpu": "AMD EPYC 7F52 16-Core Processor", "virt": "wsl", "physical_cores": 16,
                                     "llc_bytes_total": 16 * MiB}},
            "tests_by_id": {"mem.stream": {"status": "done", "workload_v": 2, "params": params,
                                           "series": {"trials": [tr(*t) for t in trials]},
                                           "metrics": [{"key": "triad_mbs", "value": best}]}}}


ANN_2666 = {"dimms": "8 x 8 GB", "channels": 8, "mt_s": 2666, "source": "owner"}


def test_single_trial_above_the_physical_peak_is_flagged_even_when_the_median_is_not():
    # run #32 trial 5: read 218,525 MB/s against a 170,624 MB/s peak; the headline (median of trials) was 126,203
    run = _v2_epyc_run([(97058, 95086, 118292, 114179), (96795, 94914, 126574, 113675), (96642, 94991, 120288, 113795),
                        (97902, 95470, 126203, 114341), (97186, 95348, 218525, 114449)])
    a = memassess.assess(run, annotation=ANN_2666)
    crit = [f for f in a["flags"] if f["code"] == "exceeds-theoretical"]
    assert crit and "trial 5 read" in crit[0]["text"] and "218,525" in crit[0]["text"]
    assert a["classification"]["mem.stream"] == "implausible"


def test_best_repetition_far_above_median_is_flagged_as_timing_bias_for_native_2_0():
    # run #31 (16 threads): best triad repetition 7-9% above the median repetition in every trial
    run = _v2_epyc_run([(95810, 87887, 114543, 97471), (94200, 87594, 113954, 98627), (93125, 86826, 113933, 97567),
                        (93457, 87325, 108279, 98001), (94493, 87176, 114366, 98415)])
    a = memassess.assess(run, annotation=ANN_2666)
    gap = [f for f in a["flags"] if f["code"] == "best-median-gap"]
    assert gap and "8%" in gap[0]["text"] and "thread 0" in gap[0]["text"] and "87,325" in gap[0]["text"]
    assert a["classification"]["mem.stream"] == "dram"      # bias is reported, the measurement is still DRAM
    span = memassess.assess(_v2_epyc_run([(95810, 87887, 114543, 97471)] * 3, timing="span"), annotation=ANN_2666)
    assert "thread 0" not in next(f["text"] for f in span["flags"] if f["code"] == "best-median-gap")


def test_tight_best_median_gap_is_not_flagged():
    run = _v2_epyc_run([(97058, 95086, 118292, 114179)] * 3, timing="span")
    assert "best-median-gap" not in {f["code"] for f in memassess.assess(run, annotation=ANN_2666)["flags"]}


def test_annotation_validation():
    assert memassess.validate_annotation({"channels": 8, "mt_s": 2400})["source"] == "owner"
    for bad in ({"channels": 0}, {"mt_s": 100}, {"channels": True}, {"dimms": "x" * 301}):
        with pytest.raises(ValueError):
            memassess.validate_annotation(bad)
    assert memassess.theoretical_mbs({"channels": 8, "mt_s": 2400}) == 153600


# ------------------------------------------------------------------ native helpers (Linux only)
linux = pytest.mark.skipif(platform.system() != "Linux" or not shutil.which("gcc"), reason="native helpers need Linux + gcc")


@pytest.fixture(scope="module")
def native(tmp_path_factory):
    d = tmp_path_factory.mktemp("native2")
    for n in ("membw", "memlat"):
        subprocess.run(["gcc", "-O2", "-march=x86-64-v2", "-pthread", "-Wall", "-Werror", "-o", str(d / n),
                        str(ROOT / "benchcore" / "native" / f"{n}.c"), "-lm"], check=True)
    return d


@linux
def test_membw_v2_byte_accounting_pinning_and_validation(native):
    ncpu = len(os.sched_getaffinity(0))
    t = min(4, ncpu)
    out = subprocess.run([str(native / "membw"), "64", str(t), "4", "1"], capture_output=True, text=True, check=True).stdout
    r = b.parse_membw(out)
    meta = r["_meta"]
    assert meta["membw"] == 2 and meta["pinned"] is True and len(set(meta["cpus"])) == t
    assert meta["timing"] == "span" and meta["triad_start_skew_s"] >= 0   # native 2.1: earliest start to latest end
    n = meta["elements"]
    assert n == 64 * MiB // 8
    for k, bpe in (("copy", 16), ("scale", 16), ("add", 24), ("triad", 24), ("read", 8), ("write", 8)):
        assert r[k]["bytes"] == bpe * n
        assert r[k]["mb_s"] == pytest.approx(r[k]["bytes"] / r[k]["best_s"] / 1e6, rel=1e-3)
        assert r[k]["mb_s"] >= r[k]["mb_s_median"] >= r[k]["mb_s_worst"] > 0
        assert r[k]["imbalance"] >= 1


@linux
def test_membw_spread_order_puts_one_thread_per_core_first(native):
    ncpu = len(os.sched_getaffinity(0))
    out = subprocess.run([str(native / "membw"), "32", str(ncpu), "2", "1"], capture_output=True, text=True, check=True).stdout
    cpus = b.parse_membw(out)["_meta"]["cpus"]
    first = []
    for c in cpus:
        try:
            first.append(int(Path(f"/sys/devices/system/cpu/cpu{c}/topology/core_cpus_list").read_text().replace("-", ",").split(",")[0]))
        except OSError:
            pytest.skip("no sysfs topology")
    cores = len(set(first))
    assert len(set(first[:cores])) == cores, "the first N threads must land on N distinct cores"


@linux
def test_membw_rejects_bad_arguments(native):
    for args in (["64", "4", "1"], ["64", "4", "4", "2"], ["0", "1", "4"]):
        assert subprocess.run([str(native / "membw"), *args], capture_output=True).returncode == 2


@linux
def test_memlat_v2_pages_passes_and_pinning(native):
    out = subprocess.run([str(native / "memlat"), "--passes=3", "--pin", "--pages=4k", "0.3", "64", "65536"],
                         capture_output=True, text=True, check=True).stdout
    pts = b.parse_memlat(out)
    assert [p["size_kb"] for p in pts] == [64, 65536]
    assert all(p["passes"] == 3 and p["ns_min"] <= p["ns"] <= p["ns_max"] and p["cpu"] >= 0 for p in pts)
    assert pts[1]["ns"] > pts[0]["ns"]
    assert pts[1]["thp_pct"] in (-1.0, 0.0) or pts[1]["thp_pct"] < 5, "4k mode must not be backed by huge pages"
    h = b.parse_memlat(subprocess.run([str(native / "memlat"), "--pages=thp", "0.3", "65536"], capture_output=True, text=True,
                                      check=True).stdout)[0]
    assert h["pages"] == "thp" and h["thp_pct"] >= -1


# ------------------------------------------------------------------ server: comparability, agents, annotation API
def _host(env, agent_version, name="h1"):
    from benchlab import db
    import time
    inv = {"summary": {"threads": 8, "usable_cpus": 8}, "facts": {"logical_cpus": 8, "usable_cpus": 8}}
    pol = {"classification": "standalone", "max_workers": 8, "allow_saturation": True, "max_mem_mb": 4096,
           "allowed_categories": ["cpu", "memory", "storage"], "max_storage_mb": 2048, "scratch": {"default": "/tmp"}}
    return db.execute("INSERT INTO hosts(name,kind,classification,created,uid,agent_version,inventory,policy,enrolled,last_seen,cred_gen) "
                     "VALUES(?,?,?,?,?,?,?,?,?,?,1)", (name, "agent", "standalone", time.time(), name + "-uid", agent_version,
                                                        json.dumps(inv), json.dumps(pol), time.time(), time.time()))


def test_legacy_agent_never_receives_new_keys_and_refuses_repeats(env):
    from benchlab import db, scheduler
    hid = _host(env, "2.0.0")
    h = dict(db.one("SELECT * FROM hosts WHERE id=?", (hid,)))
    cfg = scheduler.validate_for_host({"tests": ["mem.stream"], "max_threads": 4}, h)
    assert cfg["repeats"] == 1
    sent = scheduler.agent_config(cfg, h)
    assert "repeats" not in sent and set(sent) <= set(b.LEGACY_LIMITS) | {"max_threads", "tests", "scratch"}
    with pytest.raises(ValueError, match="2.1.0"):
        scheduler.validate_for_host({"tests": ["mem.stream"], "max_threads": 4, "repeats": 3}, h)
    with pytest.raises(ValueError, match="2.1.0"):
        scheduler.validate_for_host({"tests": ["mem.latency"], "max_threads": 4, "mem_mb": 2048}, h)
    h2 = dict(db.one("SELECT * FROM hosts WHERE id=?", (_host(env, "2.1.0", "h2"),)))
    cfg2 = scheduler.validate_for_host({"tests": ["mem.stream"], "max_threads": 4, "repeats": 3}, h2)
    assert scheduler.agent_config(cfg2, h2)["repeats"] == 3


def _store_run(env, hid, rid_src, workload_v=None):
    from benchlab import db
    import time
    src = RUNS[rid_src]
    rid = db.execute("INSERT INTO runs(host_id,profile,status,config,created,env,snapshot) VALUES(?,?,?,?,?,?,?)",
                    (hid, "memory-only", "done", json.dumps(src["config"]), time.time(), json.dumps(src["env"]),
                     json.dumps(src["snapshot"])))
    for i, t in enumerate(src["tests_by_id"].values()):
        db.execute("INSERT INTO run_tests(run_id,test_id,seq,status,params,metrics,series,notes,tool_version,workload_v) "
                   "VALUES(?,?,?,?,?,?,?,?,?,?)", (rid, t["test_id"], i, "done", json.dumps(t["params"]), json.dumps(t["metrics"]),
                                                   json.dumps(t["series"]), json.dumps(t["notes"]), t["tool_version"],
                                                   workload_v or t["workload_v"]))
    return rid


def test_methodology_1_and_2_never_compare_and_implausible_runs_are_excluded(env):
    from benchlab import analysis
    hid = _host(env, "2.1.0")
    r25, r26 = _store_run(env, hid, 25), _store_run(env, hid, 26)
    r_v2 = _store_run(env, hid, 25, workload_v=2)
    analysis.set_annotation(r26, memassess.validate_annotation(dict(EPYC_ANN[26])), "test")
    a, c, v2 = analysis.load_run(r25), analysis.load_run(r26), analysis.load_run(r_v2)
    ok, reasons, ctx = analysis.comparability(a, v2, "mem.stream")
    assert not ok and any("workload definition changed" in x for x in reasons)
    ok, reasons, ctx = analysis.comparability(a, c, "mem.stream_scaling")
    assert not ok and any("not a DRAM measurement (implausible)" in x for x in reasons)
    assert any("memory configuration" in x for x in ctx) and any("WSL2" in x for x in ctx)


def test_annotation_api_adds_data_without_touching_results(env, authed):
    from benchlab import db
    cl = authed
    rid = _store_run(env, _host(env, "2.0.0"), 26)
    before = db.query("SELECT metrics, series, params FROM run_tests WHERE run_id=? ORDER BY id", (rid,))
    r = cl.put(f"/api/runs/{rid}/annotation", json=dict(EPYC_ANN[26], source="owner"))
    assert r.status_code == 200 and r.json()["assessment"]["theoretical_mbs"] == 153600
    d = cl.get(f"/api/runs/{rid}").json()
    assert d["hw_annotation"]["memory"]["mt_s"] == 2400 and d["hw_annotation"]["memory"]["entered_by"] == "tester"
    assert d["assessment"]["classification"]["mem.stream_scaling"] == "implausible"
    assert db.query("SELECT metrics, series, params FROM run_tests WHERE run_id=? ORDER BY id", (rid,)) == before
    assert db.one("SELECT action FROM audit WHERE action='run.annotate' AND target=?", (str(rid),))
    assert cl.put(f"/api/runs/{rid}/annotation", json={"channels": 0}).status_code == 422
    assert cl.put(f"/api/runs/{rid}/annotation", json={"clear": True}).json()["hw_annotation"] == {}


# ------------------------------------------------------------------ Windows build of the native helpers
MINGW = shutil.which("x86_64-w64-mingw32-gcc-posix") or shutil.which("x86_64-w64-mingw32-gcc")


@pytest.mark.skipif(not MINGW, reason="MinGW-w64 cross-compiler not installed")
@pytest.mark.parametrize("name", ["membw", "memlat"])
def test_native_helpers_cross_compile_for_windows_cleanly(tmp_path, name):
    """Same source as the Linux helpers; the Windows platform layer must build warning-free and import only system DLLs."""
    exe = tmp_path / f"{name}.exe"
    subprocess.run([MINGW, "-O2", "-march=x86-64-v2", "-Wall", "-Wextra", "-Werror", "-static", "-o", str(exe),
                    str(ROOT / "benchcore" / "native" / f"{name}.c"), "-lm"], check=True)
    assert exe.read_bytes()[:2] == b"MZ"
    objdump = shutil.which("x86_64-w64-mingw32-objdump")
    if objdump:
        dlls = {l.split(":")[1].strip().upper() for l in subprocess.run([objdump, "-p", str(exe)], capture_output=True,
                                                                        text=True, check=True).stdout.splitlines() if "DLL Name" in l}
        assert dlls <= {"KERNEL32.DLL", "ADVAPI32.DLL", "MSVCRT.DLL"}, dlls


@pytest.mark.skipif(not MINGW, reason="MinGW-w64 cross compiler not installed")
def test_windows_service_host_cross_compiles_cleanly(tmp_path):
    exe = tmp_path / "rizobench-svc.exe"
    subprocess.run([MINGW, "-O2", "-municode", "-Wall", "-Wextra", "-Werror", "-static", "-o", str(exe),
                    str(ROOT / "agent" / "windows" / "rizobench-svc.c")], check=True)
    assert exe.read_bytes()[:2] == b"MZ"
    objdump = shutil.which("x86_64-w64-mingw32-objdump")
    if objdump:
        dlls = {l.split(":")[1].strip().upper() for l in subprocess.run([objdump, "-p", str(exe)], capture_output=True,
                                                                        text=True, check=True).stdout.splitlines() if "DLL Name" in l}
        assert dlls <= {"KERNEL32.DLL", "ADVAPI32.DLL", "MSVCRT.DLL"}, dlls
