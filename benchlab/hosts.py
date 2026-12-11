"""Administrator host management: inventory, enrollment tokens and install commands, credentials, lifecycle, and the
agent bundle/installer downloads. Removed hosts are soft-deleted so their benchmark history is never lost."""
import hashlib
import json
import re
import secrets
import shlex
import time
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from benchcore import benchmarks

from . import __version__, auth, config, db, scheduler

router = APIRouter()
CLASSES = ("physical", "vm", "container", "standalone")
MAC_INSTALL = "/agent/macos/install.sh"
MAC_CA = "/Library/RizoBenchLab/etc/ca.pem"


# ------------------------------------------------------------------ serialisation
def host_out(h, detail=False):
    now = time.time()
    inv = db.jl(h.get("inventory"), {}) or {}
    summ = inv.get("summary") or {}
    plat = host_platform(h, summ)
    o = {"id": h["id"], "platform": plat, "name": h["name"], "display_name": h.get("display_name") or h["name"], "kind": h["kind"],
         "uid": h.get("uid"), "classification": h.get("classification") or "unknown", "site": h.get("site") or "",
         "group": h.get("grp") or "", "parent_id": h.get("parent_id"), "enabled": bool(h.get("enabled", 1)),
         "state": scheduler.host_state(h, now), "last_seen": h.get("last_seen"), "enrolled": h.get("enrolled"),
         "revoked": h.get("revoked"), "removed": h.get("removed"), "agent_version": h.get("agent_version"),
         "agent_current": bundle_manifest(plat).get("version"), "summary": summ, "inventory_at": h.get("inventory_at"),
         "limits": scheduler.host_limits(h), "notes": h.get("notes") or "", "created": h.get("created"),
         "heartbeat": db.jl(h.get("heartbeat")), "server_policy": db.jl(h.get("server_policy"), {}) or {},
         "credential_generation": h.get("cred_gen"), "redfish_key": h.get("redfish_key") or "", "rotation_pending": bool(h.get("cred_pending"))}
    stats = db.one("SELECT COUNT(*) n, MAX(finished) last FROM runs WHERE host_id=? AND status IN ('done','partial')", (h["id"],))
    o["runs"], o["last_run_at"] = stats["n"], stats["last"]
    act = db.one("SELECT id, status FROM runs WHERE host_id=? AND status IN ('queued','dispatched','running') ORDER BY id LIMIT 1", (h["id"],))
    o["active_run"] = act
    if h.get("machine_hash"):
        dup = db.one("SELECT COUNT(*) n FROM hosts WHERE machine_hash=? AND id!=? AND removed IS NULL AND revoked IS NULL",
                     (h["machine_hash"], h["id"]))["n"]
        o["duplicate_machine"] = dup > 0
    if detail:
        o["inventory"] = inv
        o["policy"] = db.jl(h.get("policy"), {}) or {}
        o["changes"] = [dict(c, diff=db.jl(c["diff"]), fingerprint=db.jl(c["fingerprint"]))
                        for c in db.query("SELECT * FROM host_changes WHERE host_id=? ORDER BY at DESC LIMIT 100", (h["id"],))]
        o["guests"] = [{"id": g["id"], "name": g["display_name"] or g["name"], "classification": g["classification"]}
                       for g in db.query("SELECT id,name,display_name,classification FROM hosts WHERE parent_id=? AND removed IS NULL", (h["id"],))]
        o["recent_runs"] = db.query("SELECT id, profile, label, status, created, finished FROM runs WHERE host_id=? ORDER BY id DESC LIMIT 15", (h["id"],))
    return o


def get_host(hid):
    h = db.one("SELECT * FROM hosts WHERE id=?", (hid,))
    if not h:
        raise HTTPException(404, "no such host")
    return h


# ------------------------------------------------------------------ list / detail
@router.get("/api/hosts")
def list_hosts(include_removed: bool = False, user=Depends(auth.require_user)):
    rows = db.query("SELECT * FROM hosts " + ("" if include_removed else "WHERE removed IS NULL ") + "ORDER BY COALESCE(display_name,name)")
    return [host_out(h) for h in rows]


@router.get("/api/hosts/{hid}")
def host_detail(hid: int, user=Depends(auth.require_user)):
    return host_out(get_host(hid), detail=True)


