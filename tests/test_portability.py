"""Portability, packaging and generalised-configuration tests (public release, 2.5.0)."""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from .conftest import PW

ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------- first run
def test_health_signals_first_run_until_an_admin_exists(env):
    from fastapi.testclient import TestClient
    from benchlab import auth
    from benchlab.app import app
    with TestClient(app, client=("127.0.0.1", 50000)) as c:
        assert c.get("/api/health").json()["setup_required"] is True
        auth.create_user("first", PW)
        assert c.get("/api/health").json()["setup_required"] is False


def test_create_admin_stdout_prints_once_and_writes_no_handover(env, capsys):
    from benchlab import cli, config
    assert cli.main(["create-admin", "--username", "owner", "--stdout"]) == 0
    out = capsys.readouterr().out
    assert re.search(r"^username: owner$", out, re.M) and re.search(r"^password: \S{20,}$", out, re.M)
    assert not config.HANDOVER_FILE.exists()
    assert cli.main(["create-admin", "--username", "owner"]) == 1      # never silently replaces an existing user


def test_create_admin_default_writes_private_handover(env):
    from benchlab import cli, config
    assert cli.main(["create-admin", "--username", "owner2"]) == 0
    assert config.HANDOVER_FILE.stat().st_mode & 0o777 == 0o600


# ---------------------------------------------------------------- operator-supplied TLS trust
def _pem(tmp_path, body):
    p = tmp_path / "ca.pem"
    p.write_text(body)
    return p


def test_ca_file_is_operator_supplied_and_keys_are_refused(env, tmp_path, monkeypatch):
    from benchlab import config, hosts
    monkeypatch.setattr(config, "AGENT_CA_FILE", "")
    assert hosts.ca_pem() is None
    cert = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n"
    monkeypatch.setattr(config, "AGENT_CA_FILE", str(_pem(tmp_path, cert)))
    assert hosts.ca_pem() == cert
    monkeypatch.setattr(config, "AGENT_CA_FILE", str(_pem(tmp_path, cert + "-----BEGIN PRIVATE KEY-----\nx\n-----END PRIVATE KEY-----\n")))
    assert hosts.ca_pem() is None                                     # a key file is never embedded in install commands


def test_https_enrolment_without_ca_requires_explicit_system_trust(authed, bundle, monkeypatch):
    from benchlab import config
    monkeypatch.setattr(config, "AGENT_CA_FILE", "")
    r = authed.post("/api/enroll-tokens", json={"name": "a", "classification": "vm"})
    assert r.status_code == 409 and "BENCHLAB_AGENT_CA_FILE" in r.text
    r = authed.post("/api/enroll-tokens", json={"name": "a", "classification": "vm", "system_trust": True})
    assert r.status_code == 200 and "BEGIN CERTIFICATE" not in r.json()["command"]


def test_install_command_uses_public_url_and_embeds_ca(authed, bundle, tmp_path, monkeypatch):
    from benchlab import config
    cert = "-----BEGIN CERTIFICATE-----\nMIIBsynthetic\n-----END CERTIFICATE-----\n"
    monkeypatch.setattr(config, "AGENT_CA_FILE", str(_pem(tmp_path, cert)))
    monkeypatch.setattr(config, "PUBLIC_URL", "https://benchlab.example.internal:8443")
    cmd = authed.post("/api/enroll-tokens", json={"name": "a", "classification": "vm"}).json()["command"]
    assert "https://benchlab.example.internal:8443/agent/install.sh" in cmd and "MIIBsynthetic" in cmd
    assert "--insecure" not in cmd and " -k " not in cmd


# ---------------------------------------------------------------- container bundle seeding
def _bundle_dir(d, version, name="rizobench-agent", ext="tar.gz", manifest="manifest.json", sub=""):
    p = d / sub
    p.mkdir(parents=True, exist_ok=True)
    f = p / f"{name}-{version}-test.{ext}"
    f.write_bytes(version.encode() * 100)
    (p / manifest).write_text(json.dumps({"version": version, "file": f.name, "sha256": hashlib.sha256(f.read_bytes()).hexdigest()}))
    return f


def _seed(src, dst):
    return subprocess.run([sys.executable, "-I", str(ROOT / "deploy/docker/seed_bundles.py")], capture_output=True, text=True,
                          env={**os.environ, "BENCHLAB_IMAGE_BUNDLES": str(src), "BENCHLAB_BUNDLE_DIR": str(dst)})


