"""Enrolment tokens, signed agent requests (replay, skew, tampering), revocation, rotation and untrusted submissions."""
import json
import time

import pytest

from benchlab import db
from tests.conftest import enroll, fake_inventory, issue_token, queue


def _enroll_raw(c, tok, **kw):
    return c.post("/api/agent/v1/enroll", json={"token": tok, "agent_version": "2.0.0", "hostname": "h",
                                                "inventory": fake_inventory(), "policy": {"max_workers": 8}} | kw)


def test_token_requires_bundle_and_is_shown_once(authed, bundle):
    tok, j = issue_token(authed)
    assert "--cacert" not in j["command"] and "--token-file" in j["command"] and tok not in json.dumps(authed.get("/api/enroll-tokens").json())
    assert db.one("SELECT token_hash FROM enroll_tokens")["token_hash"] != tok   # only the hash is stored


def test_install_command_embeds_ca_and_never_disables_tls(authed, bundle, tmp_path, monkeypatch):
    from benchlab import config
    ca = tmp_path / "ca.pem"
    ca.write_text("-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n")
    monkeypatch.setattr(config, "AGENT_CA_FILE", str(ca))
    r = authed.post("/api/enroll-tokens", json={"name": "x"}).json()
    cmd = r["command"]
    assert "BEGIN CERTIFICATE" in cmd and "--cacert $d/ca.pem" in cmd and "--proto =https" in cmd
    for bad in ("-k ", "--insecure", "verify=False", "check_hostname"):
        assert bad not in cmd


def test_token_single_use_and_expiry(authed, bundle):
    tok, _ = issue_token(authed)
    assert _enroll_raw(authed, tok).status_code == 200
    r = _enroll_raw(authed, tok)
    assert r.status_code == 401 and r.json()["code"] == "token_used"
    tok2, j = issue_token(authed)
    db.execute("UPDATE enroll_tokens SET expires=? WHERE id=?", (time.time() - 1, j["id"]))
    assert _enroll_raw(authed, tok2).json()["code"] == "token_expired"
    tok3, j3 = issue_token(authed)
    authed.delete(f"/api/enroll-tokens/{j3['id']}")
    assert _enroll_raw(authed, tok3).json()["code"] == "bad_token"
    assert _enroll_raw(authed, "x" * 43).json()["code"] == "bad_token"


def test_enrolment_rate_limited(authed, bundle):
    codes = [_enroll_raw(authed, "y" * 43).status_code for _ in range(12)]
    assert 429 in codes


def test_signed_requests_and_tampering(authed, bundle):
    a = enroll(authed)
    assert a.poll().status_code == 200
    r = a.post("/poll", {"status": "idle"}, secret="00" * 32)
    assert r.status_code == 401 and r.json()["code"] == "bad_signature"
    # signature for one path is not valid for another
    r = a.post("/inventory", {"inventory": fake_inventory()}, sign_path="/api/agent/v1/poll")
    assert r.json()["code"] == "bad_signature"
    assert authed.post("/api/agent/v1/poll", json={}).json()["code"] == "unauthenticated"
    assert authed.post("/api/agent/v1/poll", json={}, headers={"Authorization": "Bearer x"}).json()["code"] == "unauthenticated"


def test_replay_and_clock_skew_rejected(authed, bundle):
    a = enroll(authed)
    n = "ab" * 16
    assert a.post("/poll", {"status": "idle"}, nonce=n).status_code == 200
    r = a.post("/poll", {"status": "idle"}, nonce=n)
    assert r.status_code == 401 and r.json()["code"] == "replay"
    r = a.post("/poll", {"status": "idle"}, ts=time.time() - 900)
    assert r.json()["code"] == "clock_skew" and "server_time" in r.json()


def test_revocation_stops_agent_and_cancels_work(authed, bundle):
    a = enroll(authed)
    rid = queue(authed, [a.host_id], overrides={"tests": ["cpu.int_single"]})["id"]
    job = a.take()
    assert job["run_id"] == rid
    assert authed.post(f"/api/hosts/{a.host_id}/revoke").status_code == 200
    assert a.poll().json()["code"] == "revoked"
    assert db.one("SELECT status FROM runs WHERE id=?", (rid,))["status"] in ("cancelled", "interrupted")
    assert db.one("SELECT COUNT(*) n FROM runs")["n"] == 1        # history kept
    # re-enrol the same host record with a token bound to it
    b = enroll(authed, host_id=a.host_id)
    assert b.host_id == a.host_id and b.id != a.id and b.poll().status_code == 200


def test_rotation_is_delivered_signed_and_promoted_on_use(authed, bundle):
    a = enroll(authed)
    assert authed.post(f"/api/hosts/{a.host_id}/rotate").status_code == 200
    rot = a.poll().json()["rotate"]
    assert rot and rot["generation"] == 2
    old = a.secret
    assert a.post("/poll", {"status": "idle"}, secret=rot["secret"]).status_code == 200   # first use promotes it
    assert a.post("/poll", {"status": "idle"}, secret=old).json()["code"] == "bad_signature"
    assert db.one("SELECT cred_gen, cred_pending FROM hosts WHERE id=?", (a.host_id,)) == {"cred_gen": 2, "cred_pending": None}