class HostEdit(BaseModel):
    display_name: str = Field(min_length=1, max_length=64)
    classification: str = Field(pattern="^(physical|vm|container|standalone|unknown)$")
    site: str = Field(default="", max_length=40)
    group: str = Field(default="", max_length=40)
    parent_id: int | None = None
    notes: str = Field(default="", max_length=1000)
    max_workers: int | None = Field(default=None, ge=1, le=4096)
    allow_saturation: bool = True
    allow_storage: bool = True
    redfish_key: str = Field(default="", max_length=40, pattern=r"^[A-Za-z0-9_.-]*$")


@router.put("/api/hosts/{hid}")
def edit_host(hid: int, b: HostEdit, user=Depends(auth.require_user)):
    h = get_host(hid)
    if b.parent_id is not None:
        if b.parent_id == hid:
            raise HTTPException(422, "a host cannot be its own physical host")
        p = get_host(b.parent_id)
        if p["parent_id"]:
            raise HTTPException(422, "the physical host must not itself be a guest")
        if b.classification == "physical":
            raise HTTPException(422, "a physical host has no parent")
    sp = {"max_workers": b.max_workers, "allow_saturation": b.allow_saturation, "allow_storage": b.allow_storage}
    db.execute("UPDATE hosts SET display_name=?, classification=?, site=?, grp=?, parent_id=?, notes=?, server_policy=?, redfish_key=? "
               "WHERE id=?", (b.display_name, b.classification, b.site.strip(), b.group.strip(), b.parent_id, b.notes, json.dumps(sp),
                              b.redfish_key or None, hid))
    db.audit(user["username"], "host.edit", hid, b.model_dump())
    scheduler.bump()
    return host_out(get_host(hid), detail=True)


@router.post("/api/hosts/{hid}/disable")
def disable_host(hid: int, user=Depends(auth.require_user)):
    get_host(hid)
    db.execute("UPDATE hosts SET enabled=0 WHERE id=?", (hid,))
    db.audit(user["username"], "host.disable", hid)
    scheduler.bump()
    return {"ok": True}


@router.post("/api/hosts/{hid}/enable")
def enable_host(hid: int, user=Depends(auth.require_user)):
    get_host(hid)
    db.execute("UPDATE hosts SET enabled=1 WHERE id=?", (hid,))
    db.audit(user["username"], "host.enable", hid)
    scheduler.bump()
    return {"ok": True}


@router.post("/api/hosts/{hid}/revoke")
def revoke_host(hid: int, user=Depends(auth.require_user)):
    """Immediately invalidates the agent credential. Active runs are cancelled; the agent stops itself on its next
    request (exit code 3, not restarted by systemd). History is kept. Re-enroll with a token for this host."""
    h = get_host(hid)
    if not h["uid"]:
        raise HTTPException(409, "host has no agent credential")
    now = time.time()
    with db.tx() as c:
        c.execute("UPDATE hosts SET revoked=?, cred_pending=NULL WHERE id=?", (now, hid))
        c.execute("UPDATE runs SET status='cancelled', finished=?, error='agent credential revoked' WHERE host_id=? AND status='queued'", (now, hid))
        # The agent can never report again with this credential (it exits on its next request and systemd kills the
        # unit's processes), so active runs are finalised now rather than left for lease expiry.
        for r in c.execute("SELECT id FROM runs WHERE host_id=? AND status IN ('dispatched','running')", (hid,)).fetchall():
            c.execute("UPDATE runs SET status='cancelled', cancel_requested=1, finished=?, error='agent credential revoked while the run "
                      "was active' WHERE id=?", (now, r["id"]))
            c.execute("UPDATE run_tests SET status=CASE WHEN status='running' THEN 'interrupted' ELSE 'cancelled' END "
                      "WHERE run_id=? AND status IN ('queued','running')", (r["id"],))
    db.audit(user["username"], "host.revoke", hid)
    scheduler.bump()
    return {"ok": True}


