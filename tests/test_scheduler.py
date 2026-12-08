"""Distributed orchestration: campaigns, per-physical-host concurrency, leases, recovery, cancellation, idempotent results."""
import threading
import time

import pytest

from benchlab import config, db, scheduler
from tests.conftest import enroll, queue

ONE = {"tests": ["cpu.int_single"], "duration": 2}


def status(rid):
    return db.one("SELECT status FROM runs WHERE id=?", (rid,))["status"]


def test_campaign_is_all_or_nothing(authed, bundle):
    a = enroll(authed, name="a", threads=8)
    b = enroll(authed, name="b", threads=2)
    r = authed.post("/api/runs", json={"profile": "quick", "host_ids": [a.host_id, b.host_id], "overrides": {"max_threads": 4}})
    assert r.status_code == 422 and "b" in r.json()["detail"]
    assert db.one("SELECT COUNT(*) n FROM runs")["n"] == 0


def test_saturation_must_be_confirmed_and_permitted(authed, bundle):
    a = enroll(authed, name="a", threads=4)
    over = {"overrides": {"tests": ["cpu.int_multi"], "duration": 2, "max_threads": 4}}
    assert authed.post("/api/runs", json={"profile": "quick", "host_ids": [a.host_id]} | over).status_code == 422
    assert authed.post("/api/runs", json={"profile": "quick", "host_ids": [a.host_id], "confirm_saturation": True} | over).status_code == 200
    p = enroll(authed, name="p", classification="physical", threads=4)
    r = authed.post("/api/runs", json={"profile": "quick", "host_ids": [p.host_id], "confirm_saturation": True} | over)
    assert r.status_code == 422 and "not permitted" in r.json()["detail"]


def test_no_job_without_poll_and_nothing_auto_scheduled(authed, bundle):
    a = enroll(authed)
    for _ in range(3):
        assert a.poll().json().get("job") is None
    assert db.one("SELECT COUNT(*) n FROM runs")["n"] == 0


def test_one_job_per_physical_host_including_guests(authed, bundle):
    phys = enroll(authed, name="pve", classification="physical", threads=16)
    g1 = enroll(authed, name="g1", parent_id=phys.host_id)
    g2 = enroll(authed, name="g2", parent_id=phys.host_id)
    other = enroll(authed, name="elsewhere")
    ids = queue(authed, [g1.host_id, g2.host_id, other.host_id], overrides=ONE, mode="parallel", max_parallel=8)["ids"]
    j1 = g1.take()
    assert j1 and g2.take() is None, "a second guest of the same machine must wait"
    assert other.take() is not None, "another machine runs concurrently"
    assert phys.take() is None
    assert g1.result(j1).json()["status"] == "done"
    assert g2.take() is not None
    assert status(ids[0]) == "done"


def test_sequential_campaign_runs_in_order(authed, bundle):
    a, b = enroll(authed, name="a"), enroll(authed, name="b")
    ids = queue(authed, [a.host_id, b.host_id], overrides=ONE, mode="sequential")["ids"]
    assert b.take() is None
    ja = a.take()
    assert ja["run_id"] == ids[0] and b.take() is None
    a.result(ja)
    assert b.take()["run_id"] == ids[1]


def test_parallel_campaign_respects_max_parallel(authed, bundle):
    ags = [enroll(authed, name=f"h{i}") for i in range(3)]
    queue(authed, [x.host_id for x in ags], overrides=ONE, mode="parallel", max_parallel=2)
    got = [x.take() for x in ags]
    assert sum(1 for j in got if j) == 2


