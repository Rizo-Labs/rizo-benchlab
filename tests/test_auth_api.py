import json

import pytest

from benchlab import auth, db
from tests.conftest import PW


def test_unauthenticated_rejected(client):
    for path in ("/api/runs", "/api/inventory", "/api/profiles", "/api/candidates", "/api/dashboard"):
        assert client.get(path).status_code == 401
    assert client.get("/api/health").status_code == 200


def test_login_logout_me(client):
    assert client.post("/api/auth/login", json={"username": "tester", "password": "wrong"}).status_code == 401
    assert client.post("/api/auth/login", json={"username": "nobody", "password": PW}).status_code == 401
    r = client.post("/api/auth/login", json={"username": "tester", "password": PW})
    assert r.status_code == 200 and "httponly" in r.headers["set-cookie"].lower() and "samesite=strict" in r.headers["set-cookie"].lower()
    assert client.get("/api/auth/me").json()["username"] == "tester"
    client.post("/api/auth/logout")
    assert client.get("/api/auth/me").status_code == 401


def test_passwords_hashed_and_sessions_hashed(authed):
    row = db.one("SELECT pw_hash FROM users")
    assert row["pw_hash"].startswith("$argon2id$") and PW not in row["pw_hash"]
    tok = authed.cookies.get("bl_session")
    assert db.one("SELECT 1 FROM sessions WHERE token_hash=?", (tok,)) is None  # only the hash is stored
    assert db.one("SELECT 1 FROM sessions WHERE token_hash=?", (auth.hash_token(tok),))


def test_csrf_header_required_for_mutations(authed):
    r = authed.post("/api/runs", json={"profile": "quick"}, headers={"X-Requested-With": ""})
    assert r.status_code == 403


def test_expired_session_rejected(authed):
    db.execute("UPDATE sessions SET expires=1")
    assert authed.get("/api/auth/me").status_code == 401


def test_brute_force_rate_limit(client):
    auth._fails.clear()
    codes = [client.post("/api/auth/login", json={"username": "tester", "password": "bad"}).status_code for _ in range(10)]
    assert codes[:8] == [401] * 8 and codes[8:] == [429, 429]
    auth._fails.clear()


def test_network_allowlist(env):
    from fastapi.testclient import TestClient
    from benchlab.app import app
    with TestClient(app, client=("8.8.8.8", 1)) as c:
        assert c.get("/api/health").status_code == 403
    with TestClient(app, client=("172.20.40.7", 1)) as c:
        assert c.get("/api/health").status_code == 200


def test_password_change_and_policy(authed):
    assert authed.post("/api/auth/password", json={"current": "nope", "new": "x" * 14}).status_code == 403
    assert authed.post("/api/auth/password", json={"current": PW, "new": "short"}).status_code == 422
    assert authed.post("/api/auth/password", json={"current": PW, "new": "a-much-better-passphrase"}).status_code == 200
    authed.post("/api/auth/logout")
    assert authed.post("/api/auth/login", json={"username": "tester", "password": PW}).status_code == 401


def test_security_headers(client):
    h = client.get("/api/health").headers
    assert h["x-frame-options"] == "DENY" and "default-src 'self'" in h["content-security-policy"]


def test_proxy_forwarded_for_only_from_trusted_proxy(env, monkeypatch):
    from fastapi.testclient import TestClient
    from benchlab import config
    from benchlab.app import app
    monkeypatch.setattr(config, "TRUSTED_PROXIES", ["172.20.80.75"])
    with TestClient(app, client=("172.20.80.75", 1)) as c:
        assert c.get("/api/health", headers={"X-Forwarded-For": "8.8.8.8"}).status_code == 403
        assert c.get("/api/health", headers={"X-Forwarded-For": "172.20.40.197"}).status_code == 200
    with TestClient(app, client=("172.20.40.9", 1)) as c:   # untrusted peer: its header is ignored
        assert c.get("/api/health", headers={"X-Forwarded-For": "8.8.8.8"}).status_code == 200