@router.post("/api/hosts/{hid}/rotate")
def rotate_host(hid: int, user=Depends(auth.require_user)):
    """Stage a new credential generation. It is delivered to the agent inside its next authenticated response; the old
    secret stops working the moment the agent first signs with the new one."""
    h = get_host(hid)
    if not h["uid"] or h["revoked"]:
        raise HTTPException(409, "host has no active agent credential")
    db.execute("UPDATE hosts SET cred_pending=? WHERE id=?", ((h["cred_gen"] or 0) + 1, hid))
    db.audit(user["username"], "host.rotate.requested", hid, {"generation": (h["cred_gen"] or 0) + 1})
    return {"ok": True, "pending_generation": (h["cred_gen"] or 0) + 1}


@router.delete("/api/hosts/{hid}")
def remove_host(hid: int, user=Depends(auth.require_user)):
    """Soft delete: hidden from inventory and scheduling, credential revoked, every run kept for history."""
    h = get_host(hid)
    if db.one("SELECT 1 FROM runs WHERE host_id=? AND status IN ('dispatched','running')", (hid,)):
        raise HTTPException(409, "a run is active on this host; cancel it first")
    now = time.time()
    with db.tx() as c:
        c.execute("UPDATE hosts SET removed=?, revoked=COALESCE(revoked, ?), enabled=0 WHERE id=?", (now, now if h["uid"] else None, hid))
        c.execute("UPDATE runs SET status='cancelled', finished=?, error='host removed' WHERE host_id=? AND status='queued'", (now, hid))
        c.execute("UPDATE hosts SET parent_id=NULL WHERE parent_id=?", (hid,))
    db.audit(user["username"], "host.remove", hid, {"name": h["name"]})
    scheduler.bump()
    return {"ok": True, "runs_kept": db.one("SELECT COUNT(*) n FROM runs WHERE host_id=?", (hid,))["n"]}


@router.post("/api/hosts/{hid}/restore")
def restore_host(hid: int, user=Depends(auth.require_user)):
    get_host(hid)
    db.execute("UPDATE hosts SET removed=NULL WHERE id=?", (hid,))
    db.audit(user["username"], "host.restore", hid)
    return host_out(get_host(hid))


# ------------------------------------------------------------------ enrollment tokens / install command
class TokenBody(BaseModel):
    name: str = Field(default="", max_length=64)
    classification: str = Field(default="vm", pattern="^(physical|vm|container|standalone)$")
    site: str = Field(default="", max_length=40)
    group: str = Field(default="", max_length=40)
    parent_id: int | None = None
    host_id: int | None = None            # re-enroll / reinstall an existing host record
    minutes: int = Field(default=config.TOKEN_DEFAULT_MIN, ge=5, le=1440)
    system_trust: bool = False            # target already trusts the CA: omit the embedded certificate
    platform: str = Field(default="linux", pattern="^(linux|windows|macos)$")


def ca_pem():
    p = Path(config.AGENT_CA_FILE) if config.AGENT_CA_FILE else None
    if p and p.is_file():
        pem = p.read_text()
        if "BEGIN CERTIFICATE" in pem and "PRIVATE KEY" not in pem:
            return pem.strip() + "\n"
    return None


def host_platform(h, summary=None):
    """'linux', 'windows' or 'macos', from the agent's inventory (agents before 2.2.0 are all Linux)."""
    if summary is None:
        summary = (db.jl(h.get("inventory"), {}) or {}).get("summary") or {}
    return summary.get("platform") if summary.get("platform") in ("windows", "macos") else "linux"


def install_command(token, classification="vm", system_trust=False, platform="linux"):
    """One copy-paste command. The CA certificate is embedded so the very first HTTPS request is verified; the token is
    written to a private temporary file rather than passed as an argument (not visible in the process list)."""
    if platform == "windows":
        return windows_install_command(token, classification, system_trust)
    url = config.PUBLIC_URL
    pem = None if system_trust else ca_pem()
    head = "sudo bash -c 'set -euo pipefail; umask 077; d=$(mktemp -d); trap \"rm -rf $d\" EXIT; "
    tok = f"printf %s {token} > $d/token; "
    if pem:
        return (head + "cat > $d/ca.pem <<\"RIZOBENCH_CA\"\n" f"{pem}RIZOBENCH_CA\n" + tok +
                f"curl -fsS --proto =https --tlsv1.2 --cacert $d/ca.pem -o $d/install.sh {url}/agent/install.sh && "
                f"bash $d/install.sh --server {url} --ca $d/ca.pem --token-file $d/token --class {classification}'")
    return (head + tok + f"curl -fsS --proto =https --tlsv1.2 -o $d/install.sh {url}/agent/install.sh && "
            f"bash $d/install.sh --server {url} --token-file $d/token --class {classification}'")


