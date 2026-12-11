"""Resource flexibility: detected topology vs permitted ceiling, thread presets, storage parameters gated by agent
version, production storage confirmation, generation-1 policy migration and backward-compatible comparability."""
import os
import time

import pytest

from benchcore import benchmarks as b
from benchlab import analysis, db, scheduler
from rizobench_agent import policy as P
from tests.conftest import enroll, queue

STO = {"duration": 1, "storage_mb": 64, "mem_mb": 16, "tests": ["sto.rand"]}


# ---------------------------------------------------------------- catalogue
def test_ladder_includes_topology_marks():
    assert b.thread_ladder(36) == [1, 2, 4, 8, 16, 32, 36]
    assert b.thread_ladder(36, b.topology_marks({"physical_cores": 18})) == [1, 2, 4, 8, 16, 18, 32, 36]
    two = {"physical_cores": 40, "numa": [{"id": 0, "cpus": list(range(40))}, {"id": 1, "cpus": list(range(40, 80))}]}
    assert b.thread_ladder(80, b.topology_marks(two)) == [1, 2, 4, 8, 16, 32, 40, 64, 80]
    assert b.thread_ladder(8, [16, None, 0]) == [1, 2, 4, 8]      # marks above n or unknown are ignored


def test_storage_parameters_validated_and_defaults_unchanged():
    out = b.validate_config(dict(STO, max_threads=4), ncpu_limit=8)
    assert {k: out[k] for k in b.STORAGE_KEYS} == {"sto_seq_bs_kib": 0, "sto_rand_bs_kib": 0, "sto_qd": 0, "sto_jobs": 1}
    assert b.sto_params(out) == {"seq_bs_kib": 1024, "rand_bs_kib": 4, "seq_qd": 16, "rand_qd": 32, "jobs": 1}
    assert (b._bs(1024), b._bs(4), b._bs(64)) == ("1M", "4k", "64k")   # identical spelling to pre-2.4 job records
    for bad in ({"sto_rand_bs_kib": 6}, {"sto_rand_bs_kib": 2}, {"sto_seq_bs_kib": 32768}, {"sto_qd": 300}, {"sto_jobs": 0}):
        with pytest.raises(ValueError):
            b.validate_config(dict(STO, max_threads=4, **bad), ncpu_limit=8)
    with pytest.raises(ValueError, match="sto_jobs"):
        b.validate_config(dict(STO, max_threads=4, sto_jobs=8), ncpu_limit=4)
    assert b.validate_config(dict(STO, max_threads=4, storage_mb=32768, sto_qd=64, sto_jobs=4, sto_rand_bs_kib=16), ncpu_limit=8)["sto_qd"] == 64


def test_agent_limits_by_generation():
    assert "repeats" not in b.agent_limits((2, 0, 0))
    assert "sto_qd" not in b.agent_limits((2, 3, 0)) and b.agent_limits((2, 3, 0))["storage_mb"] == (64, 8192)
    assert "sto_qd" in b.agent_limits((2, 4, 0)) and "gpu_device" not in b.agent_limits((2, 6, 1))   # GPU device: 2.7.0
    assert b.agent_limits((2, 7, 0)) is b.LIMITS


# ---------------------------------------------------------------- policy migration
def test_unedited_generation1_policy_migrates(tmp_path):
    f = tmp_path / "policy.conf"
    f.write_text(P.render_default_v1("physical"))
    os.chmod(f, 0o640)
    klass, backup = P.migrate_unmodified(str(f), windows=False)
    assert klass == "physical" and open(backup).read() == P.render_default_v1("physical")
    assert f.read_text() == P.render_default("physical", windows=False) and oct(f.stat().st_mode & 0o777) == "0o640"
    assert P.migrate_unmodified(str(f), windows=False) is None          # already current
    pol = P.Policy.load(f, logical=36, mem_total_kib=192 * 1048576)
    assert pol.d["max_workers"] == 36 and "storage" in pol.d["allowed_categories"]


