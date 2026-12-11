"""Admin CLI: python -m benchlab.cli serve|migrate|backup|create-admin|reset-password."""
import argparse
import os
import secrets
import sys
import time

from . import auth, config, db


def _handover(username, password):
    fd = os.open(config.HANDOVER_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(f"BenchLab administrator credential (generated)\nusername: {username}\npassword: {password}\n"
                "Change it after first login (Settings > Account), then delete this file.\n")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="benchlab")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("create-admin", "reset-password"):
        p = sub.add_parser(name)
        p.add_argument("--username", default="admin")
        p.add_argument("--password-file", help="read password from file instead of generating one")
        p.add_argument("--stdout", action="store_true",
                       help="print the generated password once on this terminal instead of writing ADMIN-HANDOVER.txt")
    sub.add_parser("serve")
    sub.add_parser("windows-tls-check", help="print a token-free Windows PowerShell check of the bootstrap TLS pin against this server")
    sub.add_parser("migrate", help="apply schema migrations (takes a pre-migration backup) and exit")
    b = sub.add_parser("backup", help="online consistent SQLite backup")
    b.add_argument("--dest", help="target file (default BACKUP_DIR/benchlab-<ts>.db)")
    b.add_argument("--keep", type=int, default=30, help="keep this many scheduled backups")
    e = sub.add_parser("enroll-command", help="print a one-time agent install command (for piping straight to a target's shell)")
    e.add_argument("--name", default="")
    e.add_argument("--class", dest="classification", default="vm", choices=["physical", "vm", "container", "standalone"])
    e.add_argument("--platform", choices=["linux", "windows", "macos"], default="linux")
    e.add_argument("--group", default="")
    e.add_argument("--parent-id", type=int)
    e.add_argument("--host-id", type=int, help="re-enrol this existing host record")
    e.add_argument("--minutes", type=int, default=config.TOKEN_DEFAULT_MIN,
                   help="token lifetime (default: BENCHLAB_TOKEN_MINUTES, 30)")
    e.add_argument("--system-trust", action="store_true", help="target already trusts the CA; omit the embedded certificate")
    r = sub.add_parser("run", help="queue a benchmark run on one or more hosts (same validation as the UI)")
    r.add_argument("--host", action="append", required=True, help="host name or id (repeatable)")
    r.add_argument("--profile", default="quick")
    r.add_argument("--tests", help="comma-separated test ids (default: the profile's)")
    r.add_argument("--label", default="")
    r.add_argument("--mode", default="sequential", choices=["sequential", "parallel"])
    r.add_argument("--max-parallel", type=int, default=2)
    r.add_argument("--confirm-saturation", action="store_true")
    r.add_argument("--confirm-production", action="store_true",
                   help="confirm storage tests on hosts whose local policy says production = yes (as the UI asks)")
    for k in ("duration", "max_threads", "storage_mb", "mem_mb", "stream_mb", "repeats"):
        r.add_argument("--" + k.replace("_", "-"), type=int, dest=k)
    r.add_argument("--wait", action="store_true", help="wait for every run to finish and print its status")
    st = sub.add_parser("status", help="print a run (metrics included) as JSON")
    st.add_argument("run_id", type=int)
    cn = sub.add_parser("cancel", help="cancel a queued or running run")
    cn.add_argument("run_id", type=int)
    an = sub.add_parser("annotate-memory", help="record the owner-supplied physical memory configuration of a run "
                                                "(adds an annotation; measured results are not changed)")
    an.add_argument("run_id", type=int)
    an.add_argument("--dimms", default="", help='e.g. "8 x 8 GB Samsung M393A1G43DB0-CPB 2Rx8 DDR4-2133 RDIMM"')
    an.add_argument("--channels", type=int, help="populated memory channels")
    an.add_argument("--mt-s", type=int, dest="mt_s", help="configured memory speed in MT/s")
    an.add_argument("--source", default="owner")
    an.add_argument("--notes", default="")
    an.add_argument("--clear", action="store_true", help="remove the annotation")
    sub.add_parser("assess-memory", help="print the memory-result qualification of runs as JSON").add_argument("run_id", type=int, nargs="+")
    a = ap.parse_args(argv)
    if a.cmd in ("enroll-command", "reset-password", "backup", "run", "status", "cancel", "annotate-memory", "assess-memory") \
            and not config.DB_PATH.exists():
        # Never create an empty database by accident (e.g. when run without the service environment).
        print(f"error: no database at {config.DB_PATH}; is BENCHLAB_DATA set? (for a packaged install use: sudo benchlab-admin ...)", file=sys.stderr)
        return 2
    if a.cmd == "windows-tls-check":
        from . import hosts
        cmd = hosts.windows_tls_check_command()
        if not cmd:
            print("error: no agent CA configured (BENCHLAB_AGENT_CA_FILE); there is nothing to pin", file=sys.stderr)
            return 1
        print(cmd)
        return 0
    db.init()
    actor = "cli:" + os.environ.get("SUDO_USER", os.environ.get("USER", "local"))
    if a.cmd in ("run", "status", "cancel"):
        return _runs_cmd(a, actor)
    if a.cmd in ("annotate-memory", "assess-memory"):
        return _memory_cmd(a, actor)
    if a.cmd == "enroll-command":
        from fastapi import HTTPException
        from . import hosts
        try:
            r = hosts.issue_token(hosts.TokenBody(name=a.name, classification=a.classification, group=a.group, parent_id=a.parent_id,
                                                  host_id=a.host_id, minutes=a.minutes, system_trust=a.system_trust, platform=a.platform),
                                  "cli:" + os.environ.get("SUDO_USER", os.environ.get("USER", "local")))
        except HTTPException as ex:
            print(f"error: {ex.detail}", file=sys.stderr)
            return 1
        print(r["command"])
        return 0
    if a.cmd == "serve":
        import uvicorn
        uvicorn.run("benchlab.app:app", host=config.HOST, port=config.PORT, log_level="info", proxy_headers=False,
                    server_header=False)
        return 0
    if a.cmd == "migrate":
        print(f"schema version {db.schema_version()}")
        return 0
    if a.cmd == "backup":
        config.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        dest = a.dest or str(config.BACKUP_DIR / time.strftime("benchlab-%Y%m%d-%H%M%S.db"))
        db.backup_to(dest)
        os.chmod(dest, 0o600)
        if not a.dest:
            olds = sorted(config.BACKUP_DIR.glob("benchlab-2*.db"))[:-a.keep] if a.keep > 0 else []
            for o in olds:
                o.unlink()
        print(dest)
        return 0
    pw = open(a.password_file).read().strip() if a.password_file else secrets.token_urlsafe(18)
    if a.cmd == "create-admin":
        if db.one("SELECT 1 FROM users WHERE username=?", (a.username,)):
            print("user exists; use reset-password", file=sys.stderr)
            return 1
        auth.create_user(a.username, pw)
    else:
        auth.set_password(a.username, pw)
    if not a.password_file and a.stdout:
        print(f"username: {a.username}\npassword: {pw}\nShown once. Change it after first sign-in (Settings > Account).")
    elif not a.password_file:
        _handover(a.username, pw)
        print(f"credential written (mode 600) to {config.HANDOVER_FILE}")
    else:
        print("password set from file")
    return 0


