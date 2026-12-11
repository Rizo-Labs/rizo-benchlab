"""Agent-facing API (/api/agent/v1/*). Every agent payload is untrusted: sizes are bounded, structures validated and
values type-checked before anything is stored. Agents can submit data only; nothing here executes anything."""
import asyncio
import hashlib
import json
import math
import os
import re
import secrets
import sqlite3
import time

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from benchcore import benchmarks, protocol

from . import config, db, scheduler

router = APIRouter(prefix="/api/agent/v1")

_master = None
_enroll_hits = {}


def master_key():
    """32-byte server secret from which every agent credential is derived. Created on first start if absent."""
    global _master
    if _master is None:
        p = config.SECRETS_DIR / "master.key"
        if not p.exists():
            config.SECRETS_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(secrets.token_bytes(32))
        data = p.read_bytes()
        if len(data) != 32:
            raise RuntimeError(f"{p} must contain exactly 32 bytes")
        _master = data
    return _master


def agent_secret(uid, gen):
    return protocol.derive_secret(master_key(), uid, gen)


class AgentError(Exception):
    """Rendered flat as {"detail": ..., "code": ...} so agents can act on the code (revoked, clock_skew, replay…)."""

    def __init__(self, status, payload):
        super().__init__(payload.get("detail"))
        self.status = status
        self.payload = payload


def deny(code, detail, status=401, **extra):
    return AgentError(status, {"detail": detail, "code": code, **extra})


async def agent_error_handler(request, exc):
    return JSONResponse(exc.payload, status_code=exc.status)


def client_ip(request):
    return getattr(request.state, "client_ip", None) or (request.client.host if request.client else "")


async def authenticate(request: Request):
    """Verify the RB1 signature, timestamp window and nonce. Returns (host_row, parsed_body)."""
    body = await request.body()
    if len(body) > config.MAX_BODY_BYTES:
        raise deny("too_large", "request body too large", 413)
    hdr = protocol.parse(request.headers.get("authorization", ""))
    if not hdr:
        raise deny("unauthenticated", "missing or malformed agent signature")
    now = time.time()
    if abs(now - hdr["ts"]) > protocol.MAX_SKEW:
        raise deny("clock_skew", "request timestamp outside the permitted window; check the agent's clock", server_time=now)
    h = await run_in_threadpool(db.one, "SELECT * FROM hosts WHERE uid=?", (hdr["id"],))
    if not h:
        raise deny("unknown_agent", "unknown agent")
    if h["revoked"] or h["removed"]:
        raise deny("revoked", "agent credential has been revoked")
    path = request.url.path
    ok_gen = None
    for gen in filter(None, (h["cred_gen"], h["cred_pending"])):
        if protocol.verify(agent_secret(h["uid"], gen), request.method, path, body, hdr):
            ok_gen = gen
            break
    if ok_gen is None:
        raise deny("bad_signature", "invalid agent signature")
    try:
        await run_in_threadpool(db.execute, "INSERT INTO agent_nonces(nonce, expires) VALUES(?,?)",
                                (f"{h['uid']}:{hdr['nonce']}", hdr["ts"] + 2 * protocol.MAX_SKEW))
    except sqlite3.IntegrityError:
        raise deny("replay", "replayed request rejected")
    if h["cred_pending"] and ok_gen == h["cred_pending"]:
        # First request signed with the rotated secret: the old one stops working from now on.
        await run_in_threadpool(db.execute, "UPDATE hosts SET cred_gen=cred_pending, cred_pending=NULL WHERE id=?", (h["id"],))
        await run_in_threadpool(db.audit, f"agent:{h['uid']}", "credential.rotated", h["id"], {"generation": ok_gen})
        h["cred_gen"], h["cred_pending"] = ok_gen, None
    try:
        payload = json.loads(body) if body else {}
    except ValueError:
        raise deny("bad_json", "body is not valid JSON", 400)
    if not isinstance(payload, dict):
        raise deny("bad_json", "body must be a JSON object", 400)
    await run_in_threadpool(db.execute, "UPDATE hosts SET last_seen=?, last_ip=? WHERE id=?", (now, client_ip(request), h["id"]))
    return h, payload


def rotation_offer(h):
    if h["cred_pending"]:
        return {"generation": h["cred_pending"], "secret": agent_secret(h["uid"], h["cred_pending"])}
    return None


# ------------------------------------------------------------------ validation helpers
_KEY = re.compile(r"^[A-Za-z0-9_.\-]{1,48}$")


