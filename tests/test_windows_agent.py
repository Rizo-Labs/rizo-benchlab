"""Windows agent: platform parsers against buffers captured read-only from the EPYC 7F52 workstation (24 Nov 2026),
policy gates and scratch rules, the per-platform test catalogue and the root-partition assessment. All run on Linux:
the Win32 calls themselves are exercised by the acceptance runs on the real machine."""
from pathlib import Path

import pytest

from benchcore import benchmarks, winplat
from benchlab import memassess
from rizobench_agent import policy as pol

FIX = Path(__file__).parent / "fixtures" / "windows"
MiB = 1 << 20


@pytest.fixture(scope="module")
def glpi():
    return winplat.parse_glpi((FIX / "epyc7f52-glpi.bin").read_bytes())


@pytest.fixture(scope="module")
def smb():
    return winplat.parse_smbios((FIX / "epyc7f52-rsmb-redacted.bin").read_bytes())


def test_glpi_sees_the_physical_chiplet_cache_topology(glpi):
    # Windows on the root partition reports all 16 CCX L3 slices, unlike WSL2's single virtual 16 MiB L3
    assert glpi["logical"] == 32 and glpi["physical_cores"] == 16 and glpi["smt"]
    l3 = glpi["caches"]["L3"]
    assert l3["size_bytes"] == 16 * MiB and l3["instances"] == 16 and l3["total_bytes"] == 256 * MiB
    assert glpi["caches"]["L2"]["instances"] == 16 and glpi["groups"] == 1


def test_smbios_matches_the_owner_reported_memory_population(smb):
    dimms = [d for d in smb["dimms"] if d["size_mb"]]
    assert len(dimms) == 8 and {d["size_mb"] for d in dimms} == {8192}
    assert {d["configured_speed"] for d in dimms} == {"2667 MT/s"} and {d["type"] for d in dimms} == {"DDR4"}
    assert smb["board"]["product"] == "H11SSL-i" and smb["smbios_version"] == "3.2"


def test_fixture_carries_no_serials_or_uuid():
    raw = (FIX / "epyc7f52-rsmb-redacted.bin").read_bytes()
    assert winplat.redact_smbios(raw) == raw          # already redacted: redaction is idempotent
    for t, f, strs in winplat.smbios_structures(raw):
        if t == 1:
            assert f[0x08:0x18] == bytes(16)
        for at in winplat.SERIAL_FIELDS.get(t, ()):
            if at < len(f) and 0 < f[at] <= len(strs):
                assert set(strs[f[at] - 1]) <= {"X"}
    assert "serial" not in str(winplat.parse_smbios(raw)["system"]).lower().replace("serial_present", "")


@pytest.mark.parametrize("system,ps,want", [
    ({"manufacturer": "Supermicro", "product": "Super Server"}, {"hypervisor_present": True}, "root partition"),
    ({"manufacturer": "Supermicro", "product": "Super Server"}, {"hypervisor_present": False}, None),
    ({"manufacturer": "Microsoft Corporation", "product": "Virtual Machine"}, {"hypervisor_present": True}, "hyper-v guest"),
])
def test_virtualisation_classification(system, ps, want):
    got = winplat.classify_virt(system, ps)
    assert (got.lower() if got else got) == want


def test_root_partition_topology_is_trusted_for_cache_sizing(glpi):
    host = {"virt": "root partition", "caches": {k: v["total_bytes"] for k, v in glpi["caches"].items()},
            "cache_detail": glpi["caches"]}
    bound, basis, _ = benchmarks.cache_bound(host)
    assert bound == 256 * MiB + glpi["caches"]["L2"]["total_bytes"]


def test_catalogue_marks_windows_support():
    win = {k for k in benchmarks.TESTS if benchmarks.supported(k, "windows")}
    assert win == {"mem.stream", "mem.stream_scaling", "mem.latency"}
    assert all(benchmarks.supported(k, "linux") for k in benchmarks.TESTS if not k.startswith("mac."))
    assert not any(benchmarks.supported(k, "windows") for k in benchmarks.TESTS if k.startswith("mac."))
    assert all("platforms" in c for c in benchmarks.catalogue())


