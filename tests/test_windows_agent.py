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
    assert win == {"cpu.native", "cpu.native_scaling", "mem.stream", "mem.stream_scaling", "mem.latency",
                   "gpu.compute", "gpu.memory", "gpu.sustained"}
    assert all(benchmarks.supported(k, "linux") for k in benchmarks.agent_tests() if not k.startswith("mac."))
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


# ------------------------------------------------------------------ bootstrap TLS pin
# Regression (9 Dec 2026, fresh Windows 11): the first enrolment of a machine that had never trusted the server's private
# CA failed in the bootstrap download ("Could not establish trust relationship"). The pin rebuilt the server's chain
# from the leaf with only the root CA available and never used the issuing CA the server sent, and a failure left the
# validation callback installed in the session. These tests are static: they check what the generated PowerShell and
# C# contain. Executing the C# needs Windows: run `benchlab windows-tls-check` on the target (fixture and live checks).
WIN = Path(__file__).resolve().parent.parent / "agent" / "windows"
PEM = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n"


@pytest.fixture()
def pinned(tmp_path, monkeypatch):
    from benchlab import config
    ca = tmp_path / "ca.pem"
    ca.write_text(PEM)
    monkeypatch.setattr(config, "AGENT_CA_FILE", str(ca))
    monkeypatch.setattr(config, "PUBLIC_URL", "https://bench.example.internal")


def _herestrings(text):
    """Bodies of the single-quoted here-strings (@'...'@) in a PowerShell text, in order."""
    out, rest = [], text
    while "@'\n" in rest:
        rest = rest.split("@'\n", 1)[1]
        body, rest = rest.split("\n'@", 1)
        out.append(body + "\n")
    return out


def test_bootstrap_compiles_the_shared_pin_and_uses_it_for_the_download(pinned):
    from benchlab import hosts
    name, cs = hosts.windows_tls_pin()
    cmd = hosts.windows_install_command("tok-123", "standalone")
    assert _herestrings(cmd) == [PEM, cs], "the command must carry the CA, then tlspin.cs verbatim"
    assert f"[{name}]::Enable([IO.File]::ReadAllText(\"$d\\ca.pem\"))" in cmd and '-CaFile "$d\\ca.pem"' in cmd
    # Enable, then the download, then Disable in a finally, before the installer runs.
    i_on, i_get = cmd.index(f"[{name}]::Enable("), cmd.index("Invoke-WebRequest -UseBasicParsing https://bench.example.internal/agent/install.ps1")
    i_off, i_run = cmd.index(f"finally {{ [{name}]::Disable() }}"), cmd.index("powershell.exe -NoProfile")
    assert i_on < i_get < i_off < i_run
    # A refusal names its reason instead of the generic "Could not establish trust relationship".
    assert f"if ([{name}]::Failure) {{ throw ('TLS verification of https://bench.example.internal failed: '+[{name}]::Failure) }}; throw" in cmd
    # Cleanup on success and failure: callback cleared, protocol setting restored, private files removed.
    tail = cmd[cmd.rindex("} finally {"):]
    assert "ServerCertificateValidationCallback=$null" in tail and "SecurityProtocol=$sp" in tail and "Remove-Item -Recurse -Force $d" in tail
    assert cmd.startswith("& { ") and "$sp=[Net.ServicePointManager]::SecurityProtocol;" in cmd.split("try {", 1)[0]
    assert cmd.count("tok-123") == 1 and "-TokenFile \"$d\\token\"" in cmd
    # The pre-fix C# is gone: the static method-group cast stays avoided (24 Nov 2026, EPYC).
    assert "RbBoot" not in cmd and "RemoteCertificateValidationCallback]" not in cmd


def test_bootstrap_with_system_trust_has_no_pin_but_still_cleans_up(pinned):
    from benchlab import hosts
    cmd = hosts.windows_install_command("tok", "standalone", system_trust=True)
    assert "Add-Type" not in cmd and "-CaFile" not in cmd and "BEGIN CERTIFICATE" not in cmd
    assert "Invoke-WebRequest -UseBasicParsing https://bench.example.internal/agent/install.ps1" in cmd
    assert "ServerCertificateValidationCallback=$null" in cmd and "SecurityProtocol=$sp" in cmd