def test_edited_policy_is_never_touched(tmp_path):
    f = tmp_path / "policy.conf"
    text = P.render_default_v1("physical").replace("# max_workers = 8", "max_workers = 12")
    f.write_text(text)
    assert P.migrate_unmodified(str(f), windows=False) is None and f.read_text() == text
    assert not (tmp_path / "policy.conf.gen1").exists()


# ---------------------------------------------------------------- server: topology, presets, gating
def _gen1_physical(authed, name="gen1host", threads=36):
    """A physical host still on the generation-1 default policy (half the CPUs, no storage), as left by a pre-2.4 agent install."""
    return enroll(authed, name=name, classification="physical", threads=threads, max_workers=threads // 2,
                  allow_saturation=False, allowed_categories=["cpu", "memory"], max_storage_mb=1024)


def test_limits_distinguish_detected_from_permitted(authed, bundle):
    a = _gen1_physical(authed)
    h = authed.get("/api/hosts").json()
    lim = next(x for x in h if x["id"] == a.host_id)["limits"]
    assert lim["topology"]["logical_cpus"] == 36 and lim["topology"]["physical_cores"] == 18
    assert lim["topology"]["threads_per_core"] == 2 and lim["max_workers"] == 18
    assert lim["limited_by"][0]["source"] == "agent local policy" and "generation-1" in lim["limited_by"][0]["how"]
    assert lim["storage_blocked_by"] == ["agent local policy (allowed_categories)"]
    assert lim["presets"]["physical"] == {"threads": 18, "allowed": True}
    assert lim["presets"]["logical"] == {"threads": 36, "allowed": False}


def test_presets_resolve_per_host_and_explain_caps(authed, bundle):
    big = enroll(authed, name="big", classification="standalone", threads=36)
    small = enroll(authed, name="small", classification="vm", threads=4)
    capped = _gen1_physical(authed)
    cfg = {"duration": 1, "storage_mb": 64, "mem_mb": 16, "tests": ["cpu.int_multi"]}
    j = authed.post("/api/estimate", json={"config": cfg, "host_ids": [big.host_id, small.host_id], "thread_preset": "physical",
                                           "confirm_saturation": True}).json()
    by = {x["name"]: x for x in j["hosts"]}
    assert j["valid"] and by["big"]["config"]["max_threads"] == 18 and by["small"]["config"]["max_threads"] == 2
    j = authed.post("/api/estimate", json={"config": cfg, "host_ids": [big.host_id, capped.host_id], "thread_preset": "logical",
                                           "confirm_saturation": True}).json()
    by = {x["name"]: x for x in j["hosts"]}
    assert by["big"]["ok"] and by["big"]["config"]["max_threads"] == 36 and by["big"]["saturating"]
    assert not by["gen1host"]["ok"] and "36 workers (logical) exceeds the permitted 18 of 36" in by["gen1host"]["error"]
    assert "agent local policy" in by["gen1host"]["error"]
    r = queue(authed, [big.host_id], overrides=cfg, thread_preset="logical", confirm_saturation=True)
    assert db.jl(db.one("SELECT config FROM runs WHERE id=?", (r["id"],))["config"])["max_threads"] == 36
    assert authed.post("/api/runs", json={"profile": "quick", "host_ids": [big.host_id], "overrides": cfg,
                                          "thread_preset": "everything"}).status_code == 422


def test_storage_on_production_needs_confirmation_not_classification(authed, bundle):
    a = enroll(authed, name="pve", classification="physical", threads=36, max_workers=36, allow_saturation=True,
               allowed_categories=["cpu", "memory", "storage"], max_storage_mb=16384)
    body = {"profile": "quick", "host_ids": [a.host_id], "overrides": STO | {"max_threads": 1}}
    r = authed.post("/api/runs", json=body)
    assert r.status_code == 422 and "confirm benchmarking production storage" in r.text
    est = authed.post("/api/estimate", json={"config": STO | {"max_threads": 1}, "host_ids": [a.host_id]}).json()
    assert est["hosts"][0]["needs_production_confirm"] and est["hosts"][0]["production_storage"]
    rid = queue(authed, [a.host_id], overrides=STO | {"max_threads": 1}, confirm_production=True)["id"]
    job = a.take()
    assert job["run_id"] == rid and job["confirm_production"] is True