@pytest.mark.parametrize("path,dtype,fs,ok", [
    (r"C:\ProgramData\RizoBench\scratch", "fixed", "NTFS", True),
    (r"S:\bench", "fixed", "ReFS", True),
    (r"\\nas\share\scratch", "remote", "NTFS", False),
    (r"R:\scratch", "ramdisk", "NTFS", False),
    (r"E:\scratch", "removable", "exFAT", False),
    (r"D:\scratch", "fixed", "FAT32", False),
    (r"scratch", "fixed", "NTFS", False),
    (r"C:scratch", "fixed", "NTFS", False),
])
def test_windows_scratch_rules(path, dtype, fs, ok):
    assert (pol.windows_scratch_problem(path, dtype, fs) is None) == ok


def _policy(tmp_path, klass="standalone", extra=""):
    f = tmp_path / "policy.conf"
    f.write_text(f"[policy]\nclassification = {klass}\n{extra}\n[scratch]\ndefault = {tmp_path}\n")
    return pol.Policy.load(str(f), logical=32, mem_total_kib=64 * 1024 * 1024)


def _job():
    return {"config": {"tests": ["mem.stream"], "max_threads": 16, "duration": 10, "scratch": "default"}}


def test_cpu_busy_gate_replaces_load_average(tmp_path):
    p = _policy(tmp_path)
    facts = {"logical_cpus": 32, "usable_cpus": 32, "mem_available_kib": 48 * 1024 * 1024, "loadavg": None}
    p.check_job(_job(), dict(facts, cpu_busy_pct=4.0))
    with pytest.raises(pol.HostBusy, match="busy"):
        p.check_job(_job(), dict(facts, cpu_busy_pct=55.0))
    p = _policy(tmp_path, extra="max_cpu_busy_pct = 60")
    p.check_job(_job(), dict(facts, cpu_busy_pct=55.0))


def test_render_default_windows_policy_is_loadable(tmp_path):
    text = pol.render_default("standalone", scratch=str(tmp_path), windows=True)
    assert "Restart-Service RizoBenchAgent" in text and "max_cpu_busy_pct = 30" in text
    f = tmp_path / "policy.conf"
    f.write_text(text)
    assert pol.Policy.load(str(f), logical=32).d["max_cpu_busy_pct"] == 30.0


def _native_run(threads=16, triad=96184):
    params = {"threads": threads, "array_mib": 1056, "dram_qualified": True, "repeats": 5, "methodology": 2, "timing": "span"}
    trial = {"triad": {"mb_s": triad, "mb_s_median": triad * 0.996, "cv": 0.002, "imbalance": 1.04},
             "read": {"mb_s": 112000, "mb_s_median": 111600, "cv": 0.002, "imbalance": 1.03}}
    return {"env": {"facts": {"caches": {"L2": 8 * MiB, "L3": 256 * MiB}, "virt": "root partition",
                              "cache_detail": {"L3": {"size_bytes": 16 * MiB, "instances": 16, "total_bytes": 256 * MiB}}}},
            "snapshot": {"summary": {"cpu": "AMD EPYC 7F52 16-Core Processor", "virt": "root partition", "physical_cores": 16,
                                     "llc_bytes_total": 256 * MiB, "platform": "windows"}},
            "tests_by_id": {"mem.stream": {"status": "done", "workload_v": 2, "params": params,
                                           "series": {"trials": [trial] * 5},
                                           "metrics": [{"key": "triad_mbs", "value": triad}]}}}


def test_native_windows_run_is_dram_qualified_with_a_root_partition_note():
    # 16-thread native prototype on the EPYC (24 Nov 2026): triad 96,184 MB/s, 3 x 1,056 MiB arrays
    a = memassess.assess(_native_run(), annotation={"dimms": "8 x 8 GB", "channels": 8, "mt_s": 2666, "source": "owner"})
    codes = {f["code"] for f in a["flags"]}
    assert "root-partition" in codes and "wsl" not in codes
    assert not codes & {"working-set", "exceeds-theoretical", "best-median-gap"}
    assert a["classification"]["mem.stream"] == "dram"


# ------------------------------------------------------------------ server: installer, commands, scheduling
from tests.conftest import FakeAgent, fake_inventory, issue_token  # noqa: E402


