"""Real agent process ↔ real central server over verified TLS, running genuine benchmarks (Linux only; needs a real, non-tmpfs disk).

Covers: enrolment with a private CA, end-to-end execution, cancellation, agent crash recovery, network loss (local stop
after the grace period), local policy refusal of a request that bypassed server validation, and revocation.
"""
import json
import os
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

from tests.conftest import PW, procs_with_cwd_under, wait_for

ROOT = Path(__file__).resolve().parent.parent
pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux") or not shutil.which("sysbench"),
                                reason="needs Linux with sysbench/fio/stress-ng")


def _openssl(*a, cwd):
    subprocess.run(["openssl", *a], cwd=cwd, check=True, capture_output=True)


@pytest.fixture(scope="module")
def pki(tmp_path_factory):
    d = tmp_path_factory.mktemp("pki")
    _openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-keyout", "ca.key", "-out", "ca.pem",
             "-days", "2", "-subj", "/CN=BenchLab Test CA", "-addext", "basicConstraints=critical,CA:TRUE",
             "-addext", "keyUsage=critical,keyCertSign,cRLSign", cwd=d)
    _openssl("req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-keyout", "srv.key", "-out", "srv.csr",
             "-subj", "/CN=localhost", cwd=d)
    (d / "ext.cnf").write_text("subjectAltName=DNS:localhost,IP:127.0.0.1\nbasicConstraints=critical,CA:FALSE\n"
                               "keyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\nauthorityKeyIdentifier=keyid\n"
                               "subjectKeyIdentifier=hash\n")
    _openssl("x509", "-req", "-in", "srv.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial", "-out", "srv.pem",
             "-days", "2", "-extfile", "ext.cnf", cwd=d)
    # A second, unrelated CA: the agent must refuse a server it cannot verify.
    _openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-keyout", "other.key",
             "-out", "other.pem", "-days", "2", "-subj", "/CN=Other CA", "-addext", "basicConstraints=critical,CA:TRUE", cwd=d)
    return d


@pytest.fixture(scope="module")
def native_bin(tmp_path_factory):
    d = tmp_path_factory.mktemp("bin")
    for n in ("memlat", "membw", "cpubench"):   # as the Linux bundle ships them
        subprocess.run(["gcc", "-O2", "-march=x86-64-v2", "-ffp-contract=off", "-pthread", "-o", str(d / n),
                        str(ROOT / "benchcore" / "native" / f"{n}.c"), "-lm"], check=True)
    subprocess.run(["gcc", "-O2", "-o", str(d / "gpubench"), str(ROOT / "benchcore" / "native" / "gpubench.c"), "-lm", "-ldl"], check=True)
    return d


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class LiveServer:
    def __init__(self, pki, port):
        self.pki, self.port, self.server, self.thread = pki, port, None, None

    def start(self):
        import uvicorn
        from benchlab.app import app
        cfg = uvicorn.Config(app, host="127.0.0.1", port=self.port, ssl_keyfile=str(self.pki / "srv.key"),
                             ssl_certfile=str(self.pki / "srv.pem"), log_level="warning", timeout_graceful_shutdown=1)
        self.server = uvicorn.Server(cfg)
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        wait_for(lambda: self.server.started, 15, 0.05)

    def stop(self):
        self.server.should_exit = True
        self.thread.join(15)


