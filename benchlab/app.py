"""FastAPI application: REST API + static single-page UI for the central BenchLab platform.

The central server never executes benchmarks. Runs are queued here and leased to enrolled agents (benchlab.agents,
benchlab.scheduler); results come back as validated data.
"""
import ipaddress
import json
import time
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from benchcore import benchmarks

from . import __version__, agents, analysis, auth, browserbench, config, db, hosts, memassess, power, scheduler, value
from .scheduler import ACTIVE, PENDING, TERMINAL


def ui_build():
    """Fingerprint of the files the browser loads. A single-page app keeps the scripts it booted with until it reloads, so
    the UI compares this value across polls and asks for a reload after a deploy. Version numbers alone miss deploys that
    change the UI without a version bump."""
    import hashlib
    h = hashlib.sha256()
    for p in sorted(config.STATIC_DIR.rglob("*")):
        if p.is_file():
            st = p.stat()
            h.update(f"{p.relative_to(config.STATIC_DIR)}\0{st.st_size}\0{st.st_mtime_ns}\n".encode())
    return f"{__version__}+{h.hexdigest()[:12]}"


UI_BUILD = ui_build()


def seed_profiles():
    """Built-in profiles are defined in code and kept in step with it; custom profiles are never touched."""
    for name, (cfg, desc) in benchmarks.BUILTIN_PROFILES.items():
        db.execute("INSERT INTO profiles(name,config,builtin,description) VALUES(?,?,1,?) "
                   "ON CONFLICT(name) DO UPDATE SET config=excluded.config, description=excluded.description WHERE builtin=1",
                   (name, json.dumps(cfg), desc))


@asynccontextmanager
async def lifespan(app):
    db.init()
    seed_profiles()
    agents.master_key()
    scheduler.recover_after_restart()
    scheduler.reaper.start()
    power.collector.start()
    yield
    power.collector.stop()
    scheduler.reaper.stop()