def _memory_cmd(a, actor):
    import json as _json
    from . import analysis, memassess
    if a.cmd == "assess-memory":
        out = {}
        for rid in a.run_id:
            r = analysis.load_run(rid)
            out[rid] = memassess.assess(r) if r else None
        print(_json.dumps(out, indent=1))
        return 0
    if not db.one("SELECT 1 FROM runs WHERE id=?", (a.run_id,)):
        print("no such run", file=sys.stderr)
        return 1
    if a.clear:
        analysis.set_annotation(a.run_id, None, actor)
        print(f"annotation removed from run #{a.run_id}")
        return 0
    try:
        ann = memassess.validate_annotation({"dimms": a.dimms, "channels": a.channels, "mt_s": a.mt_s, "source": a.source,
                                             "notes": a.notes})
    except ValueError as e:
        print(f"refused: {e}", file=sys.stderr)
        return 3
    analysis.set_annotation(a.run_id, ann, actor)
    print(_json.dumps({"run": a.run_id, "memory": ann, "theoretical_mbs": memassess.theoretical_mbs(ann)}))
    return 0


def _run_summary(rid):
    r = db.one("SELECT r.id, r.status, r.label, r.profile, r.error, r.created, r.started, r.finished, h.name host "
               "FROM runs r JOIN hosts h ON h.id=r.host_id WHERE r.id=?", (rid,))
    if not r:
        return None
    r["tests"] = [{"test": t["test_id"], "status": t["status"], "error": t["error"],
                   "metrics": {m["key"]: [m["value"], m.get("unit")] for m in (db.jl(t["metrics"], []) or [])}}
                  for t in db.query("SELECT * FROM run_tests WHERE run_id=? ORDER BY seq", (rid,))]
    return r


