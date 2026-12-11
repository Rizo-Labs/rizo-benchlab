"""rizobench agent entry point.

    python3 -m rizobench_agent run                 # the service (rizobench-agent.service)
    python3 -m rizobench_agent enroll --server URL --ca FILE --token-file FILE
    python3 -m rizobench_agent status [--wait-heartbeat 60]
    python3 -m rizobench_agent privileged-inventory   # root-only helper (rizobench-inventory.service)
    python3 -m rizobench_agent power-sampler          # root-only RAPL sampler (rizobench-power.service, optional)

The agent only ever makes outbound HTTPS requests. It executes nothing except the fixed catalogue in benchcore.
"""
import argparse
import hashlib
import json
import os
import platform
import random
import signal
import sys
import threading
import time
from pathlib import Path

from benchcore import benchmarks, inventory

from . import AGENT_VERSION, PROTOCOL, state
from .client import ApiError, Client, Unreachable
from .executor import JobRunner, interrupted_result
from .policy import HostBusy, Policy, PolicyError

EXIT_REVOKED = 3          # RestartPreventExitStatus (and the Windows service host): a revoked agent stays stopped
PKG_ROOT = Path(__file__).resolve().parent.parent
WINDOWS = os.name == "nt"
PLATFORM = "windows" if WINDOWS else "macos" if sys.platform == "darwin" else "linux"


def paths():
    if WINDOWS:
        # C:\ProgramData\RizoBench\{etc,state,scratch}; etc is Administrators-writable, read-only to the service account.
        # There are no privileged helpers on Windows (SMBIOS is readable unprivileged), so priv files live in state.
        base = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "RizoBench"
        etc = Path(os.environ.get("RIZOBENCH_ETC", str(base / "etc")))
        st = Path(os.environ.get("RIZOBENCH_STATE", str(base / "state")))
        return {"etc": etc, "policy": etc / "policy.conf", "ca": etc / "ca.pem", "config": etc / "agent.conf",
                "state_dir": st, "credential": st / "credential.json", "state": st / "state.json", "spool": st / "spool",
                "priv_inventory": st / "privileged-inventory.json", "power": st / "power.json",
                "bin": Path(os.environ.get("RIZOBENCH_BIN", str(PKG_ROOT / "bin")))}
    etc = Path(os.environ.get("RIZOBENCH_ETC", "/etc/rizobench-agent"))
    st = Path(os.environ.get("RIZOBENCH_STATE", "/var/lib/rizobench-agent"))
    # Written by the root helpers; root-owned and only readable by the agent, so root never writes into a directory the
    # unprivileged benchmark account controls.
    priv = Path(os.environ.get("RIZOBENCH_PRIV", "/var/lib/rizobench-agent-root"))
    return {"etc": etc, "policy": etc / "policy.conf", "ca": etc / "ca.pem", "config": etc / "agent.conf",
            "state_dir": st, "credential": st / "credential.json", "state": st / "state.json", "spool": st / "spool",
            "priv_inventory": priv / "privileged-inventory.json", "power": priv / "power.json",
            "bin": Path(os.environ.get("RIZOBENCH_BIN", str(PKG_ROOT / "bin")))}


def log(msg):
    print(f"rizobench-agent: {msg}", flush=True)


def machine_hash():
    if WINDOWS:
        from benchcore.winplat import machine_guid
        mid = (machine_guid() or "").strip().lower()
        return hashlib.sha256(f"rizobench:win:{mid}".encode()).hexdigest()[:32] if mid else None
    if sys.platform == "darwin":
        from benchcore.darwin import machine_id
        mid = machine_id()
    else:
        try:
            mid = Path("/etc/machine-id").read_text().strip()
        except OSError:
            mid = ""
    return hashlib.sha256(f"rizobench:{mid}".encode()).hexdigest()[:32] if mid else None


def load_credential(P):
    return json.loads(Path(P["credential"]).read_text())


def save_credential(P, cred):
    state._atomic_write(P["credential"], cred, 0o600)