def _str(v, n, default=""):
    return v[:n] if isinstance(v, str) else default


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and abs(v) < 1e15


def _bounded_json(v, limit, what):
    s = json.dumps(v, separators=(",", ":"))
    if len(s) > limit:
        raise deny("too_large", f"{what} exceeds {limit // 1024} KiB", 413)
    return v


def clean_metrics(ms):
    if ms is None:
        return None
    if not isinstance(ms, list) or len(ms) > 64:
        raise deny("bad_result", "metrics must be a list of at most 64 entries", 422)
    out = []
    for m in ms:
        if not isinstance(m, dict) or not isinstance(m.get("key"), str) or not _KEY.match(m["key"]) or not _finite(m.get("value")):
            raise deny("bad_result", "each metric needs a safe key and a finite numeric value", 422)
        out.append({"key": m["key"], "label": _str(m.get("label"), 160, m["key"]), "value": float(m["value"]),
                    "unit": _str(m.get("unit"), 16), "hib": bool(m.get("hib", True))})
    return out


def clean_series(s):
    if s is None:
        return None
    if not isinstance(s, dict) or len(s) > 8:
        raise deny("bad_result", "series must be an object", 422)
    return _bounded_json(s, 256 * 1024, "series")


def clean_test(t, allowed):
    if not isinstance(t, dict) or t.get("test_id") not in allowed:
        raise deny("bad_result", f"unexpected test {str(t.get('test_id') if isinstance(t, dict) else t)[:40]!r}", 422)
    st = t.get("status")
    if st not in scheduler.TEST_STATES:
        raise deny("bad_result", "invalid test status", 422)
    cmds = t.get("commands") or []
    if not isinstance(cmds, list) or len(cmds) > 64:
        raise deny("bad_result", "commands must be a list", 422)
    notes = t.get("notes") or []
    if not isinstance(notes, list) or len(notes) > 12:
        raise deny("bad_result", "notes must be a list", 422)
    params = t.get("params") or {}
    if not isinstance(params, dict):
        raise deny("bad_result", "params must be an object", 422)
    power = t.get("power")
    if power is not None and not (isinstance(power, dict) and _finite(power.get("avg_w"))):
        power = None
    return {"test_id": t["test_id"], "status": st, "started": scheduler._num(t.get("started")),
            "finished": scheduler._num(t.get("finished")), "error": _str(t.get("error"), 1000) or None,
            "metrics": clean_metrics(t.get("metrics")) if st == "done" else None,
            "series": clean_series(t.get("series")) if st == "done" else None,
            "commands": [_str(c, 600) for c in cmds], "notes": [_str(n, 400) for n in notes],
            "params": _bounded_json(params, 16 * 1024, "params"), "tool_version": _str(t.get("tool_version"), 120) or None,
            "workload_v": int(t["workload_v"]) if isinstance(t.get("workload_v"), int) else None,
            "power": {"source": _str(power.get("source"), 24), "avg_w": float(power["avg_w"]), "basis": _str(power.get("basis"), 120)} if power else None}


def clean_policy(p):
    if not isinstance(p, dict):
        return None
    keep = {}
    for k in ("classification", "production", "max_workers", "allow_saturation", "max_mem_mb", "min_free_mem_mb",
              "max_storage_mb", "min_free_scratch_gb", "max_load_per_cpu", "max_job_seconds", "allowed_categories", "scratch",
              "policy_generation"):
        if k in p:
            keep[k] = p[k]
    # tests the agent reports it can run here (2.6.0+); only known catalogue IDs are kept
    if isinstance(p.get("tests"), list):
        keep["tests"] = [t for t in p["tests"][:256] if isinstance(t, str) and t in benchmarks.TESTS]
    return _bounded_json(keep, 8192, "policy")


# ------------------------------------------------------------------ enrollment
@router.post("/enroll")
async def enroll(request: Request):
    ip = client_ip(request)
    hits = [t for t in _enroll_hits.get(ip, []) if time.time() - t < 60]
    if len(hits) >= 10:
        raise HTTPException(429, "too many enrollment attempts")
    _enroll_hits[ip] = hits + [time.time()]
    body = await request.body()
    if len(body) > config.MAX_BODY_BYTES:
        raise HTTPException(413, "request body too large")
    try:
        p = json.loads(body)
        assert isinstance(p, dict)
    except (ValueError, AssertionError):
        raise HTTPException(400, "body must be a JSON object")
    tok = p.get("token")
    if not isinstance(tok, str) or not re.fullmatch(r"(?:macos\.)?[A-Za-z0-9_\-]{20,100}", tok):
        raise deny("bad_token", "invalid enrollment token")
    inv = p.get("inventory")
    if not isinstance(inv, dict) or not isinstance(inv.get("sections"), list):
        raise HTTPException(422, "inventory missing")
    _bounded_json(inv, 1048576, "inventory")
    policy = clean_policy(p.get("policy"))
    hostname = _str(p.get("hostname"), 64) or "agent"
    return await run_in_threadpool(_enroll_tx, tok, ip, p, inv, policy, hostname)