def _runs_cmd(a, actor):
    import json as _json
    from . import scheduler
    if a.cmd == "status":
        s = _run_summary(a.run_id)
        print(_json.dumps(s, indent=1, default=str) if s else "no such run")
        return 0 if s else 1
    if a.cmd == "cancel":
        st = scheduler.cancel(a.run_id, actor)
        print(st or "no such run")
        return 0 if st else 1
    p = db.one("SELECT * FROM profiles WHERE name=?", (a.profile,))
    if not p:
        print(f"error: unknown profile {a.profile}", file=sys.stderr)
        return 1
    cfg = _json.loads(p["config"])
    if a.tests:
        cfg["tests"] = [t.strip() for t in a.tests.split(",") if t.strip()]
    for k in ("duration", "max_threads", "storage_mb", "mem_mb", "stream_mb", "repeats"):
        if getattr(a, k) is not None:
            cfg[k] = getattr(a, k)
    ids = []
    for h in a.host:
        rows = db.query("SELECT id, name FROM hosts WHERE (id=? OR name=? OR display_name=?) AND removed IS NULL ORDER BY id",
                        (int(h) if h.isdigit() else -1, h, h))
        if h.isdigit() and any(r["id"] == int(h) for r in rows):
            rows = [r for r in rows if r["id"] == int(h)]
        if not rows:
            print(f"error: no such host {h}", file=sys.stderr)
            return 1
        if len(rows) > 1:   # e.g. a reinstalled machine enrolled again under the same name: never guess
            print(f"error: {len(rows)} hosts are named {h} (" + ", ".join(f"#{r['id']} {r['name']}" for r in rows)
                  + "); give the id instead, or remove the stale host", file=sys.stderr)
            return 1
        ids.append(rows[0]["id"])
    try:
        cid, rids = scheduler.create_campaign(ids, a.profile, cfg, label=a.label, mode=a.mode, max_parallel=a.max_parallel,
                                              confirm_saturation=a.confirm_saturation, confirm_production=a.confirm_production,
                                              actor=actor, skip_unavailable=not a.tests)   # a profile spans platforms; --tests is exact
        for rid in rids:
            for t in db.query("SELECT test_id, error FROM run_tests WHERE run_id=? AND status='skipped'", (rid,)):
                print(f"run {rid}: {t['test_id']} {t['error']}", file=sys.stderr)
    except (ValueError, OverflowError) as e:
        print(f"refused: {e}", file=sys.stderr)
        return 3
    db.audit(actor, "runs.create", cid, {"runs": rids, "profile": a.profile, "mode": a.mode, "saturation": a.confirm_saturation,
                                         "production": a.confirm_production})
    print(_json.dumps({"campaign_id": cid, "runs": rids}))
    if not a.wait:
        return 0
    terminal = {"done", "partial", "failed", "cancelled", "timeout", "interrupted", "unavailable"}
    while True:
        rows = [db.one("SELECT status FROM runs WHERE id=?", (i,))["status"] for i in rids]
        if all(x in terminal for x in rows):
            break
        time.sleep(2)
    for i in rids:
        print(_json.dumps(_run_summary(i), default=str))
    return 0 if all(db.one("SELECT status FROM runs WHERE id=?", (i,))["status"] == "done" for i in rids) else 4


if __name__ == "__main__":
    sys.exit(main())