def mac_install_command(token, classification, force=False):
    # The entire program is supplied over stdin, so even the one-time token stays out of process arguments.
    url = shlex.quote(config.PUBLIC_URL)
    fetcher = (config.AGENT_SRC_DIR / "macos" / "fetch.rb").read_text()
    return (
        "sudo /bin/bash -s -- <<'RIZOBENCH_INSTALL'\n"
        "set -euo pipefail\numask 077\nd=$(/usr/bin/mktemp -d)\n"
        'trap \'/bin/rm -f -- "$d/token" "$d/ca.pem" "$d/install.sh" "$d/fetch.rb"; /bin/rmdir "$d"\' EXIT\n'
        f'cat > "$d/ca.pem" <<\'RIZOBENCH_CA\'\n{ca_pem()}RIZOBENCH_CA\n'
        f'cat > "$d/fetch.rb" <<\'RIZOBENCH_FETCH\'\n{fetcher}RIZOBENCH_FETCH\n'
        f'printf "%s\\n" {shlex.quote(token)} > "$d/token"\n'
        f'/usr/bin/env -i /usr/bin/ruby --disable-gems "$d/fetch.rb" "$d/ca.pem" {url}{MAC_INSTALL} "$d/install.sh"\n'
        f'/bin/bash "$d/install.sh" --server {url} --ca-file "$d/ca.pem" --token-file "$d/token" '
        f'--class {classification}{" --force" if force else ""}\n'
        "RIZOBENCH_INSTALL"
    )


def windows_tls_pin():
    """(type name, C# source) of the TLS pin for Windows PowerShell 5.1, which has no --cacert. The source is
    agent/windows/tlspin.cs, which install.ps1 also embeds. The type name carries a digest of the source, so a PowerShell
    session that already loaded another version (an earlier attempt) compiles this one instead of failing or reusing it."""
    src = (config.AGENT_SRC_DIR / "windows" / "tlspin.cs").read_text()
    src = "\n".join(ln for ln in src.splitlines() if not ln.lstrip().startswith("//")) + "\n"
    name = "RbTlsPin" + hashlib.sha256(src.encode()).hexdigest()[:12]
    return name, re.sub(r"\bRbTlsPin\b", name, src)