def _safe_name(s):
    s = re.sub(r"[^A-Za-z0-9._-]", "-", s).strip("-.")[:56]
    return s or "host"


def _enroll_tx(tok, ip, p, inv, policy, hostname):
    now = time.time()
    th = hashlib.sha256(tok.encode()).hexdigest()
    with db.tx() as c:
        t = c.execute("SELECT * FROM enroll_tokens WHERE token_hash=?", (th,)).fetchone()
        if not t or t["revoked"]:
            raise deny("bad_token", "invalid enrollment token")
        if t["used"]:
            raise deny("token_used", "this enrollment token has already been used; generate a new one")
        if t["expires"] < now:
            raise deny("token_expired", "this enrollment token has expired; generate a new one")
        summary = inv.get("summary")
        macos = isinstance(summary, dict) and summary.get("platform") == "macos"
        if tok.startswith("macos.") != macos:
            raise deny("bad_token", "enrollment command is for a different platform")
        uid = "h_" + secrets.token_hex(8)
        klass = t["classification"] or _str(p.get("classification"), 16) or "vm"
        fp = inv.get("fingerprint")
        if t["host_id"]:
            h = c.execute("SELECT * FROM hosts WHERE id=?", (t["host_id"],)).fetchone()
            if not h or h["removed"]:
                raise deny("bad_token", "the host this token re-enrolls no longer exists")
            gen = (h["cred_gen"] or 0) + 1
            c.execute("UPDATE hosts SET uid=?, kind='agent', cred_gen=?, cred_pending=NULL, revoked=NULL, enrolled=?, enabled=1, "
                      "inventory=?, inventory_at=?, policy=?, agent_version=?, machine_hash=?, last_seen=?, last_ip=?, "
                      "agent_state='idle' WHERE id=?",
                      (uid, gen, now, json.dumps(inv), now, db.jd(policy), _str(p.get("agent_version"), 32),
                       _str(p.get("machine_hash"), 64) or None, now, ip, h["id"]))
            hid, name = h["id"], h["name"]
            _record_change(c, hid, db.jl(h["fingerprint"]), fp, now, reason="re-enrolled")
        else:
            base = _safe_name(t["name"] or hostname)
            name, n = base, 2
            while c.execute("SELECT 1 FROM hosts WHERE name=?", (name,)).fetchone():
                name, n = f"{base}-{n}", n + 1
            gen = 1
            hid = c.execute("INSERT INTO hosts(name,kind,created,uid,display_name,classification,site,grp,parent_id,enabled,"
                            "cred_gen,enrolled,last_seen,last_ip,agent_version,agent_state,machine_hash,policy,inventory,"
                            "inventory_at,fingerprint) VALUES(?,?,?,?,?,?,?,?,?,1,?,?,?,?,?,?,?,?,?,?,?)",
                            (name, "agent", now, uid, t["name"] or hostname, klass, t["site"], t["grp"], t["parent_id"], gen,
                             now, now, ip, _str(p.get("agent_version"), 32), "idle", _str(p.get("machine_hash"), 64) or None,
                             db.jd(policy), json.dumps(inv), now, db.jd(fp))).lastrowid
            if fp:
                c.execute("INSERT INTO host_changes(host_id,at,diff,fingerprint) VALUES(?,?,?,?)",
                          (hid, now, json.dumps({"_event": "enrolled"}), json.dumps(fp)))
        c.execute("UPDATE enroll_tokens SET used=?, used_by=?, used_ip=? WHERE id=?", (now, hid, ip, t["id"]))
        c.execute("INSERT INTO audit(at,actor,action,target,detail) VALUES(?,?,?,?,?)",
                  (now, f"agent:{uid}", "host.enrolled", str(hid), json.dumps({"ip": ip, "token_id": t["id"], "name": name})))
    scheduler.bump()
    return {"agent_id": uid, "secret": agent_secret(uid, gen), "generation": gen, "host_id": hid, "name": name,
            "poll_wait_s": config.POLL_MAX_WAIT_S}


