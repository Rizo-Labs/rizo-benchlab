"""API used by the UI: estimate per host, activity, dashboard, compare with comparability reasons, export, regressions."""
import csv
import io
import json
import time

from benchcore import benchmarks
from benchlab import db
from tests.conftest import enroll, queue

QUICK = {"duration": 1, "storage_mb": 64, "mem_mb": 16, "max_threads": 1, "tests": ["cpu.int_single"]}


def test_endpoints_require_auth(client):
    client.cookies.clear()
    for p in ("/api/activity", "/api/hosts", "/api/dashboard", "/api/regressions", "/api/export", "/api/enroll-tokens", "/api/agent-admin"):
        assert client.get(p).status_code == 401, p
    assert client.post("/api/estimate", json={"config": QUICK}).status_code == 401


def test_mutations_need_csrf_header(authed):
    assert authed.post("/api/estimate", json={"config": QUICK}, headers={"X-Requested-With": ""}).status_code == 403
    assert authed.post("/api/enroll-tokens", json={}, headers={"X-Requested-With": ""}).status_code == 403


def test_estimate_per_host_uses_host_policy(authed, bundle):
    a = enroll(authed, name="big", threads=16)
    b = enroll(authed, name="small", threads=2)
    cfg = {"duration": 6, "storage_mb": 512, "mem_mb": 256, "max_threads": 4, "tests": ["cpu.int_single", "cpu.scaling"]}
    j = authed.post("/api/estimate", json={"config": cfg, "host_ids": [a.host_id, b.host_id]}).json()
    assert j["valid"] is False
    by = {h["name"]: h for h in j["hosts"]}
    assert by["big"]["ok"] and by["big"]["total_s"] == benchmarks.estimate_seconds(by["big"]["config"])
    assert not by["small"]["ok"] and "exceeds the permitted 2 of 2" in by["small"]["error"]
    assert db.one("SELECT COUNT(*) n FROM runs")["n"] == 0
    assert authed.post("/api/estimate", json={"config": cfg}).json()["valid"] is False   # no hosts chosen


def test_activity_and_dashboard_track_estate(authed, bundle):
    a = enroll(authed)
    act = authed.get("/api/activity").json()
    assert act["hosts_online"] == 1 and act["running"] == [] and abs(act["server_time"] - time.time()) < 5
    rid = queue(authed, [a.host_id], overrides=QUICK)["id"]
    assert [r["id"] for r in authed.get("/api/activity").json()["queued"]] == [rid]
    job = a.take()
    a.progress(job)
    assert [r["id"] for r in authed.get("/api/activity").json()["running"]] == [rid]
    a.result(job)
    act = authed.get("/api/activity").json()
    assert act["running"] == [] and act["latest_terminal"]["id"] == rid
    d = authed.get("/api/dashboard").json()
    assert d["host_states"].get("idle") == 1 and d["agents_total"] == 1 and d["recent"][0]["host"] == "agent1"


def _done_run(c, agent, value, tests=("cpu.int_single",)):
    rid = queue(c, [agent.host_id], overrides=QUICK | {"tests": list(tests)})["id"]
    job = agent.take()
    agent.result(job, tests=[{"test_id": t, "status": "done", "started": time.time() - 1, "finished": time.time(),
                              "metrics": [{"key": "eps", "label": "Events/s", "value": value, "unit": "events/s", "hib": True}]}
                             for t in tests])
    return rid


def test_compare_explains_comparability(authed, bundle):
    a = enroll(authed, name="a")
    b = enroll(authed, name="b")
    r1, r2, r3 = _done_run(authed, a, 1000), _done_run(authed, a, 1100), _done_run(authed, b, 2000)
    c = authed.get(f"/api/compare?ids={r1},{r2},{r3}").json()
    row = next(x for x in c["rows"] if x["test"] == "cpu.int_single")
    assert row and c["runs"][2]["host"] == "b"
    blob = json.dumps(row)
    assert "different host" in blob.lower() or "cross-host" in blob.lower()


def test_export_csv_is_formula_safe_and_json_complete(authed, bundle):
    a = enroll(authed, name="=cmd|' /C calc'!A0")
    rid = _done_run(authed, a, 1234.5)
    r = authed.get(f"/api/export?ids={rid}&format=csv")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    rows = list(csv.reader(io.StringIO(r.text)))
    assert all(not cell.startswith(("=", "+", "-", "@")) or cell.replace(".", "").lstrip("-").isdigit()
               for row in rows[1:] for cell in row)
    j = authed.get(f"/api/export?ids={rid}&format=json").json()
    assert j["runs"][0]["id"] == rid and j["runs"][0]["tests"][0]["metrics"][0]["value"] == 1234.5
    rep = authed.get(f"/api/compare/report?ids={rid}")
    assert rep.status_code == 200 and rep.text.startswith("#")


def test_regression_detection(authed, bundle):
    a = enroll(authed)
    for v in (1000, 1010, 995, 1005):
        _done_run(authed, a, v)
    assert authed.get("/api/regressions").json() == []
    bad = _done_run(authed, a, 700)
    regs = authed.get("/api/regressions").json()
    assert regs and regs[0]["run_id"] == bad and regs[0]["test"] == "cpu.int_single" and regs[0]["change_pct"] < -20


def test_wall_meter_power_entry(authed, bundle):
    a = enroll(authed)
    rid = _done_run(authed, a, 1000)
    assert authed.put(f"/api/runs/{rid}/power", json={"load_w": 210, "idle_w": 120, "notes": "plug meter"}).status_code == 200
    assert authed.get(f"/api/runs/{rid}").json()["power"]["wall"]["kind"] == "measured"
    assert authed.put(f"/api/runs/{rid}/power", json={"load_w": -3}).status_code == 422


def test_candidate_preview_stores_nothing(authed):
    authed.put("/api/settings", json={"kwh_price": 0.30, "hours_per_year": 8760})
    body = {"name": "R740 2x6230", "price_gbp": 650, "watts": 180, "watts_kind": "estimated"}
    ev = authed.post("/api/candidates/preview", json=body).json()["evaluation"]
    assert abs(ev["annual_cost_gbp"] - 0.180 * 8760 * 0.30) < 1e-6
    assert ev["score"] is None and ev["perf_per_gbp"] is None
    assert authed.get("/api/candidates").json()["candidates"] == []
    assert authed.post("/api/candidates/preview", json=body | {"run_id": 9999}).status_code == 422


def test_static_assets_revalidate_and_keep_csp(client):
    r = client.get("/static/index.html")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-cache"
    assert "default-src 'self'" in r.headers["content-security-policy"]
    root = client.get("/")
    assert root.headers["cache-control"] == "no-cache" and 'type="module"' in root.text


def test_host_edit_and_grouping(authed, bundle):
    phys = enroll(authed, name="hypervisor1", classification="physical")
    g = enroll(authed, name="guest", group="lab")
    r = authed.put(f"/api/hosts/{g.host_id}", json={"display_name": "Guest 1", "classification": "vm", "group": "lab",
                                                     "parent_id": phys.host_id, "notes": "x"})
    assert r.status_code == 200 and r.json()["parent_id"] == phys.host_id
    assert authed.put(f"/api/hosts/{phys.host_id}", json={"display_name": "p", "classification": "physical",
                                                          "parent_id": g.host_id}).status_code == 422
    ids = queue(authed, [], group="lab", overrides=QUICK)["ids"]
    assert len(ids) == 1
