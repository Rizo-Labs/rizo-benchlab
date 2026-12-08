import json
import os
import re
import shutil
import time
import uuid
from pathlib import Path

import pytest

from benchcore import protocol

TEST_ROOT = Path(os.environ.get("BENCHLAB_TEST_ROOT", str(Path.home() / "benchlab-data" / "test")))  # real disk, not tmpfs
PW = "correct-horse-battery-staple"


@pytest.fixture
def env(monkeypatch):
    """Isolated data dir + database for each test."""
    from benchlab import agents, app as A, auth, config, db
    d = TEST_ROOT / uuid.uuid4().hex[:10]
    d.mkdir(parents=True)
    for k, v in {"DATA_DIR": d, "DB_PATH": d / "benchlab.db", "HANDOVER_FILE": d / "handover.txt", "BACKUP_DIR": d / "backups",
                 "SECRETS_DIR": d / "secrets", "BUNDLE_DIR": d / "bundle"}.items():
        monkeypatch.setattr(config, k, v)
    monkeypatch.setattr(config, "PUBLIC_URL", "https://bench.test")
    db.init()
    A.seed_profiles()
    agents._enroll_hits.clear()
    auth._fails.clear()
    yield d
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def bundle(env):
    """A minimal manifest so enrolment tokens can be issued (the real bundle is built by scripts/build-agent-bundle.sh)."""
    from benchlab import config, hosts
    config.BUNDLE_DIR.mkdir(parents=True, exist_ok=True)
    (config.BUNDLE_DIR / "rizobench-agent-2.0.0-test.tar.gz").write_bytes(b"x")
    (config.BUNDLE_DIR / "manifest.json").write_text(json.dumps({"version": "2.0.0", "file": "rizobench-agent-2.0.0-test.tar.gz",
                                                                 "sha256": "0" * 64}))
    (config.BUNDLE_DIR / "rizobench-agent-win64-2.0.0-test.zip").write_bytes(b"PK")
    (config.BUNDLE_DIR / "manifest-win64.json").write_text(json.dumps({"version": "2.0.0", "file": "rizobench-agent-win64-2.0.0-test.zip",
                                                                       "sha256": "1" * 64, "commit": "test", "platform": "windows"}))
    hosts._manifest.clear()
    return config.BUNDLE_DIR


@pytest.fixture
def client(env):
    from fastapi.testclient import TestClient
    from benchlab import auth
    from benchlab.app import app
    auth.create_user("tester", PW)
    with TestClient(app, client=("127.0.0.1", 50000), headers={"X-Requested-With": "benchlab"}) as c:
        yield c


@pytest.fixture
def authed(client):
    r = client.post("/api/auth/login", json={"username": "tester", "password": PW})
    assert r.status_code == 200
    return client


def fake_inventory(threads=8, name="test", ram_kib=16 * 1048576, virt="kvm", platform=None):
    summary = {"cpu": "Test CPU", "threads": threads, "usable_cpus": threads, "physical_cores": threads // 2, "sockets": 1,
               "ram_kib": ram_kib, "numa_nodes": 1, "virt": virt, "container": None, "os": "Debian 13", "kernel": "6.12", "llc": "16 MiB"}
    if platform:
        summary["platform"] = platform
    return {"sections": [{"title": t, "facts": [], "raw": {}} for t in ("System", "CPU", "Memory", "Storage", "Power & temperature")],
            "summary": summary, "facts": {"logical_cpus": threads},
            "fingerprint": {"cpu": "Test CPU", "threads": threads, "ram_kib": ram_kib, "kernel": "6.12", "hostname": name}}


class FakeAgent:
    """Speaks the real signed agent protocol through a TestClient (unit level; tests/test_agent_integration.py runs the
    real agent process over TLS)."""

    def __init__(self, c, agent_id, secret, host_id):
        self.c, self.id, self.secret, self.host_id = c, agent_id, secret, host_id

    def post(self, path, payload, secret=None, ts=None, nonce=None, raw=None, sign_path=None):
        body = raw if raw is not None else json.dumps(payload).encode()
        full = "/api/agent/v1" + path
        hdr = protocol.header(self.id, secret or self.secret, "POST", sign_path or full, body, ts=ts, nonce=nonce)
        return self.c.post(full, content=body, headers={"Authorization": hdr, "Content-Type": "application/json"})

    def poll(self, **kw):
        return self.post("/poll", {"status": "idle", "agent_version": "2.0.0", "wait": 0, **kw})

    def take(self):
        r = self.poll()
        assert r.status_code == 200, r.text
        return r.json().get("job")

    def progress(self, job, tests=(), step=""):
        return self.post(f"/jobs/{job['run_id']}/progress", {"lease": job["lease"], "tests": list(tests), "current_step": step})

    def result(self, job, status="done", tests=None, lease=None, **extra):
        cfg = job["config"]
        if tests is None:
            tests = [{"test_id": t, "status": "done", "started": time.time() - 2, "finished": time.time(),
                      "metrics": [{"key": "eps", "label": "Events/s", "value": 1000.0, "unit": "events/s", "hib": True}]}
                     for t in cfg["tests"]]
        return self.post(f"/jobs/{job['run_id']}/result", {"lease": lease or job["lease"], "status": status, "tests": tests,
                                                          "env": {"agent_version": "2.0.0"},
                                                          "snapshot": {"summary": {"cpu": "Test CPU"}}, **extra})


def issue_token(c, **kw):
    body = {"name": "agent1", "classification": "vm", "system_trust": True} | kw
    r = c.post("/api/enroll-tokens", json=body)
    assert r.status_code == 200, r.text
    return re.search(r"printf %s ([A-Za-z0-9_\-]+) >", r.json()["command"]).group(1), r.json()


def enroll(c, name="agent1", classification="vm", parent_id=None, threads=8, group="", host_id=None, policy=None, **polkw):
    """Issue a token via the admin API and enrol with it. Returns a FakeAgent."""
    tok, _ = issue_token(c, name=name, classification=classification, parent_id=parent_id, group=group, host_id=host_id)
    pol = policy or ({"classification": classification, "production": classification == "physical", "max_workers": threads,
                      "allow_saturation": classification != "physical", "allowed_categories": ["cpu", "memory", "storage"],
                      "max_storage_mb": 2048, "max_mem_mb": 4096, "max_job_seconds": 3600, "scratch": {"default": "/var/lib/x"}}
                     | polkw)
    e = c.post("/api/agent/v1/enroll", json={"token": tok, "agent_version": "2.0.0", "protocol": 1, "hostname": name,
                                             "inventory": fake_inventory(threads, name), "policy": pol, "machine_hash": "m" + name})
    assert e.status_code == 200, e.text
    j = e.json()
    a = FakeAgent(c, j["agent_id"], j["secret"], j["host_id"])
    assert a.poll().status_code == 200   # first heartbeat: host is online
    return a


def queue(c, host_ids, profile="quick", **kw):
    body = {"profile": profile, "host_ids": host_ids} | kw
    r = c.post("/api/runs", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def wait_for(fn, timeout=60, interval=0.25):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(interval)
    raise AssertionError("timed out waiting for condition")


def procs_with_cwd_under(path):
    """PIDs of live processes whose cwd is inside path (i.e. benchmark children)."""
    out = []
    for p in Path("/proc").iterdir():
        if p.name.isdigit():
            try:
                cwd = os.readlink(p / "cwd")
            except OSError:
                continue
            if cwd.startswith(str(path)):
                out.append(int(p.name))
    return out