def make_client(P, cred=None):
    cred = cred or load_credential(P)
    ca = str(P["ca"]) if Path(P["ca"]).exists() else None
    if sys.platform == "darwin" and not ca:
        raise ValueError("the macOS agent requires its enrolled private CA file")
    return Client(cred["server"], ca_file=ca, agent_id=cred["agent_id"], secret=cred["secret"]), cred


# ------------------------------------------------------------------ enrollment
def cmd_enroll(a):
    P = paths()
    if Path(P["credential"]).exists() and not a.force:
        print("already enrolled (credential present); use --force to replace it", file=sys.stderr)
        return 0
    token = Path(a.token_file).read_text().strip() if a.token_file else os.environ.get("RIZOBENCH_TOKEN", "").strip()
    if not token:
        print("no enrollment token supplied", file=sys.stderr)
        return 2
    if sys.platform == "darwin" and not a.ca:
        print("macOS enrollment requires a private CA file", file=sys.stderr)
        return 2
    pol = Policy.load(P["policy"])
    inv = inventory.collect(priv_file=P["priv_inventory"], scratch_dirs=pol.scratch, power_file=P["power"], bin_dir=P["bin"],
                            gpu_enabled="gpu" in pol.d["allowed_categories"])
    c = Client(a.server, ca_file=a.ca)
    try:
        r = c.request("POST", "/api/agent/v1/enroll", {
            "token": token, "agent_version": AGENT_VERSION, "protocol": PROTOCOL, "machine_hash": machine_hash(),
            "hostname": platform.node(), "platform": PLATFORM, "classification": pol.d["classification"], "inventory": inv,
            "policy": dict(pol.public(), tests=benchmarks.advertised_tests(P["bin"]))}, signed=False)
    except ApiError as e:
        print(f"enrollment refused: {e.detail}", file=sys.stderr)
        return 4
    except Unreachable as e:
        print(f"enrollment failed: {e}", file=sys.stderr)
        return 5
    Path(P["state_dir"]).mkdir(parents=True, exist_ok=True)
    save_credential(P, {"server": a.server, "agent_id": r["agent_id"], "secret": r["secret"], "generation": r["generation"],
                        "host_id": r["host_id"], "enrolled_at": time.time()})
    print(f"enrolled as {r['agent_id']} (host #{r['host_id']} '{r['name']}')")
    return 0