def test_cli_run_can_confirm_production_storage(authed, bundle, capsys):
    """Found qualifying the macOS agent on a physical (production = yes) Mac: the CLI had no way to confirm storage."""
    from benchlab import cli
    a = enroll(authed, name="pve-cli", classification="physical", threads=36, max_workers=36,
               allowed_categories=["cpu", "memory", "storage"], max_storage_mb=16384)
    args = ["run", "--host", "pve-cli", "--profile", "quick", "--tests", "sto.rand", "--storage-mb", "64",
            "--max-threads", "1", "--duration", "1"]
    assert cli.main(args) == 3 and "confirm benchmarking production storage" in capsys.readouterr().err
    assert cli.main(args + ["--confirm-production"]) == 0
    job = a.take()
    assert job["confirm_production"] is True and job["config"]["tests"] == ["sto.rand"]


def test_storage_parameters_need_agent_24_and_are_stripped_for_older(authed, bundle):
    a = enroll(authed, name="old", classification="vm", threads=8, max_storage_mb=16384)
    cfg = STO | {"max_threads": 1, "sto_qd": 64}
    r = authed.post("/api/runs", json={"profile": "quick", "host_ids": [a.host_id], "overrides": cfg})
    assert r.status_code == 422 and "need agent 2.4.0" in r.text
    r = authed.post("/api/runs", json={"profile": "quick", "host_ids": [a.host_id], "overrides": STO | {"max_threads": 1, "storage_mb": 9000}})
    assert r.status_code == 422 and "above 8192 MB needs agent 2.4.0" in r.text
    queue(authed, [a.host_id], overrides=STO | {"max_threads": 1})
    job = a.take()
    assert not set(b.STORAGE_KEYS) & set(job["config"])        # a 2.0 agent refuses unknown keys: defaults are stripped
    db.execute("UPDATE hosts SET agent_version='2.4.0' WHERE id=?", (a.host_id,))
    h = db.one("SELECT * FROM hosts WHERE id=?", (a.host_id,))
    assert scheduler.validate_for_host(cfg | {"storage_mb": 9000}, h)["sto_qd"] == 64
    assert scheduler.agent_config(scheduler.validate_for_host(cfg, h), h)["sto_qd"] == 64


# ---------------------------------------------------------------- comparability with historical runs
def test_historical_runs_without_new_keys_stay_comparable():
    def run(rid, cfg, jobs):
        return {"id": rid, "host_id": 1, "host": "h", "host_display": "h", "host_class": "vm", "config": cfg, "env": {},
                "snapshot": None, "hw_annotation": {}, "host_summary": {},
                "tests_by_id": {"sto.rand": {"test_id": "sto.rand", "workload_v": 1, "params": {"jobs": jobs}, "tool_version": "fio-3.39"}}}
    old_jobs = [{"bs": "4k", "iodepth": 32, "rw": "randread", "direct": 1, "numjobs": 1}]
    old = run(1, {"duration": 6, "storage_mb": 1024, "scratch": "default"}, old_jobs)   # pre-2.4 record: no sto_* keys
    new = run(2, b.validate_config({"duration": 6, "storage_mb": 1024, "tests": ["sto.rand"], "max_threads": 4}, ncpu_limit=8), old_jobs)
    ok, reasons, _ = analysis.comparability(old, new, "sto.rand")
    assert ok, reasons
    deep = run(3, b.validate_config({"duration": 6, "storage_mb": 1024, "tests": ["sto.rand"], "max_threads": 4, "sto_qd": 64}, ncpu_limit=8),
               [dict(old_jobs[0], iodepth=64)])
    ok, reasons, _ = analysis.comparability(old, deep, "sto.rand")
    assert not ok and any("sto qd" in r for r in reasons) and "fio job parameters differ" in reasons