def test_windows_installer_and_bundle_are_served_from_the_win64_manifest(client, bundle):
    r = client.get("/agent/install.ps1")
    assert r.status_code == 200 and f'$BundleSha256 = "{"1" * 64}"' in r.text
    assert '$BundleFile = "rizobench-agent-win64-2.0.0-test.zip"' in r.text and "@@SERVER_URL@@" not in r.text
    assert client.get("/agent/bundle/rizobench-agent-win64-2.0.0-test.zip").status_code == 200
    assert client.get("/agent/bundle/rizobench-agent-win64-2.0.0-other.zip").status_code == 404
    assert client.get("/agent/bundle/rizobench-agent-2.0.0-test.tar.gz").status_code == 200
    m = client.get("/agent/manifest-win64.json").json()
    assert m == {"version": "2.0.0", "file": "rizobench-agent-win64-2.0.0-test.zip", "sha256": "1" * 64, "commit": "test"}


def test_windows_enrolment_command(authed, bundle):
    r = authed.post("/api/enroll-tokens", json={"name": "win-workstation", "classification": "standalone", "system_trust": True,
                                                 "platform": "windows"})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["platform"] == "windows" and "/agent/install.ps1" in j["command"] and "-Class standalone" in j["command"]
    assert "powershell.exe -NoProfile -ExecutionPolicy Bypass -File" in j["command"] and "sudo" not in j["command"]
    assert j["upgrade_command"].endswith("-Upgrade") and "uninstall.ps1" in j["uninstall_command"]
    assert authed.post("/api/enroll-tokens", json={"classification": "container", "system_trust": True,
                                                    "platform": "windows"}).status_code == 422


def test_windows_command_pins_the_ca_from_csharp(tmp_path, monkeypatch):
    # Regression (24 Nov 2026, EPYC): Windows PowerShell 5.1 refuses to cast [RbBoot]::Check to
    # RemoteCertificateValidationCallback ("Cannot convert ... PSMethod"), so the callback is assigned inside C#.
    from benchlab import config, hosts
    ca = tmp_path / "ca.pem"
    ca.write_text("-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n")
    monkeypatch.setattr(config, "AGENT_CA_FILE", str(ca))
    cmd = hosts.windows_install_command("tok", "standalone")
    assert "@'\n-----BEGIN CERTIFICATE-----" in cmd and '-CaFile "$d\\ca.pem"' in cmd
    assert "[RbBoot]::On()" in cmd and "RemoteCertificateValidationCallback]" not in cmd
    assert cmd.index("[RbBoot]::On()") < cmd.index("Invoke-WebRequest") < cmd.index("ServerCertificateValidationCallback=$null")

def _enroll_windows(c):
    tok, _ = issue_token(c, name="win-workstation", classification="standalone")
    pol = {"classification": "standalone", "production": False, "max_workers": 32, "allow_saturation": True,
           "allowed_categories": ["cpu", "memory", "storage"], "max_storage_mb": 2048, "max_mem_mb": 4096,
           "max_job_seconds": 3600, "scratch": {"default": r"C:\ProgramData\RizoBench\scratch"}}
    e = c.post("/api/agent/v1/enroll", json={"token": tok, "agent_version": "2.2.0", "protocol": 1, "hostname": "EPYC",
                                             "platform": "windows", "inventory": fake_inventory(32, "EPYC", platform="windows"),
                                             "policy": pol, "machine_hash": "mwin"})
    assert e.status_code == 200, e.text
    j = e.json()
    return FakeAgent(c, j["agent_id"], j["secret"], j["host_id"])


def test_scheduler_refuses_linux_only_tests_on_a_windows_host(authed, bundle):
    a = _enroll_windows(authed)
    assert a.poll(cpu_busy_pct=3.5, loadavg=None, agent_version="2.2.0").status_code == 200
    h = authed.get(f"/api/hosts/{a.host_id}").json()
    assert h["platform"] == "windows" and h["heartbeat"]["cpu_busy_pct"] == 3.5 and h["heartbeat"]["loadavg"] is None
    r = authed.post("/api/runs", json={"profile": "quick", "host_ids": [a.host_id]})
    assert r.status_code in (400, 409, 422) and "tests unavailable on windows" in r.text and "cpu.int_single" in r.text
    r = authed.post("/api/runs", json={"profile": "dram-qualification", "host_ids": [a.host_id], "overrides": {"max_threads": 16}})
    assert r.status_code == 200, r.text