def test_seed_bundles_publishes_image_bundles_and_keeps_operator_ones(tmp_path):
    src, dst = tmp_path / "img", tmp_path / "vol"
    _bundle_dir(src, "2.5.0")
    _bundle_dir(src, "2.5.0", "rizobench-agent-win64", "zip", "manifest-win64.json")
    old = _bundle_dir(dst, "2.4.0")
    mac = _bundle_dir(dst, "2.4.0", "rizobench-agent-macos-arm64", sub="macos")
    r = _seed(src, dst)
    assert r.returncode == 0, r.stderr
    assert json.loads((dst / "manifest.json").read_text())["version"] == "2.5.0"
    assert json.loads((dst / "manifest-win64.json").read_text())["version"] == "2.5.0"
    assert old.exists()                                               # older bundles stay so old agents are identifiable
    assert mac.exists() and json.loads((dst / "macos/manifest.json").read_text())["version"] == "2.4.0"
    assert "unchanged" in _seed(src, dst).stdout                       # idempotent


def test_seed_bundles_repairs_existing_file_with_same_name(tmp_path):
    src, dst = tmp_path / "img", tmp_path / "vol"
    image_bundle = _bundle_dir(src, "2.5.0")
    existing = _bundle_dir(dst, "2.5.0")
    existing.write_bytes(b"old rebuild contents")
    # A manifest already matching the image must not conceal corrupt or older bytes.
    r = _seed(src, dst)
    assert r.returncode == 0, r.stderr
    manifest = json.loads((dst / "manifest.json").read_text())
    assert existing.read_bytes() == image_bundle.read_bytes()
    assert hashlib.sha256(existing.read_bytes()).hexdigest() == manifest["sha256"]


def test_seed_bundles_refuses_a_bundle_that_fails_its_checksum(tmp_path):
    src, dst = tmp_path / "img", tmp_path / "vol"
    f = _bundle_dir(src, "2.5.0")
    f.write_bytes(b"tampered")
    r = _seed(src, dst)
    assert r.returncode != 0 and "checksum" in (r.stderr + r.stdout)
    assert not (dst / "manifest.json").exists()