def windows_tls_check_command():
    """A token-free diagnostic for an (elevated or not) Windows PowerShell 5.1 prompt: runs the TLS pin's fixture
    self-test (agent/windows/tlspin-selftest.cs) and reports how the pre-fix and corrected checks judge this server, with
    the clock, the .NET release and any Rizo certificates already in the Windows stores. It changes nothing on the
    machine. None if no CA is configured (the command then has nothing to pin)."""
    pem = ca_pem()
    if not pem:
        return None
    url = config.PUBLIC_URL
    pin_name, pin_cs = windows_tls_pin()
    test = (config.AGENT_SRC_DIR / "windows" / "tlspin-selftest.cs").read_text()
    test = "\n".join(ln for ln in test.splitlines() if not ln.lstrip().startswith("//")) + "\n"
    test = re.sub(r"\bRbTlsPin\b", pin_name, test)   # the self-test calls the pin under its compiled name
    usings, body = [], []
    for ln in (pin_cs + test).splitlines():   # one compilation unit: every using directive goes first
        (usings if ln.startswith("using ") and ln.endswith(";") else body).append(ln)
    src = "\n".join(sorted(set(usings)) + body) + "\n"
    name = "RbTlsPinSelfTest" + hashlib.sha256(src.encode()).hexdigest()[:12]
    src = re.sub(r"\bRbTlsPinSelfTest\b", name, src)
    return ("& { $ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'; "
            "$sp=[Net.ServicePointManager]::SecurityProtocol; try { [Net.ServicePointManager]::SecurityProtocol='Tls12'\n"
            f"$pem=@'\n{pem}'@\n"
            f"Add-Type -TypeDefinition @'\n{src}'@\n"
            f"$t=[{name}]\n"
            "'BenchLab Windows TLS check (no enrolment token; changes nothing on this computer)'\n"
            "$os=Get-CimInstance Win32_OperatingSystem\n"
            "$net=(Get-ItemProperty 'HKLM:\\SOFTWARE\\Microsoft\\NET Framework Setup\\NDP\\v4\\Full').Release\n"
            "\"Windows: $($os.Caption) build $($os.BuildNumber); PowerShell $($PSVersionTable.PSVersion); .NET Framework release $net\"\n"
            "\"Clock (UTC): $([DateTime]::UtcNow.ToString('u'))\"\n"
            "try { $t::RunFixtures() } catch { \"Fixture checks could not run: $($_.Exception.Message)\" }\n"
            f"$t::Anchors=[{pin_name}]::ParsePem($pem); $t::EnableProbe()\n"
            f"try {{ $null=Invoke-WebRequest -UseBasicParsing {url}/api/health -TimeoutSec 30; $live='request succeeded' }} "
            "catch { $live='request failed: '+$_.Exception.Message } "
            "finally { [Net.ServicePointManager]::ServerCertificateValidationCallback=$null }\n"
            f"\"Live server {url}: $live\"\n"
            "if($t::Ran){ \"  server sent: $($t::Sent)\"; \"  Windows policy errors: $($t::Errors)\"; "
            "\"  pre-fix check:   $(if($t::Old){'REJECTS - '+$t::Old}else{'accepts'})\"; "
            "\"  corrected check: $(if($t::New){'REJECTS - '+$t::New}else{'accepts'})\" } "
            "else { '  the TLS handshake did not reach certificate validation (name resolution, routing or protocol)' }\n"
            # Does Windows already hold the pinned CA or the certificates the server sent (an earlier manual import, a
            # browser exception, a GPO)? Matched by subject, so a look-alike shows up with a different thumbprint.
            "$names=@($t::Anchors | ForEach-Object { $_.Subject }) + @($t::SentSubjects)\n"
            "$held=@(foreach($s in 'LocalMachine\\Root','LocalMachine\\CA','CurrentUser\\Root','CurrentUser\\CA'){ "
            "Get-ChildItem \"Cert:\\$s\" | Where-Object { $names -contains $_.Subject } | ForEach-Object { \"  ${s}: $($_.Subject) ($($_.Thumbprint))\" } })\n"
            "if($held){ 'Already in the Windows certificate stores:'; $held } else { 'The pinned CA and the server chain are not in the Windows certificate stores' }\n"
            "} finally { [Net.ServicePointManager]::ServerCertificateValidationCallback=$null; "
            "[Net.ServicePointManager]::SecurityProtocol=$sp } }")


def windows_install_command(token, classification="standalone", system_trust=False):
    """For an elevated Windows PowerShell 5.1 prompt. Same properties as the Linux command: TLS verified from the first
    request (embedded CA, pinned), token in a private temporary file, installer run with -File (no profile).

    The pin accepts the server only if Windows finds the certificate valid for the host name and its chain, built
    with the intermediates the server sent, ends at the embedded CA. A rejection names its reason. The callback and
    the protocol setting are restored, and the temporary directory removed, whether or not the download succeeds."""
    url = config.PUBLIC_URL
    pem = None if system_trust else ca_pem()
    klass = classification if classification in ("standalone", "physical", "vm") else "standalone"
    head = ("& { $ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'; "
            "$sp=[Net.ServicePointManager]::SecurityProtocol; "
            "$d=Join-Path $env:TEMP ('rizobench-'+[guid]::NewGuid().ToString('N')); New-Item -ItemType Directory $d | Out-Null; "
            "try { [Net.ServicePointManager]::SecurityProtocol='Tls12'; "
            f"[IO.File]::WriteAllText(\"$d\\token\",'{token}'); ")
    fetch = f"Invoke-WebRequest -UseBasicParsing {url}/agent/install.ps1 -OutFile \"$d\\install.ps1\"; "
    ca_arg = ""
    if pem:
        name, cs = windows_tls_pin()
        # Add-Type assigns the callback from C#: Windows PowerShell 5.1 cannot cast a static method group to the delegate.
        fetch = (f"[IO.File]::WriteAllText(\"$d\\ca.pem\",@'\n{pem}'@); "
                 f"Add-Type -TypeDefinition @'\n{cs}'@; "
                 f"[{name}]::Enable([IO.File]::ReadAllText(\"$d\\ca.pem\")); "
                 f"try {{ {fetch}}} catch {{ if ([{name}]::Failure) {{ throw ('TLS verification of {url} failed: '+[{name}]::Failure) }}; throw }} "
                 f"finally {{ [{name}]::Disable() }}; ")
        ca_arg = ' -CaFile "$d\\ca.pem"'
    return (head + fetch +
            f"powershell.exe -NoProfile -ExecutionPolicy Bypass -File \"$d\\install.ps1\" -Server {url} -TokenFile \"$d\\token\"{ca_arg} "
            f"-Class {klass} }} finally {{ [Net.ServicePointManager]::ServerCertificateValidationCallback=$null; "
            "[Net.ServicePointManager]::SecurityProtocol=$sp; Remove-Item -Recurse -Force $d } }")