app = FastAPI(title="Rizo BenchLab", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_exception_handler(agents.AgentError, agents.agent_error_handler)


def real_ip(request):
    peer = request.client.host if request.client else ""
    if peer and config.TRUSTED_PROXIES and any(_in(peer, n) for n in config.TRUSTED_PROXIES):
        xff = [x.strip() for x in request.headers.get("x-forwarded-for", "").split(",") if x.strip()]
        for addr in reversed(xff):      # rightmost address not added by a trusted proxy
            if not any(_in(addr, n) for n in config.TRUSTED_PROXIES):
                return addr
    return peer


def _in(ip, net):
    try:
        return ipaddress.ip_address(ip) in ipaddress.ip_network(net, strict=False)
    except ValueError:
        return False


@app.middleware("http")
async def guard(request: Request, call_next):
    ip = real_ip(request)
    request.state.client_ip = ip
    if not auth.client_allowed(ip):
        return JSONResponse({"detail": "client network not permitted"}, status_code=403)
    cl = request.headers.get("content-length")
    if cl and cl.isdigit() and int(cl) > config.MAX_BODY_BYTES:
        return JSONResponse({"detail": "request body too large"}, status_code=413)
    resp = await call_next(request)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Content-Security-Policy"] = "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'"
    if config.COOKIE_SECURE:
        resp.headers["Strict-Transport-Security"] = "max-age=31536000"
    if request.url.path.startswith("/static/"):
        # Native ES modules without hashed filenames: force revalidation so a deployment never mixes old and new modules.
        resp.headers.setdefault("Cache-Control", "no-cache")
    elif request.url.path.startswith("/api/"):
        resp.headers.setdefault("Cache-Control", "no-store")
    return resp


app.include_router(agents.router)
app.include_router(hosts.router)


# ------------------------------------------------------------------ auth
class LoginBody(BaseModel):
    username: str = Field(max_length=64)
    password: str = Field(max_length=256)


@app.post("/api/auth/login")
def api_login(body: LoginBody, request: Request, response: Response):
    tok, u = auth.login(request.state.client_ip, body.username, body.password)
    response.set_cookie(auth.COOKIE, tok, httponly=True, samesite="strict", secure=config.COOKIE_SECURE,
                        max_age=config.SESSION_HOURS * 3600)
    db.audit(u["username"], "login", None, {"ip": request.state.client_ip})
    return {"username": u["username"], "role": u["role"]}


@app.post("/api/auth/logout")
def api_logout(request: Request, response: Response, user=Depends(auth.require_user)):
    auth.logout(request.cookies.get(auth.COOKIE))
    response.delete_cookie(auth.COOKIE)
    return {"ok": True}


@app.get("/api/auth/me")
def api_me(user=Depends(auth.require_user)):
    return {"username": user["username"], "role": user["role"]}


class PwBody(BaseModel):
    current: str = Field(max_length=256)
    new: str = Field(max_length=256)


@app.post("/api/auth/password")
def api_password(body: PwBody, user=Depends(auth.require_user)):
    row = db.one("SELECT pw_hash FROM users WHERE username=?", (user["username"],))
    try:
        auth.ph.verify(row["pw_hash"], body.current)
    except Exception:
        raise HTTPException(403, "current password incorrect")
    try:
        auth.set_password(user["username"], body.new)
    except ValueError as e:
        raise HTTPException(422, str(e))
    db.audit(user["username"], "password.change")
    return {"ok": True}


@app.api_route("/healthz", methods=["GET", "HEAD"], response_class=PlainTextResponse)
def healthz():
    """Reverse-proxy uptime probe (e.g. a load balancer health check): 200 'ok' only if the database answers."""
    try:
        db.schema_version()
    except Exception:
        return PlainTextResponse("db error", status_code=503)
    return PlainTextResponse("ok")


@app.get("/api/health")
def health():
    """Liveness + database check. Unauthenticated; reveals nothing beyond version and counts."""
    try:
        v = db.schema_version()
        n = db.one("SELECT COUNT(*) n FROM hosts WHERE uid IS NOT NULL AND removed IS NULL")["n"]
        users = db.one("SELECT COUNT(*) n FROM users")["n"]
    except Exception as e:
        return JSONResponse({"status": "error", "detail": type(e).__name__}, status_code=503)
    return {"status": "ok", "version": __version__, "schema": v, "agents": n, "bundle": hosts.bundle_manifest().get("version"),
            "bundle_macos": hosts.bundle_manifest("macos").get("version"), "setup_required": users == 0}


# ------------------------------------------------------------------ inventory / catalogue
def _default_host():
    return db.one("SELECT * FROM hosts WHERE removed IS NULL AND inventory IS NOT NULL ORDER BY (uid IS NULL), id LIMIT 1")


@app.get("/api/inventory")
def api_inventory(host_id: int | None = None, user=Depends(auth.require_user)):
    h = db.one("SELECT * FROM hosts WHERE id=?", (host_id,)) if host_id else _default_host()
    if not h:
        return {"host": None, "inventory": None}
    return {"host": {"id": h["id"], "name": h["display_name"] or h["name"], "classification": h["classification"],
                     "state": scheduler.host_state(h)}, "inventory": db.jl(h["inventory"])}


@app.get("/api/benchmarks")
def api_benchmarks(user=Depends(auth.require_user)):
    caps = [scheduler.host_limits(h)["max_workers"] for h in db.query("SELECT * FROM hosts WHERE uid IS NOT NULL AND removed IS NULL")]
    top = max([c for c in caps if c] or [1])
    cat = benchmarks.catalogue()
    return {"tests": [t for t in cat if not t["browser"]], "browser_tests": [t for t in cat if t["browser"]],
            "limits": benchmarks.LIMITS | {"max_threads": [1, top]}, "catalogue_version": benchmarks.CATALOGUE_VERSION,
            "browser_version": benchmarks.WEBBENCH_VERSION}


# ------------------------------------------------------------------ profiles
class ProfileBody(BaseModel):
    name: str = Field(min_length=1, max_length=40, pattern=r"^[A-Za-z0-9 ._-]+$")
    description: str = Field(default="", max_length=200)
    config: dict


def _profile(r):
    cfg = json.loads(r["config"])
    cfg.pop("max_threads", None)   # worker count is per host; profiles do not pin it unless saved with one
    try:
        cfg_v = benchmarks.validate_config(cfg, ncpu_limit=4096)
    except ValueError:
        cfg_v = cfg
    stored = json.loads(r["config"])
    if "max_threads" in stored:
        cfg_v["max_threads"] = stored["max_threads"]
    else:
        cfg_v.pop("max_threads", None)
    return {"name": r["name"], "builtin": bool(r["builtin"]), "description": r["description"], "config": cfg_v,
            "estimated_seconds": benchmarks.estimate_seconds(dict(cfg_v, max_threads=cfg_v.get("max_threads", 4)))}


@app.get("/api/profiles")
def api_profiles(user=Depends(auth.require_user)):
    return [_profile(r) for r in db.query("SELECT * FROM profiles ORDER BY builtin DESC, name")]


@app.put("/api/profiles")
def api_save_profile(body: ProfileBody, user=Depends(auth.require_user)):
    try:
        cfg = benchmarks.validate_config(body.config, ncpu_limit=4096)
    except ValueError as e:
        raise HTTPException(422, str(e))
    if "max_threads" not in body.config:
        cfg.pop("max_threads", None)
    ex = db.one("SELECT builtin FROM profiles WHERE name=?", (body.name,))
    if ex and ex["builtin"]:
        raise HTTPException(409, "built-in profiles are read-only; save under a new name")
    db.execute("INSERT OR REPLACE INTO profiles(name,config,builtin,description) VALUES(?,?,0,?)",
               (body.name, json.dumps(cfg), body.description))
    return _profile(db.one("SELECT * FROM profiles WHERE name=?", (body.name,)))


@app.delete("/api/profiles/{name}")
def api_del_profile(name: str, user=Depends(auth.require_user)):
    ex = db.one("SELECT builtin FROM profiles WHERE name=?", (name,))
    if not ex:
        raise HTTPException(404)
    if ex["builtin"]:
        raise HTTPException(409, "built-in profile")
    db.execute("DELETE FROM profiles WHERE name=?", (name,))
    return {"ok": True}


# ------------------------------------------------------------------ runs
def _test_estimate(test_id, cfg):
    try:
        return round(float(benchmarks.TESTS[test_id]["est"](cfg)), 1)
    except Exception:
        return None




def _host_brief(hid):
    h = db.one("SELECT id,name,display_name,classification,removed FROM hosts WHERE id=?", (hid,))
    return h or {}


def _run_row(r, detail=False):
    r = dict(r)
    r["config"] = json.loads(r["config"])
    r["env"] = db.jl(r.get("env"), {}) or {}
    h = _host_brief(r["host_id"])
    r["host"] = h.get("display_name") or h.get("name")
    r["host_class"] = h.get("classification")
    r["host_removed"] = bool(h.get("removed"))
    r["power"] = db.jl(r.get("power"))
    r["hw_annotation"] = db.jl(r.get("hw_annotation"), {}) or {}
    snap = r.pop("snapshot", None)
    r["has_snapshot"] = bool(snap)
    if detail:
        r["snapshot"] = db.jl(snap)
    r.pop("lease", None)
    tests = db.query("SELECT * FROM run_tests WHERE run_id=? ORDER BY seq", (r["id"],))
    out_tests = []
    for t in tests:
        spec = benchmarks.TESTS.get(t["test_id"], {"title": t["test_id"], "category": "cpu", "tool": "?", "desc": ""})
        o = {"id": t["id"], "test_id": t["test_id"], "title": spec["title"], "category": spec["category"], "status": t["status"],
             "started": t["started"], "finished": t["finished"], "error": t["error"], "metrics": db.jl(t["metrics"], []) or [],
             "tool": spec["tool"], "est_s": _test_estimate(t["test_id"], r["config"]) if t["test_id"] in benchmarks.TESTS else None,
             "workload_v": t.get("workload_v") or 1, "tool_version": t.get("tool_version")}
        if detail:
            o.update(series=db.jl(t["series"], {}) or {}, commands=db.jl(t["commands"], []) or [], params=db.jl(t["params"], {}) or {},
                     description=spec.get("desc", ""), notes=db.jl(t.get("notes"), []) or [], power=db.jl(t.get("power")))
        out_tests.append(o)
    r["tests"] = out_tests
    return r


class RunBody(BaseModel):
    profile: str = Field(max_length=40)
    label: str = Field(default="", max_length=80)
    overrides: dict = Field(default_factory=dict)
    host_ids: list[int] = Field(default_factory=list, max_length=64)
    group: str | None = Field(default=None, max_length=40)
    mode: str = Field(default="sequential", pattern="^(sequential|parallel)$")
    max_parallel: int = Field(default=2, ge=1, le=16)
    confirm_saturation: bool = False
    confirm_production: bool = False
    thread_preset: str | None = Field(default=None, pattern="^(single|physical|logical|max)$")
    skip_unavailable: bool = False


def _targets(host_ids, group):
    ids = list(host_ids)
    if group:
        ids += [h["id"] for h in db.query("SELECT id FROM hosts WHERE grp=? AND removed IS NULL AND uid IS NOT NULL AND revoked IS NULL", (group,))]
    return list(dict.fromkeys(ids))


@app.post("/api/runs")
def api_create_run(body: RunBody, user=Depends(auth.require_user)):
    p = db.one("SELECT * FROM profiles WHERE name=?", (body.profile,))
    if not p:
        raise HTTPException(404, "unknown profile")
    cfg = json.loads(p["config"]) | body.overrides
    ids = _targets(body.host_ids, body.group)
    if not ids:
        raise HTTPException(422, "choose at least one host")
    try:
        cid, rids = scheduler.create_campaign(ids, body.profile, cfg, label=body.label, mode=body.mode,
                                              max_parallel=body.max_parallel, confirm_saturation=body.confirm_saturation,
                                              actor=user["username"], thread_preset=body.thread_preset,
                                              confirm_production=body.confirm_production,
                                              skip_unavailable=body.skip_unavailable)
    except OverflowError as e:
        raise HTTPException(429, str(e))
    except ValueError as e:
        raise HTTPException(422, str(e))
    db.audit(user["username"], "runs.create", cid, {"runs": rids, "profile": body.profile, "mode": body.mode,
                                                    "saturation": body.confirm_saturation, "production": body.confirm_production,
                                                    "thread_preset": body.thread_preset, "skip_unavailable": body.skip_unavailable})
    return {"id": rids[0], "ids": rids, "campaign_id": cid}


@app.get("/api/runs")
def api_runs(limit: int = 100, status: str | None = None, host_id: int | None = None, user=Depends(auth.require_user)):
    limit = max(1, min(limit, 1000))
    where, args = [], []
    if status:
        where.append("status=?")
        args.append(status)
    if host_id:
        where.append("host_id=?")
        args.append(host_id)
    rows = db.query("SELECT * FROM runs " + ("WHERE " + " AND ".join(where) + " " if where else "") + "ORDER BY id DESC LIMIT ?",
                    tuple(args) + (limit,))
    return [_run_row(r) for r in rows]


@app.get("/api/runs/{rid}")
def api_run(rid: int, user=Depends(auth.require_user)):
    r = db.one("SELECT * FROM runs WHERE id=?", (rid,))
    if not r:
        raise HTTPException(404)
    out = _run_row(r, detail=True)
    full = analysis.load_run(rid)
    out["assessment"] = memassess.assess(full) if full else None
    return out


class BrowserRunBody(BaseModel):
    host_id: int | None = None
    device_name: str | None = Field(default=None, max_length=60)
    label: str = Field(default="", max_length=80)
    duration: int = Field(ge=1, le=60)
    power_preference: str = Field(default="default", max_length=20)
    env: dict = Field(default_factory=dict)
    tests: list[dict] = Field(max_length=16)


@app.post("/api/browser-runs")
def api_browser_run(body: BrowserRunBody, user=Depends(auth.require_user)):
    """Store rendering results measured by the GPU page in this user's browser (benchlab/browserbench.py)."""
    return browserbench.store(body.model_dump(), user["username"])


@app.post("/api/runs/{rid}/cancel")
def api_cancel(rid: int, user=Depends(auth.require_user)):
    st = scheduler.cancel(rid, user["username"])
    if st is None:
        raise HTTPException(404)
    return {"status": st}


@app.delete("/api/runs/{rid}")
def api_delete_run(rid: int, user=Depends(auth.require_user)):
    r = db.one("SELECT status FROM runs WHERE id=?", (rid,))
    if not r:
        raise HTTPException(404)
    if r["status"] not in TERMINAL:
        raise HTTPException(409, "cancel the run first")
    db.execute("DELETE FROM runs WHERE id=?", (rid,))
    db.audit(user["username"], "run.delete", rid)
    return {"ok": True}


class PowerBody(BaseModel):
    idle_w: float | None = Field(default=None, ge=0, le=20000)
    load_w: float = Field(ge=0, le=20000)
    notes: str = Field(default="", max_length=300)


@app.put("/api/runs/{rid}/power")
def api_run_power(rid: int, b: PowerBody, user=Depends(auth.require_user)):
    """Record a wall-meter reading taken during this run (measured whole-system power)."""
    r = db.one("SELECT power FROM runs WHERE id=?", (rid,))
    if not r:
        raise HTTPException(404)
    p = db.jl(r["power"], {}) or {}
    p["wall"] = {"idle_w": b.idle_w, "load_w": b.load_w, "notes": b.notes, "kind": "measured", "basis": "wall meter (manual entry)",
                 "entered_by": user["username"], "entered_at": time.time()}
    db.execute("UPDATE runs SET power=? WHERE id=?", (json.dumps(p), rid))
    db.audit(user["username"], "run.power", rid, p["wall"])
    return {"ok": True, "power": p}


class MemoryAnnotationBody(BaseModel):
    dimms: str = Field(default="", max_length=300)
    channels: int | None = Field(default=None, ge=1, le=64)
    mt_s: int | None = Field(default=None, ge=400, le=12800)
    source: str = Field(default="owner", max_length=300)
    notes: str = Field(default="", max_length=300)
    clear: bool = False


@app.put("/api/runs/{rid}/annotation")
def api_run_annotation(rid: int, b: MemoryAnnotationBody, user=Depends(auth.require_user)):
    """Record the physical memory configuration a run was measured with (owner-supplied; a guest cannot see it).
    Adds an annotation used to qualify results; measured values are never changed."""
    if not db.one("SELECT 1 FROM runs WHERE id=?", (rid,)):
        raise HTTPException(404)
    if b.clear:
        ann = analysis.set_annotation(rid, None, user["username"])
    else:
        try:
            mem = memassess.validate_annotation(b.model_dump(exclude={"clear"}))
        except ValueError as e:
            raise HTTPException(400, str(e))
        ann = analysis.set_annotation(rid, mem, user["username"])
    full = analysis.load_run(rid)
    return {"ok": True, "hw_annotation": ann, "assessment": memassess.assess(full)}


@app.get("/api/campaigns")
def api_campaigns(limit: int = 30, user=Depends(auth.require_user)):
    out = []
    for c in db.query("SELECT * FROM campaigns ORDER BY id DESC LIMIT ?", (max(1, min(limit, 200)),)):
        runs = db.query("SELECT r.id, r.status, r.host_id, COALESCE(h.display_name,h.name) host FROM runs r JOIN hosts h ON h.id=r.host_id "
                        "WHERE campaign_id=? ORDER BY seq", (c["id"],))
        out.append(dict(c, config=json.loads(c["config"]), runs=runs))
    return out


@app.get("/api/compare")
def api_compare(ids: str, user=Depends(auth.require_user)):
    try:
        rids = [int(x) for x in ids.split(",") if x][:8]
    except ValueError:
        raise HTTPException(422, "ids must be integers")
    runs_full, rows, diff = analysis.compare(rids)
    detail = {r["id"]: _run_row(db.one("SELECT * FROM runs WHERE id=?", (r["id"],)), detail=True) for r in runs_full}
    return {"runs": [{"id": r["id"], "label": r["label"], "profile": r["profile"], "host": r["host_display"] or r["host"],
                      "host_id": r["host_id"], "host_class": r["host_class"], "status": r["status"], "finished": r["finished"],
                      "config": r["config"], "env": r["env"], "source": r.get("source") or "agent",
                      "snapshot_summary": (r.get("snapshot") or {}).get("summary"), "created": r.get("created"),
                      "started": r.get("started"), "overview": analysis.run_overview(r)} for r in runs_full],
            "rows": rows, "config_diff": diff,
            "series": {str(rid): {t["test_id"]: t["series"] for t in d["tests"] if t.get("series")} for rid, d in detail.items()}}


@app.get("/api/compare/overview")
def api_compare_overview(groups: str = "", ids: str = "", combine: bool = True, user=Depends(auth.require_user)):
    """Concise side-by-side overview. Either `groups` (columns separated by ',', runs of one column joined by '+') or
    `ids` (with combine=true, runs of the same machine configuration share a column). The first column is the
    baseline. At most 8 columns and 16 runs."""
    try:
        if groups:
            cols = [[int(x) for x in g.replace(" ", "+").split("+") if x] for g in groups.split(",") if g]   # an unescaped "+" arrives as a space
        else:
            rids = list(dict.fromkeys(int(x) for x in ids.split(",") if x))[:16]
            cols = analysis.auto_groups(rids) if combine else [[i] for i in rids]
    except ValueError:
        raise HTTPException(422, "run ids must be integers")
    cols = [c for c in cols if c][:8]
    if sum(len(c) for c in cols) > 16:
        raise HTTPException(422, "at most 16 runs")
    return analysis.compare_overview(cols)


@app.get("/api/compare/report", response_class=PlainTextResponse)
def api_compare_report(ids: str, user=Depends(auth.require_user)):
    try:
        rids = [int(x) for x in ids.split(",") if x][:8]
    except ValueError:
        raise HTTPException(422, "ids must be integers")
    return PlainTextResponse(analysis.report_markdown(rids), media_type="text/markdown; charset=utf-8",
                             headers={"Content-Disposition": f"attachment; filename=benchlab-compare-{'-'.join(map(str, rids))}.md"})


@app.get("/api/export")
def api_export(ids: str = "", format: str = "csv", host_id: int | None = None, user=Depends(auth.require_user)):
    if ids:
        try:
            rids = [int(x) for x in ids.split(",") if x][:500]
        except ValueError:
            raise HTTPException(422, "ids must be integers")
    else:
        rids = [r["id"] for r in db.query("SELECT id FROM runs WHERE status IN ('done','partial')" + (" AND host_id=?" if host_id else "")
                                          + " ORDER BY id DESC LIMIT 500", (host_id,) if host_id else ())]
    if format == "json":
        data = [_run_row(db.one("SELECT * FROM runs WHERE id=?", (i,)), detail=True) for i in rids if db.one("SELECT 1 FROM runs WHERE id=?", (i,))]
        return Response(json.dumps({"exported_at": time.time(), "version": __version__, "runs": data}, indent=1),
                        media_type="application/json", headers={"Content-Disposition": "attachment; filename=benchlab-runs.json"})
    if format != "csv":
        raise HTTPException(422, "format must be csv or json")
    return Response(analysis.to_csv(analysis.export_rows(rids)), media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=benchlab-runs.csv"})


@app.get("/api/regressions")
def api_regressions(user=Depends(auth.require_user)):
    return analysis.regressions()


@app.get("/api/dashboard")
def api_dashboard(user=Depends(auth.require_user)):
    now = time.time()
    hs = db.query("SELECT * FROM hosts WHERE removed IS NULL")
    states = {}
    for h in hs:
        s = scheduler.host_state(h, now)
        states[s] = states.get(s, 0) + 1
    runs = db.query("SELECT * FROM runs ORDER BY id DESC LIMIT 10")
    counts = {r["status"]: r["n"] for r in db.query("SELECT status, COUNT(*) n FROM runs GROUP BY status")}
    last = db.one("SELECT id FROM runs WHERE status IN ('done','partial') ORDER BY id DESC LIMIT 1")
    trend = []
    for r in db.query("SELECT id, finished, host_id FROM runs WHERE status IN ('done','partial') ORDER BY id DESC LIMIT 40"):
        sc = value.run_score(r["id"], "cpu_multi")
        if sc is not None:
            trend.append({"id": r["id"], "finished": r["finished"], "host_id": r["host_id"], "cpu_multi": sc,
                          "cpu_single": value.run_score(r["id"], "cpu_single")})
    host_rows = [hosts.host_out(h) for h in hs if h["kind"] != "legacy" or db.one("SELECT 1 FROM runs WHERE host_id=?", (h["id"],))]
    inv = _default_host()
    return {"recent": [_run_row(r) for r in runs], "counts": counts,
            "active": [r["id"] for r in db.query("SELECT id FROM runs WHERE status IN ('dispatched','running')")],
            "last_good": _run_row(db.one("SELECT * FROM runs WHERE id=?", (last["id"],)), True) if last else None,
            "inventory_summary": (db.jl(inv["inventory"], {}) or {}).get("summary") if inv else None,
            "trend": list(reversed(trend)), "version": __version__, "host_states": states, "hosts": host_rows,
            "regressions": analysis.regressions()[:10], "agents_total": sum(1 for h in hs if h["uid"])}


@app.get("/api/activity")
def api_activity(user=Depends(auth.require_user)):
    """Lightweight live state polled by the UI. server_time lets the browser use the server clock for elapsed times."""
    rows = [_run_row(r) for r in db.query("SELECT * FROM runs WHERE status IN ('running','dispatched','queued') ORDER BY id")]
    last = db.one("SELECT id, status, finished FROM runs WHERE status IN ('done','partial','failed','cancelled','interrupted','timeout','unavailable')"
                  " ORDER BY finished DESC, id DESC LIMIT 1")
    now = time.time()
    hs = db.query("SELECT * FROM hosts WHERE removed IS NULL AND uid IS NOT NULL")
    online = sum(1 for h in hs if scheduler.host_state(h, now) in ("idle", "busy"))
    return {"server_time": now, "ui": UI_BUILD, "running": [r for r in rows if r["status"] in ACTIVE],
            "queued": [r for r in rows if r["status"] == "queued"], "latest_terminal": last,
            "total_runs": db.one("SELECT COUNT(*) n FROM runs")["n"], "hosts_online": online, "hosts_total": len(hs)}


class EstimateBody(BaseModel):
    config: dict
    host_ids: list[int] = Field(default_factory=list, max_length=64)
    group: str | None = None
    confirm_saturation: bool = False
    confirm_production: bool = False
    thread_preset: str | None = Field(default=None, pattern="^(single|physical|logical|max)$")
    skip_unavailable: bool = False


@app.post("/api/estimate")
def api_estimate(body: EstimateBody, user=Depends(auth.require_user)):
    """Validate a prospective run for each target against its policy and estimate it. Read-only."""
    ids = _targets(body.host_ids, body.group)
    try:
        base = benchmarks.validate_config(dict(body.config, max_threads=body.config.get("max_threads", 1)), ncpu_limit=4096)
    except ValueError as e:
        return {"valid": False, "error": str(e)}
    per_host, ok_all = [], bool(ids)
    for hid in ids:
        h = db.one("SELECT * FROM hosts WHERE id=?", (hid,))
        if not h:
            continue
        lim = scheduler.host_limits(h)
        entry = {"host_id": hid, "name": h["display_name"] or h["name"], "state": scheduler.host_state(h), "limits": lim}
        try:
            cfg = scheduler.validate_for_host(body.config, h, body.confirm_saturation, body.thread_preset, body.confirm_production,
                                              body.skip_unavailable)
            has_sto = any(benchmarks.TESTS[t]["category"] == "storage" for t in cfg["tests"])
            entry.update(ok=True, config=cfg, total_s=benchmarks.estimate_seconds(cfg),
                         saturating=benchmarks.is_saturating(cfg, lim["logical_cpus"]),
                         production_storage=has_sto and lim["production"])
            sto = [x for x in lim["scratch_targets"] if x["name"] == cfg["scratch"]]
            if has_sto and sto and sto[0].get("free_bytes") is not None:
                need = cfg["storage_mb"] * 2 * 1048576 + (db.jl(h["policy"], {}) or {}).get("min_free_scratch_gb", 8) * 1073741824
                entry["storage"] = {"free_bytes": sto[0].get("free_bytes"), "total_bytes": sto[0].get("total_bytes"),
                                    "required_bytes": int(need), "filesystem": sto[0].get("fs"), "path": sto[0].get("path"),
                                    "name": cfg["scratch"], "ok": (sto[0].get("free_bytes") or 0) >= need,
                                    "params": benchmarks.sto_params(cfg)}
                if not entry["storage"]["ok"]:
                    entry.update(ok=False, error=f"{entry['name']}: insufficient scratch space for the storage tests")
        except ValueError as e:
            msg = str(e)
            entry.update(ok=False, error=msg, needs_production_confirm="confirm benchmarking production storage" in msg)
            if "confirm benchmarking production storage" in msg:
                entry["production_storage"] = True
        if entry.get("ok"):
            entry["queue_ahead"] = db.one("SELECT COUNT(*) n FROM runs WHERE host_id=? AND status IN ('queued','dispatched','running')", (hid,))["n"]
        ok_all = ok_all and entry["ok"]
        per_host.append(entry)
    cfg_for_tests = next((e["config"] for e in per_host if e.get("ok")), dict(base, max_threads=body.config.get("max_threads") or 1))
    tests = [{"id": t, "category": benchmarks.TESTS[t]["category"], "est_s": _test_estimate(t, cfg_for_tests)} for t in base["tests"]]
    active = db.one(f"SELECT COUNT(*) n FROM runs WHERE status IN ({','.join('?' * len(PENDING))})", PENDING)["n"]
    return {"valid": ok_all, "error": None if ok_all else ("choose at least one host" if not ids else "; ".join(e["error"] for e in per_host if not e["ok"])),
            "config": base, "tests": tests, "hosts": per_host,
            "total_s": max([e.get("total_s", 0) for e in per_host] or [benchmarks.estimate_seconds(cfg_for_tests)]),
            "queue": {"active": active, "limit": config.MAX_ACTIVE_RUNS}}


@app.get("/api/system")
def api_system(user=Depends(auth.require_user)):
    return {"version": __version__, "schema": db.schema_version(), "public_url": config.PUBLIC_URL,
            "active_runs": db.query("SELECT id, host_id, status, lease_expires FROM runs WHERE status IN ('dispatched','running')")}


# ------------------------------------------------------------------ purchase evaluation
class CandidateBody(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    cpu: str = Field(default="", max_length=80)
    model: str = Field(default="", max_length=80)
    price_gbp: float = Field(ge=0, le=1_000_000)
    cores: int | None = Field(default=None, ge=1, le=1024)
    threads: int | None = Field(default=None, ge=1, le=2048)
    ram_gb: float | None = Field(default=None, ge=0, le=16384)
    watts: float | None = Field(default=None, ge=0, le=20000)
    watts_kind: str = Field(default="estimated", pattern="^(estimated|measured)$")
    run_id: int | None = None
    notes: str = Field(default="", max_length=500)


def _settings():
    s = {"kwh_price": config.DEFAULT_KWH_PRICE, "hours_per_year": 8760, "years": "1,3,5", "currency": config.CURRENCY}
    for r in db.query("SELECT * FROM settings"):
        s[r["key"]] = r["value"]
    return {"kwh_price": float(s["kwh_price"]), "hours_per_year": float(s["hours_per_year"]), "years": s["years"],
            "currency": s["currency"]}


class SettingsBody(BaseModel):
    kwh_price: float = Field(ge=0, le=10)
    hours_per_year: float = Field(ge=0, le=8784)
    currency: str | None = Field(default=None, pattern="^[A-Z]{3}$")


@app.get("/api/settings")
def api_settings(user=Depends(auth.require_user)):
    return _settings()


@app.put("/api/settings")
def api_put_settings(body: SettingsBody, user=Depends(auth.require_user)):
    for k, v in body.model_dump(exclude_none=True).items():
        db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (k, str(v)))
    return _settings()


def _cand_out(c):
    s = _settings()
    return c | {"evaluation": value.evaluate(c, s["kwh_price"], s["hours_per_year"])}


def _check_run(run_id):
    if run_id is not None and not db.one("SELECT 1 FROM runs WHERE id=?", (run_id,)):
        raise HTTPException(422, "run_id does not exist")


@app.get("/api/candidates")
def api_candidates(user=Depends(auth.require_user)):
    return {"settings": _settings(), "candidates": [_cand_out(c) for c in db.query("SELECT * FROM candidates ORDER BY id")]}


@app.post("/api/candidates/preview")
def api_preview_candidate(b: CandidateBody, user=Depends(auth.require_user)):
    _check_run(b.run_id)
    s = _settings()
    return {"settings": s, "evaluation": value.evaluate(b.model_dump(), s["kwh_price"], s["hours_per_year"])}


@app.post("/api/candidates")
def api_add_candidate(b: CandidateBody, user=Depends(auth.require_user)):
    _check_run(b.run_id)
    cid = db.execute("INSERT INTO candidates(name,cpu,model,price_gbp,cores,threads,ram_gb,watts,watts_kind,run_id,notes,created)"
                     " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (b.name, b.cpu, b.model, b.price_gbp, b.cores, b.threads, b.ram_gb, b.watts,
                                                         b.watts_kind, b.run_id, b.notes, db.now()))
    return _cand_out(db.one("SELECT * FROM candidates WHERE id=?", (cid,)))


@app.put("/api/candidates/{cid}")
def api_edit_candidate(cid: int, b: CandidateBody, user=Depends(auth.require_user)):
    _check_run(b.run_id)
    if not db.one("SELECT 1 FROM candidates WHERE id=?", (cid,)):
        raise HTTPException(404)
    db.execute("UPDATE candidates SET name=?,cpu=?,model=?,price_gbp=?,cores=?,threads=?,ram_gb=?,watts=?,watts_kind=?,run_id=?,notes=? WHERE id=?",
               (b.name, b.cpu, b.model, b.price_gbp, b.cores, b.threads, b.ram_gb, b.watts, b.watts_kind, b.run_id, b.notes, cid))
    return _cand_out(db.one("SELECT * FROM candidates WHERE id=?", (cid,)))


@app.delete("/api/candidates/{cid}")
def api_del_candidate(cid: int, user=Depends(auth.require_user)):
    db.execute("DELETE FROM candidates WHERE id=?", (cid,))
    return {"ok": True}


# ------------------------------------------------------------------ UI
app.mount("/static", StaticFiles(directory=str(config.STATIC_DIR)), name="static")


@app.api_route("/", methods=["GET", "HEAD"])
def index():
    return FileResponse(config.STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})