# ------------------------------------------------------------------ service
class Agent:
    def __init__(self):
        self.P = paths()
        Path(self.P["spool"]).mkdir(parents=True, exist_ok=True)
        self.stop = threading.Event()
        self.runner = None
        self.inventory_due = 0.0
        self.backoff = 2.0
        self.load_policy()

    def load_policy(self):
        facts = inventory.host_facts()
        self.policy = Policy.load(self.P["policy"], logical=facts["logical_cpus"], mem_total_kib=facts["mem_total_kib"])
        self.tests = benchmarks.advertised_tests(self.P["bin"])   # reported with every poll; the server dispatches only these
        for d in self.policy.scratch.values():
            Path(d).mkdir(parents=True, exist_ok=True)

    def client(self):
        self.c, self.cred = make_client(self.P)
        return self.c

    # -- helpers
    def heartbeat_payload(self, status):
        facts = inventory.host_facts()
        load = inventory.load_sample()
        return {"status": status, "agent_version": AGENT_VERSION, "protocol": PROTOCOL, "loadavg": load.get("loadavg"),
                "cpu_busy_pct": load.get("cpu_busy_pct"), "platform": PLATFORM,
                "mem_available_kib": facts["mem_available_kib"], "machine_hash": machine_hash(),
                "policy": dict(self.policy.public(), tests=self.tests), "running": self.runner.run_id if self.runner else None,
                "pending_results": len(state.pending_results(self.P))}

    def handle_auth_error(self, e):
        if e.status == 401 and (e.body.get("code") == "revoked"):
            log("credential revoked by the central server; stopping (re-enroll to resume)")
            state.update(self.P, lambda s: s.__setitem__("revoked_at", time.time()))
            # launchd uses SuccessfulExit=false; systemd uses RestartPreventExitStatus=3.
            sys.exit(0 if sys.platform == "darwin" else EXIT_REVOKED)
        if e.status == 401 and e.body.get("code") == "clock_skew":
            log(f"request rejected: clock skew (server time {e.body.get('server_time')}, local {time.time():.0f}); fix NTP")

    def apply_rotation(self, rot):
        if not rot:
            return
        cred = dict(self.cred, secret=rot["secret"], generation=rot["generation"], rotated_at=time.time())
        save_credential(self.P, cred)
        self.client()
        log(f"credential rotated to generation {rot['generation']}")

    def mark_contact(self):
        state.update(self.P, lambda s: s.update(last_contact=time.time(), last_error=None))
        self.backoff = 2.0

    def mark_error(self, err):
        state.update(self.P, lambda s: s.update(last_error=str(err)[:300], last_error_at=time.time()))

    def sleep_backoff(self):
        self.stop.wait(self.backoff + random.uniform(0, self.backoff / 2))
        self.backoff = min(60.0, self.backoff * 2)

    # -- result delivery (idempotent; spooled until acknowledged)
    def flush_results(self):
        for p, res in state.pending_results(self.P):
            try:
                self.c.request("POST", f"/api/agent/v1/jobs/{res['run_id']}/result", res, timeout=60)
                state.clear_job(self.P, res["run_id"])
                log(f"result for run #{res['run_id']} delivered ({res['status']})")
            except ApiError as e:
                if e.status in (400, 404, 409, 410, 422):
                    log(f"result for run #{res['run_id']} rejected permanently ({e.status}: {e.detail}); discarding")
                    state.clear_job(self.P, res["run_id"])
                else:
                    self.handle_auth_error(e)
                    raise

    def send_inventory(self):
        inv = inventory.collect(priv_file=self.P["priv_inventory"], scratch_dirs=self.policy.scratch, power_file=self.P["power"], bin_dir=self.P["bin"],
                                gpu_enabled="gpu" in self.policy.d["allowed_categories"])
        self.c.request("POST", "/api/agent/v1/inventory", {"inventory": inv}, timeout=60)
        self.inventory_due = time.time() + 6 * 3600

    # -- startup recovery
    def recover(self):
        s = state.load(self.P)
        from benchcore.runner import reap_orphans
        killed = reap_orphans(s.get("pgids", []))
        if killed:
            log(f"reaped orphaned benchmark process groups: {killed}")
        cur = s.get("current_job")
        if cur:
            for d in self.policy.scratch.values():
                import shutil
                shutil.rmtree(Path(d) / f"rizobench-job-{int(cur['run_id'])}", ignore_errors=True)
            state.spool_result(self.P, interrupted_result(self.P, cur, "agent restarted while the job was running"))
            log(f"run #{cur['run_id']} was in progress when the agent stopped; reporting it as interrupted")
        state.update(self.P, lambda st: (st.pop("current_job", None), st.__setitem__("pgids", [])))

    # -- job execution
    def execute(self, job):
        facts = dict(inventory.host_facts(), **inventory.load_sample())
        run_id = int(job["run_id"])
        try:
            cfg = self.policy.check_job(job, facts)
        except (PolicyError, HostBusy) as e:
            status = "rejected" if isinstance(e, PolicyError) else "unavailable"
            log(f"run #{run_id} refused locally: {e}")
            res = {"run_id": run_id, "lease": job["lease"], "status": status, "error": str(e), "started": None,
                   "finished": time.time(), "tests": [], "env": {"agent_version": AGENT_VERSION, "policy": self.policy.public()},
                   "snapshot": None}
            state.spool_result(self.P, res)
            return
        self.runner = r = JobRunner(job, cfg, self.policy, self.P, facts)
        state.update(self.P, lambda s: s.__setitem__("current_job", {"run_id": run_id, "lease": job["lease"], "started": time.time()}))
        log(f"run #{run_id} started: {len(cfg['tests'])} tests, {cfg['max_threads']} workers, limit {r.timeout_s}s")
        t = threading.Thread(target=r.run, name=f"job-{run_id}", daemon=True)
        t.start()
        grace = int(job.get("lease_grace_s") or 120)
        last_ack = time.time()
        while t.is_alive():
            t.join(2.0)
            if self.stop.is_set():
                r.abort("agent service stopping", "interrupted")
                continue
            if not t.is_alive():
                break
            try:
                resp = self.c.request("POST", f"/api/agent/v1/jobs/{run_id}/progress", dict(r.progress_payload(), lease=job["lease"]), timeout=15)
                last_ack = time.time()
                if resp.get("cancel"):
                    r.abort("cancelled by an administrator", "cancelled")
                if resp.get("lease_valid") is False:
                    r.abort("the central server no longer holds a lease for this job", "interrupted")
                self.apply_rotation(resp.get("rotate"))
            except ApiError as e:
                self.handle_auth_error(e)
                if e.status in (404, 409, 410):
                    r.abort(f"central server rejected the job lease ({e.detail})", "interrupted")
            except Unreachable as e:
                if time.time() - last_ack > grace:
                    r.abort(f"lost contact with the central server for more than {grace}s; stopped locally", "interrupted")
                else:
                    log(f"progress update failed ({e}); continuing within the {grace}s grace period")
        t.join()
        res = r.result
        state.spool_result(self.P, res)
        state.update(self.P, lambda s: (s.pop("current_job", None), s.__setitem__("pgids", [])))
        try:
            os.unlink(Path(self.P["spool"]) / f"partial-{run_id}.json")
        except FileNotFoundError:
            pass
        self.runner = None
        log(f"run #{run_id} finished: {res['status']}" + (f" ({res['error']})" if res.get("error") else ""))

    def loop(self):
        self.client()
        self.recover()
        log(f"agent {AGENT_VERSION} starting as {self.cred['agent_id']} → {self.cred['server']} "
            f"(classification {self.policy.d['classification']}, max {self.policy.d['max_workers']} workers)")
        while not self.stop.is_set():
            try:
                self.flush_results()
                if time.time() >= self.inventory_due:
                    self.send_inventory()
                resp = self.c.request("POST", "/api/agent/v1/poll", dict(self.heartbeat_payload("idle"), wait=25), timeout=45)
                self.mark_contact()
                self.apply_rotation(resp.get("rotate"))
                if resp.get("inventory_requested"):
                    self.inventory_due = 0
                if resp.get("job"):
                    self.execute(resp["job"])
            except ApiError as e:
                self.handle_auth_error(e)
                log(f"server error: {e}")
                self.mark_error(e)
                self.sleep_backoff()
            except Unreachable as e:
                log(str(e))
                self.mark_error(e)
                self.sleep_backoff()
        # graceful stop: deliver anything spooled if the server is reachable right now
        try:
            self.flush_results()
        except Exception:
            pass