def test_login_rate_limit_keys_on_real_client(env, monkeypatch):
    from fastapi.testclient import TestClient
    from benchlab import config
    from benchlab.app import app
    auth.create_user("tester", PW)
    monkeypatch.setattr(config, "TRUSTED_PROXIES", ["172.20.80.75"])
    with TestClient(app, client=("172.20.80.75", 1)) as c:
        for _ in range(8):
            c.post("/api/auth/login", json={"username": "tester", "password": "bad"}, headers={"X-Forwarded-For": "172.20.40.50"})
        assert c.post("/api/auth/login", json={"username": "tester", "password": PW}, headers={"X-Forwarded-For": "172.20.40.50"}).status_code == 429
        assert c.post("/api/auth/login", json={"username": "tester", "password": PW}, headers={"X-Forwarded-For": "172.20.40.51"}).status_code == 200


def test_healthz_for_reverse_proxy(client):
    r = client.get("/healthz")
    assert r.status_code == 200 and r.text == "ok"


def test_catalogue_profiles(authed):
    cat = authed.get("/api/benchmarks").json()
    assert len(cat["tests"]) == 28 and {t["category"] for t in cat["tests"]} == {"cpu", "memory", "storage", "gpu"}
    mem = {t["id"]: t for t in cat["tests"]}
    assert "cache" in mem["mem.seq"]["description"].lower() and "dram" in mem["mem.stream"]["title"].lower()
    ps = authed.get("/api/profiles").json()
    assert {"quick", "standard", "thorough", "macos-bounded"} <= {p["name"] for p in ps}


def test_profile_crud_and_builtin_protection(authed):
    cfg = {"duration": 2, "storage_mb": 64, "mem_mb": 32, "tests": ["cpu.int_single"]}
    assert authed.put("/api/profiles", json={"name": "mine", "config": cfg}).status_code == 200
    assert authed.put("/api/profiles", json={"name": "quick", "config": cfg}).status_code == 409
    assert authed.put("/api/profiles", json={"name": "bad", "config": {**cfg, "duration": 999}}).status_code == 422
    assert authed.delete("/api/profiles/quick").status_code == 409
    assert authed.delete("/api/profiles/mine").status_code == 200


def test_run_creation_validation(authed, bundle):
    from tests.conftest import enroll
    a = enroll(authed)
    h = [a.host_id]
    assert authed.post("/api/runs", json={"profile": "nope", "host_ids": h}).status_code == 404
    assert authed.post("/api/runs", json={"profile": "quick"}).status_code == 422          # no target host
    assert authed.post("/api/runs", json={"profile": "quick", "host_ids": h, "overrides": {"duration": 9999}}).status_code == 422
    assert authed.post("/api/runs", json={"profile": "quick", "host_ids": h, "overrides": {"tests": ["; rm -rf /"]}}).status_code == 422
    assert authed.post("/api/runs", json={"profile": "quick", "host_ids": h, "overrides": {"command": "id"}}).status_code == 422


def test_candidates_never_invent_scores(authed):
    r = authed.post("/api/candidates", json={"name": "R740", "price_gbp": 650, "watts": 180, "watts_kind": "estimated"}).json()
    ev = r["evaluation"]
    assert ev["score"] is None and ev["perf_per_gbp"] is None and ev["perf_per_watt"] is None
    assert ev["annual_cost_gbp"] > 0 and ev["power_basis"] == "estimated"
    assert authed.post("/api/candidates", json={"name": "x", "price_gbp": 1, "run_id": 999}).status_code == 422
    assert authed.post("/api/candidates", json={"name": "x", "price_gbp": -5}).status_code == 422
    assert authed.put("/api/settings", json={"kwh_price": 0.5, "hours_per_year": 4000}).status_code == 200
    c = authed.get("/api/candidates").json()
    assert c["candidates"][0]["evaluation"]["annual_kwh"] == pytest.approx(180 / 1000 * 4000)


def test_head_probes_and_backup_permissions(client, env):
    assert client.head("/healthz").status_code == 200 and client.head("/").status_code == 200
    from benchlab import config, db
    p = config.BACKUP_DIR / "t.db"
    db.backup_to(p)
    assert (p.stat().st_mode & 0o777) == 0o600