@pytest.fixture
def live(env, bundle, pki, native_bin, tmp_path, monkeypatch):
    from benchlab import auth, config
    monkeypatch.setattr(config, "LEASE_S", 10)
    monkeypatch.setattr(config, "LEASE_GRACE_S", 8)
    monkeypatch.setattr(config, "DISPATCH_ACK_S", 20)
    auth.create_user("tester", PW)
    port = _free_port()
    url = f"https://127.0.0.1:{port}"
    monkeypatch.setattr(config, "PUBLIC_URL", url)
    monkeypatch.setattr(config, "AGENT_CA_FILE", str(pki / "ca.pem"))
    srv = LiveServer(pki, port)
    srv.start()
    admin = httpx.Client(base_url=url, verify=ssl.create_default_context(cafile=str(pki / "ca.pem")), headers={"X-Requested-With": "benchlab"}, timeout=30)
    assert admin.post("/api/auth/login", json={"username": "tester", "password": PW}).status_code == 200

    etc, st, priv, scratch = (tmp_path / x for x in ("etc", "state", "priv", "scratch"))
    for d in (etc, st, priv, scratch):
        d.mkdir()
    from rizobench_agent.policy import render_default
    pol = render_default("vm", str(scratch))
    for k, v in (("max_load_per_cpu", "50"), ("min_free_mem_pct", "1"), ("min_free_mem_mb", "256"), ("min_free_scratch_gb", "2")):
        pol = "\n".join(f"{k} = {v}" if line.startswith(f"{k} =") else line for line in pol.splitlines())
    (etc / "policy.conf").write_text(pol + "\n")
    shutil.copy(pki / "ca.pem", etc / "ca.pem")
    agent_env = dict(os.environ, RIZOBENCH_ETC=str(etc), RIZOBENCH_STATE=str(st), RIZOBENCH_PRIV=str(priv),
                     RIZOBENCH_BIN=str(native_bin), PYTHONPATH=str(ROOT))

    class L:
        pass
    L.server, L.admin, L.url, L.env, L.etc, L.state, L.scratch, L.pki = srv, admin, url, agent_env, etc, st, scratch, pki
    L.procs = []

    def agent_cmd(*a, **kw):
        return subprocess.run([sys.executable, "-m", "rizobench_agent", *a], env=agent_env, cwd=str(ROOT),
                              capture_output=True, text=True, timeout=120, **kw)

    def start_agent():
        log = open(tmp_path / f"agent-{len(L.procs)}.log", "w")
        p = subprocess.Popen([sys.executable, "-m", "rizobench_agent", "run"], env=agent_env, cwd=str(ROOT),
                             stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        L.procs.append(p)
        return p

    def enroll_agent(**tok):
        r = admin.post("/api/enroll-tokens", json={"name": "itest", "classification": "vm"} | tok).json()
        assert "BEGIN CERTIFICATE" in r["command"], r
        import re
        token = re.search(r"printf %s ([A-Za-z0-9_\-]+) >", r["command"]).group(1)
        (tmp_path / "tok").write_text(token)
        res = agent_cmd("enroll", "--server", url, "--ca", str(etc / "ca.pem"), "--token-file", str(tmp_path / "tok"))
        assert res.returncode == 0, res.stderr
        return json.loads((st / "credential.json").read_text())["host_id"]

    def run(rid):
        return L.admin.get(f"/api/runs/{rid}").json()

    def queue(hid, cfg, **kw):
        # Hosted CI runners have two logical CPUs, where max_threads=2 occupies the whole host: confirm it, as a user would.
        r = L.admin.post("/api/runs", json={"profile": "quick", "host_ids": [hid], "overrides": cfg, "confirm_saturation": True} | kw)
        assert r.status_code == 200, r.text
        return r.json()["id"]

    L.agent_cmd, L.start_agent, L.enroll_agent, L.run, L.queue = agent_cmd, start_agent, enroll_agent, run, queue
    yield L
    for p in L.procs:
        if p.poll() is None:
            p.send_signal(signal.SIGTERM)
            try:
                p.wait(20)
            except subprocess.TimeoutExpired:
                os.killpg(p.pid, signal.SIGKILL)
    L.admin.close()
    if srv.server and not srv.server.should_exit:
        srv.stop()
    for pid in procs_with_cwd_under(scratch):
        os.kill(pid, signal.SIGKILL)


def _terminal(L, rid, timeout):
    return wait_for(lambda: (r := L.run(rid))["status"] in ("done", "partial", "failed", "cancelled", "interrupted", "timeout",
                                                           "unavailable") and r, timeout, 0.5)


def test_tls_is_verified_against_the_private_ca(live, tmp_path):
    (tmp_path / "tok2").write_text("z" * 43)
    r = live.agent_cmd("enroll", "--server", live.url, "--ca", str(live.pki / "other.pem"), "--token-file", str(tmp_path / "tok2"))
    assert r.returncode == 5 and "certificate" in (r.stderr + r.stdout).lower()


def test_end_to_end_real_benchmarks(live):
    hid = live.enroll_agent()
    live.start_agent()
    wait_for(lambda: live.admin.get(f"/api/hosts/{hid}").json()["state"] == "idle", 30)
    cfg = {"duration": 1, "storage_mb": 64, "mem_mb": 32, "max_threads": 2,
           "tests": ["cpu.int_single", "cpu.int_multi", "cpu.scaling", "mem.seq", "mem.stream", "mem.latency", "sto.seq"]}
    rid = live.queue(hid, cfg)
    r = _terminal(live, rid, 240)
    assert r["status"] == "done", json.dumps([(t["test_id"], t["status"], t["error"]) for t in r["tests"]])
    by = {t["test_id"]: t for t in r["tests"]}
    assert all(t["metrics"] for t in r["tests"])
    eps = next(m["value"] for m in by["cpu.int_single"]["metrics"] if m["key"] == "eps")
    assert eps > 50
    triad = next(m["value"] for m in by["mem.stream"]["metrics"] if m["key"] == "triad_mbs")
    assert triad > 500
    assert by["mem.stream"]["workload_v"] == 2 and by["mem.stream"]["params"]["pinned"] is True
    assert by["mem.stream"]["params"]["array_mib"] >= 256, "methodology 2 never uses a working set below the floor"
    assert by["sto.seq"]["params"]["filesystem"] in ("ext4", "xfs", "btrfs", "zfs", "ext2/ext3") and by["sto.seq"]["params"]["scratch"] == "default"
    assert any("cache" in n.lower() for n in by["mem.seq"]["notes"])
    assert r["snapshot"]["summary"]["threads"] == os.cpu_count() and r["snapshot"]["tool_versions"]["sysbench"]
    assert not list(live.scratch.glob("rizobench-job-*")), "scratch files must be removed"
    assert procs_with_cwd_under(live.scratch) == []
    h = live.admin.get(f"/api/hosts/{hid}").json()
    from rizobench_agent import AGENT_VERSION
    assert h["agent_version"] == AGENT_VERSION and h["summary"]["threads"] == os.cpu_count()


def test_gpu_tests_through_the_real_agent_run_or_are_skipped_with_the_reason(live):
    """The agent reports its GPU inventory, and a GPU job on a machine with no usable GPU ends as skipped tests with the
    helper's reason, never as a failure or an invented number. (On a machine with a GPU and OpenCL it runs for real.)"""
    pol = live.etc / "policy.conf"
    pol.write_text(pol.read_text().replace("allowed_categories = cpu,memory,storage", "allowed_categories = cpu,memory,storage,gpu"))
    hid = live.enroll_agent()
    live.start_agent()
    wait_for(lambda: live.admin.get(f"/api/hosts/{hid}").json()["state"] == "idle", 30)
    h = live.admin.get(f"/api/hosts/{hid}").json()
    sec = [s for s in h["inventory"]["sections"] if s["title"] == "GPU"]
    assert len(sec) == 1 and "gpu" in h["limits"]["categories"] and "gpu_compute" in h["summary"]
    devices = sec[0]["raw"]["compute"]["devices"]
    if not h["summary"]["gpu_compute"]:
        assert h["limits"]["unavailable"]["gpu.compute"].startswith("no GPU compute device on this host")
        r = live.admin.post("/api/runs", json={"profile": "gpu-compute", "host_ids": [hid]})
        assert r.status_code == 422 and "no GPU compute device" in r.text
    if not devices:
        return
    # any listed device (here usually a software one) can be chosen by index, and the result says what it was
    r = live.admin.post("/api/runs", json={"profile": "gpu-compute", "host_ids": [hid],
                                           "overrides": {"duration": 1, "gpu_device": devices[0]["index"], "tests": ["gpu.compute"]}})
    if r.status_code == 200:
        run = _terminal(live, r.json()["id"], 120)
        t = run["tests"][0]
        assert t["status"] in ("done", "skipped"), t
        assert t["status"] == "skipped" or t["params"]["device"] == devices[0]["name"]


def test_cancel_kills_benchmark_processes(live):
    hid = live.enroll_agent()
    live.start_agent()
    rid = live.queue(hid, {"duration": 30, "max_threads": 2, "tests": ["cpu.int_multi", "cpu.float"]})
    wait_for(lambda: live.run(rid)["status"] == "running" and procs_with_cwd_under(live.scratch), 60, 0.5)
    assert live.admin.post(f"/api/runs/{rid}/cancel").json()["status"] == "cancelling"
    r = _terminal(live, rid, 30)
    assert r["status"] == "cancelled"
    wait_for(lambda: procs_with_cwd_under(live.scratch) == [], 10)
    assert not list(live.scratch.glob("rizobench-job-*"))


def test_agent_crash_is_recovered_without_rerun(live):
    hid = live.enroll_agent()
    p = live.start_agent()
    rid = live.queue(hid, {"duration": 30, "max_threads": 2, "tests": ["cpu.int_multi", "cpu.float"]})
    wait_for(lambda: live.run(rid)["status"] == "running" and procs_with_cwd_under(live.scratch), 60, 0.5)
    os.kill(p.pid, signal.SIGKILL)          # agent dies; benchmark children are orphaned in their own process groups
    p.wait(10)
    assert procs_with_cwd_under(live.scratch), "precondition: orphans exist"
    live.start_agent()
    r = _terminal(live, rid, 60)
    assert r["status"] == "interrupted"
    wait_for(lambda: procs_with_cwd_under(live.scratch) == [], 15)
    assert not list(live.scratch.glob("rizobench-job-*"))
    time.sleep(3)
    runs = live.admin.get(f"/api/runs?host_id={hid}").json()
    assert len(runs) == 1, "interrupted work is never re-run automatically"


def test_network_loss_stops_job_locally(live):
    hid = live.enroll_agent()
    live.start_agent()
    rid = live.queue(hid, {"duration": 60, "max_threads": 2, "tests": ["cpu.int_multi", "cpu.float"]})
    wait_for(lambda: live.run(rid)["status"] == "running" and procs_with_cwd_under(live.scratch), 60, 0.5)
    live.admin.close()
    live.server.stop()
    t0 = time.time()
    wait_for(lambda: procs_with_cwd_under(live.scratch) == [], 40, 0.5)   # grace 8 s + progress interval
    assert time.time() - t0 < 35
    live.server.start()
    admin = httpx.Client(base_url=live.url, verify=ssl.create_default_context(cafile=str(live.pki / "ca.pem")), headers={"X-Requested-With": "benchlab"})
    admin.post("/api/auth/login", json={"username": "tester", "password": PW})
    live.admin = admin
    r = _terminal(live, rid, 60)
    assert r["status"] == "interrupted"
    assert "contact" in (r["error"] or "").lower() or "lease" in (r["error"] or "").lower()


def test_local_policy_refuses_what_server_validation_was_bypassed_for(live):
    """Simulate a compromised or buggy server inserting a job directly: the agent's local policy still refuses it."""
    from benchlab import db, scheduler
    hid = live.enroll_agent()
    live.start_agent()
    wait_for(lambda: live.admin.get(f"/api/hosts/{hid}").json()["state"] == "idle", 30)
    cfg = {"duration": 1, "storage_mb": 64, "mem_mb": 16, "stream_mb": 0, "scratch": "default", "max_threads": 4096,
           "tests": ["cpu.int_multi"]}
    rid = db.execute("INSERT INTO runs(host_id,profile,status,config,created,source,timeout_s) VALUES(?,?,?,?,?,?,?)",
                     (hid, "evil", "queued", json.dumps(cfg), time.time(), "agent", 60))
    db.execute("INSERT INTO run_tests(run_id,test_id,seq,status) VALUES(?,?,0,'queued')", (rid, "cpu.int_multi"))
    scheduler.bump()
    r = _terminal(live, rid, 60)
    assert r["status"] == "failed" and "local safety policy" in r["error"]
    assert procs_with_cwd_under(live.scratch) == []


def test_revocation_stops_the_agent(live):
    hid = live.enroll_agent()
    p = live.start_agent()
    wait_for(lambda: live.admin.get(f"/api/hosts/{hid}").json()["state"] == "idle", 30)
    assert live.admin.post(f"/api/hosts/{hid}/revoke").status_code == 200
    assert p.wait(60) == 3
    s = json.loads(live.agent_cmd("status").stdout)
    assert s["revoked_at"]