def _is_windows_admin():
    import ctypes
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


def cmd_run(a):
    if WINDOWS:
        if _is_windows_admin() and not os.environ.get("RIZOBENCH_ALLOW_ROOT"):
            print("refusing to run benchmarks with administrator rights; the service runs as NT SERVICE\\RizoBenchAgent",
                  file=sys.stderr)
            return 2
    elif os.geteuid() == 0 and not os.environ.get("RIZOBENCH_ALLOW_ROOT"):
        print("refusing to run benchmarks as root; the service runs as the 'rizobench' account", file=sys.stderr)
        return 2
    agent = Agent()
    def term(signum=None, frame=None):
        agent.stop.set()
        if agent.runner:
            agent.runner.abort("agent service stopping", "interrupted")
    signal.signal(signal.SIGINT, term)
    if WINDOWS:
        # The service host (rizobench-svc.exe) signals a named event on SCM stop; console use falls back to Ctrl+C.
        ev = os.environ.get("RIZOBENCH_STOP_EVENT")
        if ev:
            from benchcore.winjob import watch_stop_event
            if not watch_stop_event(ev, term):
                log(f"stop event {ev!r} could not be opened; service stop will fall back to process termination")
    else:
        signal.signal(signal.SIGTERM, term)
    agent.loop()
    if agent.runner:
        time.sleep(0.5)
    return 0