# ---------------------------------------------------------------- comparison overview
def _done(a, authed, tests, metrics, extra=None, threads=2):
    """Queue and complete a run whose tests report the given metrics ({test_id: [(key, value, hib), ...]})."""
    rid = queue(authed, [a.host_id], overrides={"duration": 1, "storage_mb": 64, "mem_mb": 16, "max_threads": threads,
                                                 "tests": tests}, confirm_production=True)["id"]
    job = a.take()
    now = time.time()
    out = []
    for t in tests:
        x = {"test_id": t, "status": "done", "started": now - 2, "finished": now,
             "metrics": [{"key": k, "label": k, "value": v, "unit": "", "hib": hib} for k, v, hib in metrics.get(t, [])]}
        x.update((extra or {}).get(t, {}))
        out.append(x)
    assert a.result(job, tests=out).status_code == 200
    return rid


def test_overview_groups_picks_sources_and_orients_deltas(authed, bundle):
    a = enroll(authed, name="gen1host", classification="vm", threads=8, max_storage_mb=16384)
    b2 = enroll(authed, name="other", classification="vm", threads=8, max_storage_mb=16384)
    cpu1 = _done(a, authed, ["cpu.int_single"], {"cpu.int_single": [("eps", 400.0, True)]})
    mem1 = _done(a, authed, ["mem.latency", "sto.latency"], {"mem.latency": [("mem_ns", 100.0, False)], "sto.latency": [("read_p99", 90.0, False)]},
                 extra={"sto.latency": {"series": {"percentiles": {"points": [{"x": "p95", "read_us": 70.0, "write_us": 80.0}]}}}})
    cpu2 = _done(b2, authed, ["cpu.int_single", "mem.latency"], {"cpu.int_single": [("eps", 500.0, True)], "mem.latency": [("mem_ns", 80.0, False)]})
    # same-host runs of one configuration share a column; the other host gets its own
    assert analysis.auto_groups([cpu1, mem1, cpu2]) == [[cpu1, mem1], [cpu2]]
    again = _done(a, authed, ["cpu.int_single"], {"cpu.int_single": [("eps", 420.0, True)]})
    assert analysis.auto_groups([cpu1, mem1, again]) == [[cpu1, mem1], [again]]     # before/after pair stays comparable
    ov = authed.get(f"/api/compare/overview?ids={cpu1},{mem1},{cpu2}").json()
    assert [c["ids"] for c in ov["columns"]] == [[cpu1, mem1], [cpu2]]
    rows = {r["id"]: r for r in ov["rows"]}
    single = rows["cpu_single"]["cells"]
    assert single[0] == {"value": 400.0, "run": cpu1} and single[1]["value"] == 500.0 and single[1]["run"] == cpu2
    lat = rows["dram_lat"]
    assert lat["hib"] is False and lat["cells"][0]["run"] == mem1 and lat["cells"][1]["value"] == 80.0
    # p95 recovered from the percentile series of a run recorded before read_p95 was a metric
    assert rows["lat_r95"]["cells"][0] == {"value": 70.0, "run": mem1}
    assert rows["lat_r95"]["cells"][1]["value"] is None                  # missing metric: shown empty, never zero
    assert "dram_bw" not in rows and "sys_w" not in rows                 # nothing measured anywhere: row omitted
    assert any("temperature" in n for n in ov["not_recorded"])
    # explicit grouping and the limits
    ov = authed.get(f"/api/compare/overview?groups={cpu2},{cpu1}+{mem1}").json()
    assert [c["ids"] for c in ov["columns"]] == [[cpu2], [cpu1, mem1]]
    assert authed.get("/api/compare/overview?groups=a+b").status_code == 422
    assert authed.get("/api/compare/overview?groups=" + ",".join("+".join(str(cpu1) for _ in range(3)) for _ in range(6))).status_code == 422