def issue_token(b: "TokenBody", actor: str):
    """Create a single-use enrolment token (only its hash is stored) and the install command that carries it. Shared by
    the admin API and `benchlab.cli enroll-command`; the plaintext token exists only in the returned command."""
    if b.host_id is not None:
        h = get_host(b.host_id)
        if h["removed"]:
            raise HTTPException(409, "restore the host before re-enrolling it")
        if h.get("uid") and h.get("inventory") and host_platform(h) != b.platform:
            raise HTTPException(409, "use the existing host's platform when re-enrolling")
    if b.parent_id is not None:
        get_host(b.parent_id)
    if b.platform == "macos" and not ca_pem():
        raise HTTPException(409, "macOS enrolment requires a configured private CA")
    if not ca_pem() and not b.system_trust and config.PUBLIC_URL.startswith("https://"):
        raise HTTPException(409, "no CA certificate configured (BENCHLAB_AGENT_CA_FILE); choose 'target already trusts the CA'")
    if not bundle_manifest(b.platform):
        if b.platform == "macos":
            raise HTTPException(503, "the macOS ARM64 agent bundle has not been published")
        raise HTTPException(503, f"the {b.platform} agent bundle has not been built on the server (scripts/build-agent-bundle.sh)")
    if b.platform == "windows" and b.classification == "container":
        raise HTTPException(422, "the Windows agent runs natively: choose standalone, physical or vm")
    tok = ("macos." if b.platform == "macos" else "") + secrets.token_urlsafe(32)
    now = time.time()
    tid = db.execute("INSERT INTO enroll_tokens(token_hash,name,classification,site,grp,parent_id,host_id,created,expires,created_by)"
                     " VALUES(?,?,?,?,?,?,?,?,?,?)",
                     (hashlib.sha256(tok.encode()).hexdigest(), b.name.strip(), b.classification, b.site.strip(), b.group.strip(),
                      b.parent_id, b.host_id, now, now + b.minutes * 60, actor))
    db.audit(actor, "token.create", tid, {"name": b.name, "classification": b.classification, "host_id": b.host_id,
                                          "minutes": b.minutes, "platform": b.platform})
    win = b.platform == "windows"
    command = (mac_install_command(tok, b.classification, force=b.host_id is not None) if b.platform == "macos"
               else install_command(tok, b.classification, b.system_trust, b.platform))
    return {"id": tid, "expires": now + b.minutes * 60, "command": command,
            "platform": b.platform, "upgrade_command": upgrade_command(b.platform), "uninstall_command": uninstall_command(b.platform),
            "note": "Shown once. Single use; expires automatically. " +
                    ("Paste into Windows PowerShell opened with Run as administrator." if win else
                     "Run the command as an administrator on the target.")}


@router.post("/api/enroll-tokens")
def create_token(b: TokenBody, user=Depends(auth.require_user)):
    return issue_token(b, user["username"])


WIN_CURRENT = r"C:\Program Files\RizoBench\current"