def cmd_status(a):
    P = paths()
    end = time.time() + (a.wait_heartbeat or 0)
    while True:
        s = state.load(P)
        cred = None
        try:
            cred = load_credential(P)
        except (OSError, ValueError):
            pass
        ok = bool(s.get("last_contact")) and time.time() - s["last_contact"] < 90
        if ok or time.time() >= end:
            break
        time.sleep(2)
    print(json.dumps({"enrolled": bool(cred), "agent_id": (cred or {}).get("agent_id"), "server": (cred or {}).get("server"),
                      "last_contact": s.get("last_contact"), "heartbeat_ok": ok, "last_error": s.get("last_error"),
                      "current_job": s.get("current_job"), "revoked_at": s.get("revoked_at"),
                      "pending_results": len(state.pending_results(P)), "agent_version": AGENT_VERSION}, indent=2))
    return 0 if ok else 1


def cmd_privileged_inventory(a):
    from .privileged import collect
    P = paths()
    data = collect()
    Path(P["priv_inventory"]).parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    state._atomic_write(P["priv_inventory"], data, 0o644)
    print(f"wrote {P['priv_inventory']}: {len(data.get('dimms') or [])} memory devices")
    return 0


def cmd_power_sampler(a):
    from .privileged import power_sampler
    power_sampler(paths()["power"])
    return 0


def cmd_policy_check(a):
    """Validate policy.conf and print the scratch directories (used by the installer to grant write access)."""
    P = paths()
    try:
        pol = Policy.load(P["policy"])
    except (ValueError, OSError) as e:
        print(f"policy error: {e}", file=sys.stderr)
        return 2
    for p in pol.scratch.values():
        print(p)
    return 0


def cmd_policy_migrate(a):
    """Replace a policy.conf that is still the unedited generation-1 default with the generation-2 default (the old file
    is kept as policy.conf.gen1). An edited file is never changed. Run by the installer on upgrade."""
    from .policy import migrate_unmodified
    P = paths()
    done = migrate_unmodified(str(P["policy"]))
    if done:
        print(f"upgraded unedited {done[0]} default policy to generation 2 (previous file kept as {done[1]})")
    else:
        print("local policy kept as it is (edited by an administrator, or already current)")
    return 0


def main(argv=None):
    if sys.platform == "darwin":
        from benchcore.darwin import native_arm64
        if not native_arm64():
            print("this macOS agent requires a native ARM64 runtime", file=sys.stderr)
            return 2
    ap = argparse.ArgumentParser(prog="rizobench-agent")
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("enroll")
    e.add_argument("--server", required=True)
    e.add_argument("--ca")
    e.add_argument("--token-file")
    e.add_argument("--force", action="store_true")
    sub.add_parser("run")
    s = sub.add_parser("status")
    s.add_argument("--wait-heartbeat", type=int, default=0)
    sub.add_parser("privileged-inventory")
    sub.add_parser("power-sampler")
    sub.add_parser("version")
    sub.add_parser("policy-check")
    sub.add_parser("policy-migrate")
    a = ap.parse_args(argv)
    if a.cmd == "version":
        print(AGENT_VERSION)
        return 0
    return {"enroll": cmd_enroll, "run": cmd_run, "status": cmd_status, "privileged-inventory": cmd_privileged_inventory,
            "power-sampler": cmd_power_sampler, "policy-check": cmd_policy_check,
            "policy-migrate": cmd_policy_migrate}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