# ---------------------------------------------------------------- agent bundle build outside git
@pytest.mark.skipif(not sys.platform.startswith("linux") or not shutil.which("gcc"), reason="needs Linux + gcc")
def test_bundle_builds_from_a_source_tree_without_git(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    for p in ("benchcore", "rizobench_agent", "agent", "scripts"):
        shutil.copytree(ROOT / p, src / p, ignore=shutil.ignore_patterns("__pycache__"))
    for f in ("LICENSE", "NOTICE", "THIRD-PARTY-NOTICES.md"):   # top-level files of the source release
        shutil.copy(ROOT / f, src / f)
    # Reproduce the group-writable Git archive and more restrictive Docker build context.
    (src / "benchcore").chmod(0o775)
    (src / "rizobench_agent").chmod(0o750)
    (src / "benchcore" / "__init__.py").chmod(0o664)
    out = tmp_path / "out"
    env = {**os.environ, "RIZOBENCH_SOURCE_COMMIT": "abc123def456", "SOURCE_DATE_EPOCH": "1700000000",
           "GIT_DIR": str(tmp_path / "nogit"), "GIT_CEILING_DIRECTORIES": str(tmp_path)}
    r = subprocess.run(["bash", str(src / "scripts/build-agent-bundle.sh"), str(out), "linux"], cwd=src, env=env,
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    m = json.loads((out / "manifest.json").read_text())
    assert m["built"] == 1700000000
    assert m["commit"] == "abc123def456" and m["file"].endswith("-abc123def456.tar.gz")
    assert hashlib.sha256((out / m["file"]).read_bytes()).hexdigest() == m["sha256"]
    with tarfile.open(out / m["file"]) as t:
        names = t.getnames()
        assert "./bin/memlat" in names and "./bin/membw" in names and "./install.sh" in names
        # Apache-2.0 §4 and LGPL-2.1 §6: the project's licence and the static C runtime's licences travel with it.
        assert {"./LICENSE", "./NOTICE", "./THIRD-PARTY-NOTICES.md"} <= set(names)
        if shutil.which("dpkg-query"):
            assert {"./licenses/SOURCES.txt", "./licenses/LGPL-2.1.txt", "./licenses/copyright.libc6-dev"} <= set(names)
            assert "source=glibc " in t.extractfile("./licenses/SOURCES.txt").read().decode()
        assert all(i.mtime == 1700000000 for i in t.getmembers())
        assert all(i.mode == 0o755 for i in t.getmembers() if i.isdir())
        assert t.getmember("./benchcore/__init__.py").mode == 0o644
        assert t.getmember("./bin/memlat").mode == t.getmember("./rizobench-agent").mode == 0o755
        assert all(i.mode & 0o022 == 0 for i in t.getmembers())
    if shutil.which("aarch64-linux-gnu-gcc"):
        assert m["native_arches"] == ["x86_64", "aarch64"] and "./bin/aarch64/memlat" in names


@pytest.mark.skipif(sys.platform != "linux" or os.uname().machine != "x86_64", reason="the bundle build runs on Linux x86_64")
def test_bundle_build_rejects_unsafe_commit_names(tmp_path):
    src = tmp_path / "src"
    shutil.copytree(ROOT / "scripts", src / "scripts")
    (src / "rizobench_agent").mkdir()
    (src / "rizobench_agent/__init__.py").write_text('AGENT_VERSION = "9.9.9"\n')
    r = subprocess.run(["bash", str(src / "scripts/build-agent-bundle.sh"), str(tmp_path / "o")], cwd=src,
                       env={**os.environ, "RIZOBENCH_SOURCE_COMMIT": "x;rm -rf /", "GIT_CEILING_DIRECTORIES": str(tmp_path)},
                       capture_output=True, text=True)
    assert r.returncode != 0 and "alphanumeric" in r.stderr


# ---------------------------------------------------------------- installers
def test_linux_installer_selects_aarch64_helpers():
    s = (ROOT / "agent/install.sh").read_text()
    assert 'bin/aarch64/memlat' in s and 'rm -rf "$REL.tmp/bin/aarch64"' in s
    assert "--insecure" not in s and " -k " not in s


def test_macos_installer_uses_neutral_label_and_migrates_by_program_path():
    inst = (ROOT / "agent/install-macos.sh").read_text()
    uninst = (ROOT / "agent/uninstall-macos.sh").read_text()
    plist = (ROOT / "agent/macos/com.rizobenchlab.agent.plist").read_text()
    assert "LABEL=com.rizobenchlab.agent" in inst and "LABEL=com.rizobenchlab.agent" in uninst
    assert "<string>com.rizobenchlab.agent</string>" in plist
    marker = "<string>/Library/RizoBenchLab/current/macos/run-agent.sh</string>"
    assert marker in plist and marker in inst and marker in uninst  # legacy records found by program, not by name
    assert inst.count("stop_agent_service") >= 3


@pytest.mark.skipif(not shutil.which("bash"), reason="bash")
@pytest.mark.parametrize("script", ["agent/install.sh", "agent/install-macos.sh", "agent/uninstall.sh", "agent/uninstall-macos.sh",
                                    "deploy/linux/install-server.sh", "deploy/linux/uninstall-server.sh",
                                    "deploy/linux/rollback-server.sh", "deploy/make-local-ca.sh", "deploy/docker/entrypoint.sh",
                                    "scripts/build-agent-bundle.sh"])
def test_shell_scripts_parse(script):
    assert subprocess.run(["bash", "-n", str(ROOT / script)]).returncode == 0


def test_compose_runs_unprivileged_and_never_exposes_the_app_port():
    c = (ROOT / "deploy/docker/compose.yaml").read_text()
    assert "privileged: true" not in c and "network_mode: host" not in c
    app = c.split("  caddy:")[0]
    assert "ports:" not in app                                        # only Caddy publishes ports
    assert "read_only: true" in app and "cap_drop: [ALL]" in app
    assert "USER 10001:10001" in (ROOT / "Dockerfile").read_text()


@pytest.mark.skipif(not shutil.which("openssl"), reason="openssl")
def test_make_local_ca_issues_a_verifiable_server_certificate(tmp_path):
    out = tmp_path / "ca"
    r = subprocess.run(["bash", str(ROOT / "deploy/make-local-ca.sh"), str(out), "benchlab.example.internal", "192.0.2.10"],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    v = subprocess.run(["openssl", "verify", "-CAfile", str(out / "ca.pem"), str(out / "server.pem")], capture_output=True, text=True)
    if v.returncode:
        diag = [subprocess.run(c, capture_output=True, text=True) for c in (
            ["sh", "-c", "command -v openssl; openssl version -a"],
            ["openssl", "x509", "-in", str(out / "ca.pem"), "-noout", "-text"],
            ["openssl", "x509", "-in", str(out / "server.pem"), "-noout", "-text"])]
        pytest.fail(v.stdout + v.stderr + "\n".join(d.stdout + d.stderr for d in diag))
    # Named-curve keys: LibreSSL (macOS) otherwise writes explicit curve parameters, which OpenSSL 3 rejects.
    assert "ASN1 OID: prime256v1" in subprocess.run(["openssl", "x509", "-in", str(out / "server.pem"), "-noout", "-text"],
                                                    capture_output=True, text=True).stdout
    ca = subprocess.run(["openssl", "x509", "-in", str(out / "ca.pem"), "-noout", "-text"], capture_output=True, text=True).stdout
    assert ca.count("Basic Constraints") == 1    # no extensions merged in from a system openssl.cnf (OpenSSL 1.1)
    assert oct(os.stat(out / "ca-key.pem").st_mode & 0o777) == "0o600"
    assert subprocess.run(["bash", str(ROOT / "deploy/make-local-ca.sh"), str(out), "x"], capture_output=True).returncode != 0


# ---------------------------------------------------------------- compatibility with deployed 2.4.x agents
def test_server_still_serves_older_agents_with_their_known_parameters(authed, bundle):
    """Deployed agents are never upgraded remotely: a 2.0-2.4 agent must keep enrolling, polling and receiving only the
    configuration keys it understands (the fixture's FakeAgent speaks protocol 1 as agent 2.0.0)."""
    from benchcore import benchmarks
    from benchlab import scheduler
    from .conftest import enroll
    a = enroll(authed, name="older", classification="vm")
    assert any(h["id"] == a.host_id and h["agent_version"] == "2.0.0" for h in authed.get("/api/hosts").json())
    assert scheduler._ver("2.4.0") >= benchmarks.STORAGE_PARAMS_AGENT > scheduler._ver("2.3.0")
    assert scheduler._ver("2.5.0") > scheduler._ver("2.4.0")


def test_release_versions_agree():
    from benchlab import __version__ as server
    from benchcore import __version__ as core
    from rizobench_agent import AGENT_VERSION
    assert server == core == AGENT_VERSION
    assert re.fullmatch(r"\d+\.\d+\.\d+", AGENT_VERSION)              # macOS manifests and agent gating parse x.y.z


# ---------------------------------------------------------------- procurement currency
def test_procurement_currency_defaults_from_config_and_is_settable(authed, monkeypatch):
    from benchlab import config
    monkeypatch.setattr(config, "CURRENCY", "EUR")
    s = authed.get("/api/settings").json()
    assert s["currency"] == "EUR" and s["kwh_price"] == config.DEFAULT_KWH_PRICE
    s = authed.put("/api/settings", json={"kwh_price": 0.31, "hours_per_year": 4380, "currency": "USD"}).json()
    assert s["currency"] == "USD" and s["kwh_price"] == 0.31
    s = authed.put("/api/settings", json={"kwh_price": 0.30, "hours_per_year": 4380}).json()
    assert s["currency"] == "USD"                                     # omitted: unchanged (older clients)
    assert authed.put("/api/settings", json={"kwh_price": 0.3, "hours_per_year": 1, "currency": "dollars"}).status_code == 422


@pytest.mark.parametrize("klass", ["standalone", "physical", "vm"])
def test_macos_installer_tightens_generated_policy(tmp_path, klass):
    """The macOS installer's workstation limits must apply to the current generation's defaults (2.4.0 raised
    max_storage_mb, and a literal string replacement silently stopped matching)."""
    from rizobench_agent.policy import Policy, render_default
    script = (ROOT / "agent" / "install-macos.sh").read_text()
    snippet = re.search(r"<<'PY'\n(.*?)\nPY\n", script, re.S).group(1)
    pol = tmp_path / "policy.conf"
    pol.write_text(render_default(klass, str(tmp_path / "scratch"), windows=False))
    subprocess.run([sys.executable, "-I", "-c", snippet, str(pol)], check=True)
    text = pol.read_text()
    for line in ("max_workers = 2", "allow_saturation = no", "max_mem_mb = 768", "max_storage_mb = 256",
                 "max_job_seconds = 600"):
        assert re.search(r"(?m)^" + re.escape(line) + "$", text), line
    (tmp_path / "scratch").mkdir()
    p = Policy.load(str(pol), logical=16, mem_total_kib=32 * 1024 * 1024)
    assert p.d["max_storage_mb"] == 256 and p.d["max_workers"] == 2 and not p.d["allow_saturation"]


@pytest.mark.parametrize("installer", ["agent/install.sh", "agent/install-macos.sh", "agent/windows/install.ps1"])
@pytest.mark.parametrize("busy", [True, False])
def test_upgrade_guard_matches_the_agents_state_file(tmp_path, installer, busy):
    """Each installer refuses an upgrade while a job runs by matching state.json; the file must be the one the agent
    actually writes (current_job is an object). The Linux guard once looked for a number and never fired."""
    from rizobench_agent import state
    paths = {"state": tmp_path / "state.json"}
    state.update(paths, lambda s: s.__setitem__("pgids", []))
    if busy:
        state.update(paths, lambda s: s.__setitem__("current_job", {"run_id": 7, "lease": "x", "started": 1.0}))
    src = (Path(__file__).resolve().parent.parent / installer).read_text()
    if installer.endswith(".ps1"):
        pat = re.search(r"-match '([^']*current_job[^']*)'", src).group(1)
        matched = re.search(pat.replace(r"\s", r"\s"), paths["state"].read_text()) is not None
    else:
        pat = re.search(r"grep -E?q '([^']*current_job[^']*)' \"\$STATE/state.json\"", src).group(1)
        matched = subprocess.run(["grep", "-Eq", pat, str(paths["state"])]).returncode == 0
    assert matched is busy


def test_windows_runtime_licence_texts_match_their_pins():
    build = (ROOT / "scripts/build-agent-bundle.sh").read_text()
    rst = ROOT / "agent/runtime-licences/cpython-3.15.2-license.rst"
    digest = hashlib.sha256(rst.read_bytes()).hexdigest()
    assert f"{digest}  $LIC/cpython-3.15.2-license.rst" in build
    assert json.loads((ROOT / "agent/windows/python-embed.json").read_text())["version"] == "3.15.2"
    assert "Licenses and Acknowledgements for Incorporated Software" in rst.read_text()
    assert "HACL* Contributors" in (ROOT / "agent/runtime-licences/LICENSE.hacl-star.txt").read_text()


def test_macos_bundle_build_collects_runtime_licences_and_prunes_unlicensed_parts():
    build = (ROOT / "scripts/build-agent-macos-bundle.sh").read_text()
    assert "PYTHON_FULL_SHA256=" in build and "macos_runtime_licences.py" in build
    for gone in ("libtcl9*", "tk9*", "tkinter", "site-packages/pip", "ensurepip/_bundled/*.whl"):
        assert gone in build
    helper = (ROOT / "scripts/macos_runtime_licences.py").read_text()
    for lib in ("ssl", "crypto", "sqlite3", "expat", "mpdec", "lzma", "bz2", "ffi", "uuid"):
        assert f'"{lib}": (' in helper


def test_macos_uninstall_reports_an_account_macos_refuses_to_delete_and_install_restores_its_group():
    # macOS can refuse root's dscl delete of the service account (TCC: Full Disk Access of the responsible app). The
    # uninstaller must keep the group with the account and say so; the installer must cope with a group already gone.
    uninst = (ROOT / "agent/uninstall-macos.sh").read_text()
    inst = (ROOT / "agent/install-macos.sh").read_text()
    assert "dscl . -delete /Users/_rizobench >/dev/null 2>&1 || true" not in uninst
    assert "if dscl . -delete /Users/_rizobench >/dev/null 2>&1; then\n    dscl . -delete /Groups/_rizobench" in uninst
    assert "ACCOUNT_KEPT=1" in uninst and "Full Disk Access" in uninst
    assert "! -name etc -exec rm -rf {} +" in uninst   # --keep-config keeps only etc/
    group_check = inst.index("if ! dscl . -read /Groups/_rizobench PrimaryGroupID")
    assert inst.index("if ! id _rizobench") < group_check < inst.index('install -d -o root -g wheel -m 0755 "$ETC"')