def test_no_secret_material_in_database(authed, bundle):
    a = enroll(authed)
    dump = json.dumps([dict(r) for r in db.query("SELECT * FROM hosts")])
    assert a.secret not in dump


def test_malformed_and_hostile_results_rejected(authed, bundle):
    a = enroll(authed)
    queue(authed, [a.host_id], overrides={"tests": ["cpu.int_single"]})
    job = a.take()
    bad = [
        [{"test_id": "evil; rm -rf /", "status": "done", "metrics": []}],
        [{"test_id": "cpu.int_single", "status": "done", "metrics": [{"key": "eps", "value": "NaN"}]}],
        [{"test_id": "cpu.int_single", "status": "done", "metrics": [{"key": "<script>", "value": 1}]}],
        [{"test_id": "cpu.int_single", "status": "pwned", "metrics": []}],
        [{"test_id": "cpu.int_single", "status": "done", "metrics": [{"key": "k", "value": 1}] * 100}],
    ]
    for tests in bad:
        r = a.result(job, tests=tests)
        assert r.status_code in (400, 413, 422), (tests, r.text)
    assert a.result(job, status="exploded").status_code == 422
    huge = {"lease": job["lease"], "status": "done", "tests": [], "env": {"x": "y" * (600 * 1024)}}
    assert a.post(f"/jobs/{job['run_id']}/result", huge).status_code == 413
    assert a.post(f"/jobs/{job['run_id']}/result", None, raw=b"[1,2]").status_code == 400
    # nothing stored by the rejected attempts
    assert db.one("SELECT status FROM runs WHERE id=?", (job["run_id"],))["status"] == "dispatched"


def test_agent_cannot_touch_another_hosts_run(authed, bundle):
    a = enroll(authed, name="a")
    b = enroll(authed, name="b")
    queue(authed, [a.host_id], overrides={"tests": ["cpu.int_single"]})
    job = a.take()
    assert b.result(job).status_code == 404
    assert b.progress(job).status_code == 404


def test_inventory_updates_record_configuration_changes(authed, bundle):
    a = enroll(authed)
    inv = fake_inventory()
    inv["fingerprint"]["kernel"] = "6.13"
    assert a.post("/inventory", {"inventory": inv}).status_code == 200
    h = authed.get(f"/api/hosts/{a.host_id}").json()
    kinds = [c["diff"] for c in h["changes"]]
    assert any(d.get("kernel", {}).get("to") == "6.13" for d in kinds)


def test_bundle_and_installer_served_only_when_built(client, env):
    assert client.get("/agent/install.sh").status_code == 503


def test_installer_is_templated_with_checksum(client, bundle):
    r = client.get("/agent/install.sh")
    assert r.status_code == 200 and "0" * 64 in r.text and "@@" not in r.text.split("case \"$BUNDLE_SHA256\"")[0]
    assert client.get("/agent/bundle/rizobench-agent-2.0.0-test.tar.gz").status_code == 200
    assert client.get("/agent/bundle/..%2Fmanifest.json").status_code == 404
    assert client.get("/agent/bundle/other.tar.gz").status_code == 404


def test_cli_enroll_command_is_single_use_and_audited(env, bundle, capsys):
    from benchlab import cli
    assert cli.main(["enroll-command", "--name", "cli-host", "--class", "vm", "--system-trust"]) == 0
    out = capsys.readouterr().out
    assert "--token-file" in out and "--class vm" in out
    row = db.one("SELECT name, created_by, created, expires FROM enroll_tokens")
    assert row["name"] == "cli-host" and row["created_by"].startswith("cli:")
    from benchlab import config
    assert row["expires"] - row["created"] == config.TOKEN_DEFAULT_MIN * 60     # BENCHLAB_TOKEN_MINUTES, as documented
    assert db.one("SELECT action FROM audit WHERE action='token.create'")


def test_cli_run_refuses_an_ambiguous_host_name(env, capsys):
    """A machine re-enrolled under the same name leaves two hosts; the CLI must not pick one (possibly offline)."""
    from benchlab import cli
    a = db.execute("INSERT INTO hosts(name,display_name,kind,created) VALUES('dup','dup','agent',0)")
    b = db.execute("INSERT INTO hosts(name,display_name,kind,created) VALUES('dup-2','dup','agent',0)")
    assert cli.main(["run", "--host", "dup", "--profile", "quick"]) == 1
    err = capsys.readouterr().err
    assert "2 hosts are named dup" in err and f"#{a}" in err and f"#{b}" in err
    assert db.one("SELECT COUNT(*) n FROM runs")["n"] == 0