def test_concurrent_claims_never_double_dispatch(authed, bundle):
    a = enroll(authed)
    queue(authed, [a.host_id], overrides=ONE)
    queue(authed, [a.host_id], overrides=ONE)
    results = []
    barrier = threading.Barrier(8)

    def worker():
        barrier.wait()
        results.append(scheduler.claim(a.host_id))
    ts = [threading.Thread(target=worker) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sum(1 for r in results if r) == 1
    assert db.one("SELECT COUNT(*) n FROM runs WHERE status='dispatched'")["n"] == 1


def test_progress_renews_lease_and_marks_running(authed, bundle):
    a = enroll(authed)
    rid = queue(authed, [a.host_id], overrides=ONE)["id"]
    job = a.take()
    r = a.progress(job, [{"test_id": "cpu.int_single", "status": "running", "started": time.time()}], "cpu.int_single")
    assert r.json()["lease_valid"] and not r.json()["cancel"]
    row = db.one("SELECT * FROM runs WHERE id=?", (rid,))
    assert row["status"] == "running" and row["lease_expires"] > time.time() + config.LEASE_S - 5
    stale = a.progress(dict(job, lease="f" * 32)).json()
    assert stale["cancel"] is True and stale["lease_valid"] is False


def test_lost_lease_interrupts_without_rerun(authed, bundle):
    a = enroll(authed)
    rid = queue(authed, [a.host_id], overrides=ONE)["id"]
    job = a.take()
    a.progress(job)
    scheduler.reap(now=time.time() + config.LEASE_S + 1)
    assert status(rid) == "interrupted"
    assert a.take() is None, "interrupted jobs are never re-dispatched automatically"
    assert db.one("SELECT COUNT(*) n FROM runs")["n"] == 1
    # a late result from the agent is still recorded, with an explanation
    r = a.result(job)
    assert r.json()["status"] == "done"
    assert "after the server had marked" in db.one("SELECT error FROM runs WHERE id=?", (rid,))["error"]


def test_unacknowledged_dispatch_times_out(authed, bundle):
    a = enroll(authed)
    rid = queue(authed, [a.host_id], overrides=ONE)["id"]
    a.take()
    scheduler.reap(now=time.time() + config.DISPATCH_ACK_S + 1)
    row = db.one("SELECT status, error FROM runs WHERE id=?", (rid,))
    assert row["status"] == "interrupted" and "acknowledge" in row["error"]


def test_server_restart_extends_leases(authed, bundle):
    a = enroll(authed)
    rid = queue(authed, [a.host_id], overrides=ONE)["id"]
    a.take()
    db.execute("UPDATE runs SET lease_expires=? WHERE id=?", (time.time() - 5, rid))
    scheduler.recover_after_restart()
    scheduler.reap()
    assert status(rid) == "dispatched"


def test_offline_host_queue_becomes_unavailable(authed, bundle):
    a = enroll(authed)
    rid = queue(authed, [a.host_id], overrides=ONE)["id"]
    db.execute("UPDATE hosts SET last_seen=? WHERE id=?", (time.time() - 10_000, a.host_id))
    scheduler.reap(now=time.time() + config.QUEUE_UNAVAILABLE_S + 1)
    assert status(rid) == "unavailable"


def test_cancel_queued_and_running(authed, bundle):
    a = enroll(authed)
    r1, r2 = (queue(authed, [a.host_id], overrides=ONE)["id"] for _ in range(2))
    job = a.take()
    assert authed.post(f"/api/runs/{r2}/cancel").json()["status"] == "cancelled"
    assert authed.post(f"/api/runs/{r1}/cancel").json()["status"] == "cancelling"
    assert a.progress(job).json()["cancel"] is True
    assert a.result(job, status="cancelled", tests=[]).json()["status"] == "cancelled"
    assert status(r1) == "cancelled"


def test_results_are_idempotent_and_lease_bound(authed, bundle):
    a = enroll(authed)
    rid = queue(authed, [a.host_id], overrides=ONE)["id"]
    job = a.take()
    assert a.result(job, lease="0" * 32).status_code == 409
    assert a.result(job).json() == {"ok": True, "status": "done"}
    again = a.result(job).json()
    assert again["duplicate"] is True
    assert db.one("SELECT COUNT(*) n FROM run_tests WHERE run_id=?", (rid,))["n"] == 1


def test_local_policy_refusal_is_reported_as_failed(authed, bundle):
    a = enroll(authed)
    rid = queue(authed, [a.host_id], overrides=ONE)["id"]
    job = a.take()
    a.result(job, status="rejected", tests=[], error="storage tests are not enabled on this host")
    row = db.one("SELECT status, error FROM runs WHERE id=?", (rid,))
    assert row["status"] == "failed" and row["error"].startswith("Refused by the host's local safety policy")


def test_snapshot_is_immutable(authed, bundle):
    a = enroll(authed)
    rid = queue(authed, [a.host_id], overrides=ONE)["id"]
    a.result(a.take())
    with pytest.raises(Exception):
        db.execute("UPDATE runs SET snapshot='{}' WHERE id=?", (rid,))


def test_disabled_host_gets_nothing_and_queue_limit(authed, bundle, monkeypatch):
    a = enroll(authed)
    authed.post(f"/api/hosts/{a.host_id}/disable")
    r = authed.post("/api/runs", json={"profile": "quick", "host_ids": [a.host_id], "overrides": ONE})
    assert r.status_code == 422 and "disabled" in r.json()["detail"]
    authed.post(f"/api/hosts/{a.host_id}/enable")
    monkeypatch.setattr(config, "MAX_ACTIVE_RUNS", 1)
    queue(authed, [a.host_id], overrides=ONE)
    assert authed.post("/api/runs", json={"profile": "quick", "host_ids": [a.host_id], "overrides": ONE}).status_code == 429


def test_soft_remove_keeps_history_and_restore(authed, bundle):
    a = enroll(authed)
    rid = queue(authed, [a.host_id], overrides=ONE)["id"]
    a.result(a.take())
    assert authed.delete(f"/api/hosts/{a.host_id}").status_code == 200
    assert a.poll().json()["code"] == "revoked"
    assert authed.get(f"/api/runs/{rid}").json()["host_removed"] is True
    assert all(h["id"] != a.host_id for h in authed.get("/api/hosts").json())
    assert any(h["id"] == a.host_id for h in authed.get("/api/hosts?include_removed=true").json())
    assert authed.post(f"/api/hosts/{a.host_id}/restore").status_code == 200


def test_cli_run_status_cancel_use_the_same_validation(authed, bundle, capsys):
    from benchlab import cli
    a = enroll(authed, name="clihost", threads=4)
    assert cli.main(["run", "--host", "clihost", "--tests", "cpu.int_multi", "--max-threads", "4", "--duration", "2"]) == 3  # saturating
    assert db.one("SELECT COUNT(*) n FROM runs")["n"] == 0
    assert cli.main(["run", "--host", str(a.host_id), "--tests", "cpu.int_single", "--duration", "2", "--label", "cli"]) == 0
    rid = db.one("SELECT id FROM runs")["id"]
    assert db.one("SELECT requested_by FROM runs WHERE id=?", (rid,))["requested_by"].startswith("cli:")
    assert cli.main(["cancel", str(rid)]) == 0 and status(rid) == "cancelled"
    capsys.readouterr()
    assert cli.main(["status", str(rid)]) == 0 and '"cancelled"' in capsys.readouterr().out


def test_run_start_is_the_earliest_reported_test_start(authed, bundle):
    a = enroll(authed)
    rid = queue(authed, [a.host_id], overrides=ONE)["id"]
    job = a.take()
    time.sleep(0.4)
    ts = time.time() - 0.2                       # after dispatch, before now
    a.progress(job, [{"test_id": "cpu.int_single", "status": "running", "started": ts}], "x")   # first report arrives late
    a.result(job, tests=[{"test_id": "cpu.int_single", "status": "done", "started": ts, "finished": time.time(),
                          "metrics": [{"key": "eps", "label": "Events/s", "value": 1.0, "unit": "events/s", "hib": True}]}])
    row = db.one("SELECT started, dispatched FROM runs WHERE id=?", (rid,))
    assert abs(row["started"] - ts) < 0.01 and row["started"] >= row["dispatched"]
    # a forged start before dispatch is clamped to the dispatch time
    rid2 = queue(authed, [a.host_id], overrides=ONE)["id"]
    job2 = a.take()
    a.result(job2, started=1.0)
    row = db.one("SELECT started, dispatched FROM runs WHERE id=?", (rid2,))
    assert row["started"] == row["dispatched"]