def _record_change(c, hid, old, new, now, reason=None):
    if not new:
        return
    if old == new and not reason:
        return
    diff = {k: {"from": (old or {}).get(k), "to": new.get(k)} for k in set(new) | set(old or {}) if (old or {}).get(k) != new.get(k)}
    if reason:
        diff["_event"] = reason
    if old is not None and not [k for k in diff if not k.startswith("_")] and not reason:
        return
    c.execute("INSERT INTO host_changes(host_id,at,diff,fingerprint) VALUES(?,?,?,?)", (hid, now, json.dumps(diff), json.dumps(new)))
    c.execute("UPDATE hosts SET fingerprint=? WHERE id=?", (json.dumps(new), hid))


# ------------------------------------------------------------------ poll / heartbeat
@router.post("/poll")
async def poll(request: Request):
    h, p = await authenticate(request)
    state = p.get("status") if p.get("status") in ("idle", "busy", "unavailable") else "idle"
    hb = {"loadavg": p.get("loadavg") if isinstance(p.get("loadavg"), list) else None,
          "cpu_busy_pct": p.get("cpu_busy_pct") if _finite(p.get("cpu_busy_pct")) else None,
          "mem_available_kib": p.get("mem_available_kib") if _finite(p.get("mem_available_kib")) else None,
          "pending_results": p.get("pending_results") if isinstance(p.get("pending_results"), int) else None,
          "running": p.get("running") if isinstance(p.get("running"), int) else None, "at": time.time()}
    policy = clean_policy(p.get("policy"))
    await run_in_threadpool(db.execute, "UPDATE hosts SET agent_state=?, heartbeat=?, agent_version=?, policy=COALESCE(?, policy), "
                            "machine_hash=COALESCE(?, machine_hash) WHERE id=?",
                            (state, json.dumps(hb), _str(p.get("agent_version"), 32) or h["agent_version"], db.jd(policy),
                             _str(p.get("machine_hash"), 64) or None, h["id"]))
    wait = max(0, min(int(p.get("wait") or 0) if isinstance(p.get("wait"), int) else 0, config.POLL_MAX_WAIT_S))
    resp = {"server_time": time.time(), "rotate": rotation_offer(h), "inventory_requested": not h["inventory"]}
    if p.get("running"):
        return resp   # an agent busy with a job is never given another
    end = time.time() + wait
    marker, last_try = None, 0.0
    while True:
        if marker != scheduler.change_marker() or time.time() - last_try > 5:
            marker, last_try = scheduler.change_marker(), time.time()
            job = await run_in_threadpool(scheduler.claim, h["id"])
            if job:
                await run_in_threadpool(db.audit, f"agent:{h['uid']}", "run.dispatched", job["run_id"], None)
                resp["job"] = job
                return resp
        if time.time() >= end or await request.is_disconnected():
            return resp
        await asyncio.sleep(0.5)


@router.post("/inventory")
async def post_inventory(request: Request):
    h, p = await authenticate(request)
    inv = p.get("inventory")
    if not isinstance(inv, dict) or not isinstance(inv.get("sections"), list) or not isinstance(inv.get("summary"), dict):
        raise HTTPException(422, "inventory must include sections and summary")
    _bounded_json(inv, 1048576, "inventory")
    await run_in_threadpool(_store_inventory, h, inv)
    return {"ok": True}


def _store_inventory(h, inv):
    now = time.time()
    with db.tx() as c:
        row = c.execute("SELECT fingerprint FROM hosts WHERE id=?", (h["id"],)).fetchone()
        c.execute("UPDATE hosts SET inventory=?, inventory_at=? WHERE id=?", (json.dumps(inv), now, h["id"]))
        fp = inv.get("fingerprint") if isinstance(inv.get("fingerprint"), dict) else None
        if fp is not None:
            _bounded_json(fp, 32768, "fingerprint")
            _record_change(c, h["id"], db.jl(row["fingerprint"]), fp, now)


# ------------------------------------------------------------------ job progress and results
@router.post("/jobs/{run_id}/progress")
async def job_progress(run_id: int, request: Request):
    h, p = await authenticate(request)
    r = await run_in_threadpool(scheduler.progress, h["id"], run_id, p)
    if r is None:
        raise HTTPException(404, "no such run for this agent")
    r["rotate"] = rotation_offer(h)
    return r


@router.post("/jobs/{run_id}/result")
async def job_result(run_id: int, request: Request):
    h, p = await authenticate(request)
    return await run_in_threadpool(ingest_result, h, run_id, p)