def upgrade_command(platform="linux"):
    url = config.PUBLIC_URL
    if platform == "windows":
        # The installed release's install.ps1 fetches the current win64 manifest itself over its pinned TLS.
        return f'powershell.exe -NoProfile -ExecutionPolicy Bypass -File "{WIN_CURRENT}\\install.ps1" -Server {url} -Upgrade'
    if platform == "macos":
        return (
            "sudo /bin/bash -c 'set -euo pipefail; umask 077; d=$(/usr/bin/mktemp -d); "
            'trap "/bin/rm -f -- $d/install.sh; /bin/rmdir $d" EXIT; '
            f'/usr/bin/env -i /usr/bin/ruby --disable-gems /Library/RizoBenchLab/current/macos/fetch.rb '
            f'{MAC_CA} {url}{MAC_INSTALL} "$d/install.sh"; /bin/bash "$d/install.sh" --server {url} --upgrade\''
        )
    cacert = "--cacert /etc/rizobench-agent/ca.pem " if ca_pem() else ""
    return (f"sudo bash -c 'set -euo pipefail; d=$(mktemp -d); trap \"rm -rf $d\" EXIT; curl -fsS --proto =https --tlsv1.2 {cacert}"
            f"-o $d/install.sh {url}/agent/install.sh && bash $d/install.sh --server {url} --upgrade'")


def uninstall_command(platform="linux"):
    if platform == "windows":
        return f'powershell.exe -NoProfile -ExecutionPolicy Bypass -File "{WIN_CURRENT}\\uninstall.ps1"'
    if platform == "macos":
        return "sudo /Library/RizoBenchLab/current/uninstall.sh"
    return "sudo /opt/rizobench-agent/current/uninstall.sh"


@router.get("/api/enroll-tokens")
def list_tokens(user=Depends(auth.require_user)):
    now = time.time()
    rows = db.query("SELECT id,name,classification,site,grp,host_id,created,expires,used,used_by,used_ip,revoked,created_by "
                    "FROM enroll_tokens ORDER BY id DESC LIMIT 100")
    for r in rows:
        r["state"] = "revoked" if r["revoked"] else "used" if r["used"] else "expired" if r["expires"] < now else "active"
    return rows


@router.delete("/api/enroll-tokens/{tid}")
def revoke_token(tid: int, user=Depends(auth.require_user)):
    db.execute("UPDATE enroll_tokens SET revoked=? WHERE id=? AND used IS NULL", (time.time(), tid))
    db.audit(user["username"], "token.revoke", tid)
    return {"ok": True}


@router.get("/api/agent-admin")
def agent_admin(user=Depends(auth.require_user)):
    hosts = db.query("SELECT * FROM hosts WHERE removed IS NULL AND uid IS NOT NULL")
    m, mw = bundle_manifest(), bundle_manifest("windows")
    outdated = []
    for h in hosts:
        plat = host_platform(h)
        cur = bundle_manifest(plat).get("version")
        if cur and h["agent_version"] != cur:
            outdated.append({"id": h["id"], "name": h["display_name"] or h["name"], "version": h["agent_version"], "platform": plat})
    return {"bundle": m, "bundle_win64": mw or None, "public_url": config.PUBLIC_URL, "ca_configured": bool(ca_pem()),
            "ca_fingerprint": hashlib.sha256((ca_pem() or "").encode()).hexdigest()[:16] if ca_pem() else None,
            "upgrade_command": upgrade_command(), "uninstall_command": uninstall_command(),
            "upgrade_command_windows": upgrade_command("windows"), "uninstall_command_windows": uninstall_command("windows"),
            "outdated": outdated,
            "settings": {"offline_after_s": config.HEARTBEAT_OFFLINE_S, "lease_s": config.LEASE_S, "grace_s": config.LEASE_GRACE_S,
                         "queue_unavailable_s": config.QUEUE_UNAVAILABLE_S, "token_default_min": config.TOKEN_DEFAULT_MIN},
            "audit": db.query("SELECT * FROM audit ORDER BY id DESC LIMIT 60")}


# ------------------------------------------------------------------ agent bundle and installer (public, integrity-checked)
_manifest = {}
MANIFESTS = {"linux": "manifest.json", "windows": "manifest-win64.json"}
BUNDLE_NAME = {"linux": r"rizobench-agent-[0-9A-Za-z.\-]+\.tar\.gz", "windows": r"rizobench-agent-win64-[0-9A-Za-z.\-]+\.zip"}