def test_tls_pin_builds_the_chain_from_what_the_server_sent():
    cs = (WIN / "tlspin.cs").read_text()
    ev = cs[cs.index("public static string Evaluate("):]
    # The handshake's certificates are offered to the chain engine (the defect: only the pinned CA was).
    assert "presented.ChainElements" in ev and "ch.ChainPolicy.ExtraStore.AddRange(presented.ChainPolicy.ExtraStore)" in ev
    assert "ch.ChainPolicy.ExtraStore.AddRange(anchors)" in ev
    # Only an untrusted root is tolerated: a partial chain, bad signature, expiry etc. are refused with their status.
    assert "s.Status == X509ChainStatusFlags.NoError || s.Status == X509ChainStatusFlags.UntrustedRoot" in ev
    assert "AllowUnknownCertificateAuthority" not in cs and "X509VerificationFlags.NoFlag" in ev
    assert 'ch.ChainPolicy.ApplicationPolicy.Add(new Oid("1.3.6.1.5.5.7.3.1"))' in ev
    # Host name and certificate presence come from the platform's own checks and are never waived.
    assert ev.index("RemoteCertificateNotAvailable") < ev.index("RemoteCertificateNameMismatch") < ev.index("new X509Chain()")
    # The chain must end at a pinned certificate, compared byte for byte (not by name or SHA-1 thumbprint alone).
    assert "if (Same(top, a)) return null;" in ev and "x.RawData, b = y.RawData" in cs
    # No path accepts without these checks: Evaluate returns null only there.
    assert ev.count("return null;") == 1
    assert "RevocationMode = X509RevocationMode.NoCheck" in ev   # unchanged: the private PKI publishes no reachable CRL for agents


def test_install_ps1_embeds_the_same_pin_and_guards_every_request():
    ps = (WIN / "install.ps1").read_text()
    cs = (WIN / "tlspin.cs").read_text()
    assert _herestrings(ps) == [cs], "install.ps1 must embed agent/windows/tlspin.cs verbatim"
    assert "RbPin" not in ps and "@@TLSPIN" not in ps
    # Every web request goes through Invoke-Server, which enables the pin, reports its reason and disables it again.
    outside = ps.replace(cs, "")
    for line in outside.splitlines():
        if "Invoke-WebRequest" in line or "Invoke-RestMethod" in line:
            assert "Invoke-Server {" in line, line
    fn = ps[ps.index("function Invoke-Server"):ps.index("function Fetch")]
    assert "$Pin::Enable($PinPem)" in fn and "finally { if ($Pin) { $Pin::Disable() } }" in fn
    assert 'Die "TLS verification of $Server failed: $($Pin::Failure)"' in fn


def test_tls_pin_sources_are_csharp5_and_herestring_safe():
    # Windows PowerShell 5.1 compiles Add-Type sources with the .NET Framework C# 5 compiler.
    for f in ("tlspin.cs", "tlspin-selftest.cs"):
        src = (WIN / f).read_text()
        for bad in ('$"', "?.", "=>", "nameof(", "out var ", " is var ", "?? throw", "#nullable", "static using"):
            assert bad not in src, f"{f}: {bad!r} is not C# 5"
        assert not any(ln.startswith("'@") for ln in src.splitlines()), f"{f} would end a PowerShell here-string"


def test_pin_type_name_follows_the_source(pinned, monkeypatch, tmp_path):
    # A session that ran an earlier version keeps that type; a new definition must get a new name, not collide with it.
    from benchlab import config, hosts
    name, cs = hosts.windows_tls_pin()
    assert name.startswith("RbTlsPin") and len(name) == len("RbTlsPin") + 12
    assert f"public static class {name} {{" in cs and "\nRbTlsPin" not in cs and "//" not in cs.split("public static class")[0]
    alt = tmp_path / "src"
    (alt / "windows").mkdir(parents=True)
    (alt / "windows" / "tlspin.cs").write_text((WIN / "tlspin.cs").read_text().replace("NoFlag;", "NoFlag; "))
    monkeypatch.setattr(config, "AGENT_SRC_DIR", alt)
    assert hosts.windows_tls_pin()[0] != name


def test_windows_tls_check_command_is_token_free(pinned, capsys):
    from benchlab import cli, hosts
    cmd = hosts.windows_tls_check_command()
    pem, src = _herestrings(cmd)
    assert pem == PEM
    pin_name, _ = hosts.windows_tls_pin()
    lines = src.splitlines()
    first_code = next(i for i, ln in enumerate(lines) if not ln.startswith("using "))
    assert all(not ln.startswith("using ") for ln in lines[first_code:]), "one compilation unit: usings first"
    assert f"public static class {pin_name} {{" in src and "RbTlsPin.Evaluate" not in src and f"{pin_name}.Evaluate(" in src
    assert "RunFixtures()" in cmd and "EnableProbe()" in cmd and "https://bench.example.internal/api/health" in cmd
    assert "token" not in cmd.lower() or "no enrolment token" in cmd
    assert "-TokenFile" not in cmd and "install.ps1" not in cmd
    assert cmd.rstrip().endswith("[Net.ServicePointManager]::SecurityProtocol=$sp } }")
    assert cli.main(["windows-tls-check"]) == 0 and capsys.readouterr().out.strip() == cmd.strip()


def test_windows_tls_check_needs_a_ca(monkeypatch, capsys):
    from benchlab import cli, config, hosts
    monkeypatch.setattr(config, "AGENT_CA_FILE", "")
    assert hosts.windows_tls_check_command() is None
    assert cli.main(["windows-tls-check"]) == 1 and "nothing to pin" in capsys.readouterr().err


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