def ingest_result(h, run_id, p):
    status = p.get("status")
    if status not in scheduler.AGENT_FINAL:
        raise HTTPException(422, "invalid final status")
    lease = _str(p.get("lease"), 64)
    run = db.one("SELECT * FROM runs WHERE id=?", (run_id,))
    if not run or run["host_id"] != h["id"]:
        raise HTTPException(404, "no such run for this agent")
    if run["lease"] != lease:
        raise HTTPException(409, "stale lease: this run was not leased to the submitting agent session")
    if run["result_at"]:
        return {"ok": True, "duplicate": True, "status": run["status"]}
    allowed = set(json.loads(run["config"])["tests"])
    tests = p.get("tests") if isinstance(p.get("tests"), list) else []
    if len(tests) > len(allowed):
        raise HTTPException(422, "more tests than the job contained")
    clean = [clean_test(t, allowed) for t in tests]
    env = p.get("env") if isinstance(p.get("env"), dict) else {}
    _bounded_json(env, 512 * 1024, "env")
    snap = p.get("snapshot") if isinstance(p.get("snapshot"), dict) else None
    if snap is not None:
        _bounded_json(snap, 512 * 1024, "snapshot")
    err = _str(p.get("error"), 1000) or None
    final = status
    if status == "rejected":
        final, err = "failed", f"Refused by the host's local safety policy: {err}"
    late = run["status"] in ("interrupted", "cancelled") and run["finished"] is not None
    if late:
        err = (err + "; " if err else "") + "result delivered after the server had marked the run " + run["status"]
    powers = [t["power"]["avg_w"] for t in clean if t.get("power")]
    run_power = {"rapl": {"avg_w": sum(powers) / len(powers), "tests": len(powers), "kind": "measured-partial",
                          "basis": "RAPL CPU package + DRAM energy counters (excludes PSU, fans, disks)"}} if powers else None
    now = time.time()
    with db.tx() as c:
        cur = c.execute("SELECT result_at, lease, power, dispatched FROM runs WHERE id=?", (run_id,)).fetchone()
        if cur["result_at"]:
            return {"ok": True, "duplicate": True}
        # Actual start = earliest start the agent reports (a short job can finish before its first progress report
        # reaches the server), clamped to [dispatch time, now] because agent clocks are only trusted within the skew window.
        starts = [x for x in [scheduler._num(p.get("started"))] + [t["started"] for t in clean] if x]
        started = min(max(min(starts), cur["dispatched"] or 0), now) if starts else None
        merged = db.jl(cur["power"], {}) or {}    # keep BMC/wall readings recorded during the run alongside RAPL
        if run_power:
            merged.update(run_power)
        for t in clean:
            c.execute("UPDATE run_tests SET status=?, started=?, finished=?, error=?, metrics=?, series=?, commands=?, notes=?, "
                      "params=?, tool_version=?, workload_v=COALESCE(?, workload_v), power=? WHERE run_id=? AND test_id=?",
                      (t["status"], t["started"], t["finished"], t["error"], db.jd(t["metrics"]), db.jd(t["series"]),
                       json.dumps(t["commands"]), json.dumps(t["notes"]), json.dumps(t["params"]), t["tool_version"],
                       t["workload_v"], db.jd(t["power"]), run_id, t["test_id"]))
        c.execute("UPDATE run_tests SET status=CASE WHEN ?='cancelled' THEN 'cancelled' ELSE 'interrupted' END "
                  "WHERE run_id=? AND status IN ('queued','running')", (final, run_id))
        c.execute("UPDATE runs SET status=?, finished=?, started=CASE WHEN ? IS NOT NULL AND (started IS NULL OR ? < started) THEN ? "
                  "ELSE started END, error=?, env=?, snapshot=COALESCE(snapshot, ?), "
                  "progress=CASE WHEN ? IN ('done','partial') THEN 1.0 ELSE progress END, current_step='', result_at=?, "
                  "power=? WHERE id=?",
                  (final, scheduler._num(p.get("finished")) or now, started, started, started, err, json.dumps(env),
                   db.jd(snap), final, now, db.jd(merged or None), run_id))
        c.execute("UPDATE hosts SET agent_state=? WHERE id=?", ("unavailable" if final == "unavailable" else "idle", h["id"]))
        c.execute("INSERT INTO audit(at,actor,action,target,detail) VALUES(?,?,?,?,?)",
                  (now, f"agent:{h['uid']}", "run.result", str(run_id), json.dumps({"status": final})))
    scheduler.bump()
    return {"ok": True, "status": final}