def bundle_manifest(platform="linux"):
    if platform == "macos":
        try:
            p = config.BUNDLE_DIR / "macos" / "manifest.json"
            m = json.loads(p.read_text())
            if (m.get("platform") == "macos-arm64"
                    and re.fullmatch(r"rizobench-agent-macos-arm64-[0-9A-Za-z.\-]+\.tar\.gz", m.get("file", ""))
                    and re.fullmatch(r"[a-f0-9]{64}", m.get("sha256", ""))
                    and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", m.get("version", ""))
                    and (p.parent / m["file"]).is_file()):
                return m
        except (OSError, ValueError, AttributeError, TypeError):
            pass
        return {}
    p = config.BUNDLE_DIR / MANIFESTS[platform]
    try:
        mt = p.stat().st_mtime
    except OSError:
        return {}
    c = _manifest.setdefault(platform, {"mtime": None, "data": {}})
    if c["mtime"] != mt:
        c["data"], c["mtime"] = json.loads(p.read_text()), mt
    return c["data"]


@router.get("/agent/install.sh", response_class=PlainTextResponse)
def installer():
    m = bundle_manifest()
    if not m:
        raise HTTPException(503, "agent bundle not built")
    tpl = (config.AGENT_SRC_DIR / "install.sh").read_text()
    return PlainTextResponse(tpl.replace("@@BUNDLE_SHA256@@", m["sha256"]).replace("@@BUNDLE_FILE@@", m["file"])
                             .replace("@@AGENT_VERSION@@", m["version"]).replace("@@SERVER_URL@@", config.PUBLIC_URL),
                             media_type="text/x-shellscript", headers={"Cache-Control": "no-store"})


@router.get("/agent/install.ps1", response_class=PlainTextResponse)
def installer_ps1():
    m = bundle_manifest("windows")
    if not m:
        raise HTTPException(503, "Windows agent bundle not built")
    tpl = (config.AGENT_SRC_DIR / "windows" / "install.ps1").read_text()
    return PlainTextResponse(tpl.replace("@@BUNDLE_SHA256@@", m["sha256"]).replace("@@BUNDLE_FILE@@", m["file"])
                             .replace("@@AGENT_VERSION@@", m["version"]).replace("@@SERVER_URL@@", config.PUBLIC_URL),
                             media_type="text/plain", headers={"Cache-Control": "no-store"})


@router.get("/agent/manifest-win64.json")
def manifest_win64():
    m = bundle_manifest("windows")
    if not m:
        raise HTTPException(404)
    return JSONResponse({k: m[k] for k in ("version", "file", "sha256", "commit")}, headers={"Cache-Control": "no-store"})


@router.get("/agent/uninstall.sh", response_class=PlainTextResponse)
def uninstaller():
    return PlainTextResponse((config.AGENT_SRC_DIR / "uninstall.sh").read_text(), media_type="text/x-shellscript")


@router.get("/agent/bundle/{name}")
def bundle(name: str):
    for plat, mt in (("linux", "application/gzip"), ("windows", "application/zip")):
        m = bundle_manifest(plat)
        if m and name == m.get("file") and re.fullmatch(BUNDLE_NAME[plat], name):
            return FileResponse(config.BUNDLE_DIR / name, media_type=mt)
    raise HTTPException(404)


@router.get("/agent/macos/manifest.json")
def mac_manifest():
    m = bundle_manifest("macos")
    if not m:
        raise HTTPException(503, "macOS agent bundle not published")
    return m


@router.get(MAC_INSTALL, response_class=PlainTextResponse)
def mac_installer():
    m = mac_manifest()
    tpl = (config.AGENT_SRC_DIR / "install-macos.sh").read_text()
    fetcher = (config.AGENT_SRC_DIR / "macos" / "fetch.rb").read_text().rstrip()
    return PlainTextResponse(tpl.replace("@@BUNDLE_SHA256@@", m["sha256"]).replace("@@BUNDLE_FILE@@", m["file"])
                             .replace("@@AGENT_VERSION@@", m["version"]).replace("@@SERVER_URL@@", config.PUBLIC_URL)
                             .replace("@@MACOS_FETCH_RUBY@@", fetcher),
                             media_type="text/x-shellscript", headers={"Cache-Control": "no-store"})


@router.get("/agent/macos/bundles/{name}")
def mac_bundle(name: str):
    if name != bundle_manifest("macos").get("file"):
        raise HTTPException(404)
    return FileResponse(config.BUNDLE_DIR / "macos" / name, media_type="application/gzip")
