import json
import re
import subprocess

from benchlab import analysis, config, memassess
from benchcore import darwin
from rizobench_agent.executor import JobRunner
from rizobench_agent.policy import Policy

from .conftest import fake_inventory


def test_macos_install_enrol_and_platform_scheduler(authed, env, monkeypatch):
    ca = env / "ca.pem"
    ca.write_text("-----BEGIN CERTIFICATE-----\nfixture\n-----END CERTIFICATE-----\n")
    monkeypatch.setattr(config, "AGENT_CA_FILE", str(ca))
    mac = config.BUNDLE_DIR / "macos"
    mac.mkdir(parents=True)
    filename = "rizobench-agent-macos-arm64-2.2.0-123456789abc.tar.gz"
    (mac / filename).write_bytes(b"test")
    (mac / "manifest.json").write_text(json.dumps(
        {"platform": "macos-arm64", "version": "2.2.0", "file": filename, "sha256": "0" * 64}))
    r = authed.post("/api/enroll-tokens", json={"platform": "macos", "classification": "standalone"})
    assert r.status_code == 200, r.text
    command = r.json()["command"]
    token = re.search(r"macos\.[A-Za-z0-9_-]{43}", command)[0]
    assert token not in command.splitlines()[0]
    assert "ca-file" in command and "token-file" in command and "/agent/macos/install.sh" in command
    subprocess.run(["bash", "-n"], input=command, text=True, check=True)
    assert authed.get("/agent/macos/manifest.json").json()["file"] == filename
    installer = authed.get("/agent/macos/install.sh")
    assert installer.status_code == 200 and f'BUNDLE_SHA256="{"0" * 64}"' in installer.text
    assert "verified_anchor" in command and "verified_anchor" in installer.text
    assert "@@MACOS_FETCH_RUBY@@" not in installer.text
    subprocess.run(["bash", "-n"], input=installer.text, text=True, check=True)
    assert authed.get(f"/agent/macos/bundles/{filename}").content == b"test"
    assert authed.get("/agent/macos/bundles/other.tar.gz").status_code == 404

    inv = fake_inventory(10, virt="bare metal")
    payload = {"token": token, "hostname": "test-mac", "inventory": inv, "agent_version": "2.2.0", "protocol": 1,
               "policy": {"max_workers": 2, "allow_saturation": False, "max_storage_mb": 256}}
    assert authed.post("/api/agent/v1/enroll", json=payload).status_code == 401
    inv["summary"].update(platform="macos", cpu="Apple M4", page_bytes=16384)
    response = authed.post("/api/agent/v1/enroll", json=payload)
    assert response.status_code == 200
    host_id = response.json()["host_id"]
    assert authed.post("/api/agent/v1/enroll", json=payload).status_code == 401
    host = authed.get(f"/api/hosts/{host_id}").json()
    assert host["platform"] == "macos" and host["agent_current"] == "2.2.0"
    assert "mac.cpu.native" in host["limits"]["tests"] and "cpu.int_single" not in host["limits"]["tests"]
    opts = {"host_ids": [host_id], "config": {"max_threads": 2, "tests": ["mac.cpu.native"]}}
    assert authed.post("/api/estimate", json=opts).json()["valid"]
    opts["config"]["tests"] = ["cpu.int_single"]
    estimate = authed.post("/api/estimate", json=opts).json()
    assert not estimate["valid"] and "unavailable on macos" in str(estimate)


def test_apple_peak_and_latency_comparability():
    t = {"test_id": "mem.latency", "status": "done", "workload_v": 2,
         "params": {"page_bytes": 16384, "placement": "scheduler-managed", "sizes_kib": [262144]},
         "series": {"latency": {"points": [{"x": 262144, "ns": 100}]}}}
    run = {"id": 1, "host_id": 1, "config": {}, "env": {},
           "snapshot": {"summary": {"platform": "macos", "cpu": "Apple M4", "virt": "bare metal"}},
           "tests_by_id": {"mem.latency": t}}
    assessed = memassess.assess(run)
    assert assessed["theoretical_mbs"] == 120000
    assert assessed["classification"]["mem.latency"] == "dram+tlb (16 KiB base pages)"
    other = dict(run, snapshot={"summary": {"virt": "bare metal"}})
    ok, reasons, _ = analysis.comparability(run, other, "mem.latency")
    assert not ok and any("TLB" in reason for reason in reasons)


def test_running_macos_job_stops_only_when_headroom_is_insufficient(tmp_path, monkeypatch):
    sample = {"mem_available_kib": 8192, "memory_pressure_level": None}
    monkeypatch.setattr(darwin, "host_facts", lambda: sample)
    cfg = {"scratch": "default", "tests": ["mac.cpu.native"]}
    policy = Policy({"min_free_mem_mb": 4, "max_job_seconds": 600}, {"default": str(tmp_path)})
    runner = JobRunner({"run_id": 1, "lease": "test"}, cfg, policy, {}, {"platform": "macos"})
    assert runner._abort_reason() is None
    assert runner._memory_check_at > 0
    runner._memory_check_at = 0
    sample["mem_available_kib"] = 2048
    assert runner._abort_reason() == "macOS memory headroom fell below the local reserve"
