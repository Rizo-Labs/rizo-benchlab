import json

import pytest

from benchlab import db, value


def test_ownership_math():
    o = value.ownership(price=400, watts=200, kwh_price=0.30, hours_per_year=8760)
    assert o["annual_kwh"] == pytest.approx(1752)
    assert o["annual_cost_gbp"] == pytest.approx(525.6)
    assert o["tco_gbp"]["3"] == pytest.approx(400 + 3 * 525.6)


def test_no_power_means_no_running_cost():
    o = value.ownership(400, None, 0.3, 8760)
    assert o["annual_cost_gbp"] is None and o["tco_gbp"]["5"] is None


def test_untested_candidate_has_no_score(env):
    ev = value.evaluate({"price_gbp": 300, "watts": 150, "watts_kind": "measured", "run_id": None}, 0.3, 8760)
    assert ev["score"] is None and ev["perf_per_gbp"] is None and ev["perf_per_watt"] is None
    assert ev["score_basis"] == "no benchmark data"


def _run_with_score(score):
    hid = db.execute("INSERT INTO hosts(name,kind,created) VALUES('v','agent',0)")
    rid = db.execute("INSERT INTO runs(host_id,profile,status,config,created) VALUES(?,?,?,?,?)", (hid, "q", "done", "{}", 0))
    db.execute("INSERT INTO run_tests(run_id,test_id,seq,status,metrics) VALUES(?,?,?,?,?)",
               (rid, "cpu.int_multi", 0, "done", json.dumps([{"key": "eps", "label": "x", "value": score, "unit": "e/s", "hib": True}])))
    return rid


def test_estimated_power_withholds_perf_per_watt(env):
    rid = _run_with_score(4000)
    ev = value.evaluate({"price_gbp": 400, "watts": 200, "watts_kind": "estimated", "run_id": rid}, 0.3, 8760)
    assert ev["perf_per_gbp"] == pytest.approx(10)
    assert ev["perf_per_watt"] is None and "estimated" in ev["perf_per_watt_note"]


def test_measured_power_gives_perf_per_watt(env):
    rid = _run_with_score(4000)
    ev = value.evaluate({"price_gbp": 400, "watts": 200, "watts_kind": "measured", "run_id": rid}, 0.3, 8760)
    assert ev["perf_per_watt"] == pytest.approx(20)
    assert ev["perf_per_gbp_tco"] == pytest.approx(4000 / (400 + 3 * 525.6))


def test_measured_run_power_preferred_over_rapl(env):
    rid = _run_with_score(4000)
    db.execute("UPDATE runs SET power=? WHERE id=?", (json.dumps({"rapl": {"avg_w": 90, "kind": "measured-partial"},
                                                                 "wall": {"load_w": 250, "kind": "measured"}}), rid))
    p = value.run_power(rid)
    assert p["watts"] == 250 and p["kind"] == "measured"
    ev = value.evaluate({"price_gbp": 400, "watts": None, "watts_kind": "estimated", "run_id": rid}, 0.3, 8760)
    assert ev["perf_per_watt"] == pytest.approx(16) and ev["power_basis"] == "measured"


def test_rapl_only_is_labelled_partial(env):
    rid = _run_with_score(4000)
    db.execute("UPDATE runs SET power=? WHERE id=?", (json.dumps({"rapl": {"avg_w": 80, "kind": "measured-partial"}}), rid))
    ev = value.evaluate({"price_gbp": 400, "watts": None, "watts_kind": "estimated", "run_id": rid}, 0.3, 8760)
    assert ev["perf_per_watt"] is None and ev.get("cpu_perf_per_watt_rapl") == pytest.approx(50)
