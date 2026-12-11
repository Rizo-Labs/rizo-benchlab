"""Browser rendering results: validation and storage.

The GPU page measures WebGL2, Canvas 2D and WebGPU workloads in the browser of the device being judged and posts the
result here. It becomes an ordinary run (source "browser", profile "browser") so the results, comparison and export
views apply to it unchanged.

The numbers are reported by the page, signed in as a BenchLab user, not by an agent: they are validated for shape and
size like agent results, the software-renderer verdict is recomputed here from the renderer strings, and every run is
labelled as browser-reported. A device without an agent gets a host record of kind "browser", which can hold results
and can never be sent a job.
"""
import json
import re
import time

from fastapi import HTTPException

from benchcore import benchmarks, gpu
from . import agents, db, scheduler

MAX_TESTS = len(benchmarks.BROWSER_TESTS)
POWER_PREFS = ("default", "high-performance", "low-power")
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._()/+-]{1,59}$")


def _s(v, n):
    return v[:n] if isinstance(v, str) else ""


def clean_env(e):
    """The browser's description of itself, bounded. Everything is a display string or a small number."""
    e = e if isinstance(e, dict) else {}
    gl, wg, scr = (e.get(k) if isinstance(e.get(k), dict) else {} for k in ("webgl", "webgpu", "screen"))
    num = lambda v, lo, hi: v if isinstance(v, (int, float)) and not isinstance(v, bool) and lo <= v <= hi else None
    out = {"user_agent": _s(e.get("user_agent"), 400), "browser": _s(e.get("browser"), 80), "os": _s(e.get("os"), 80),
           "hardware_concurrency": num(e.get("hardware_concurrency"), 1, 4096), "device_memory_gb": num(e.get("device_memory_gb"), 0, 4096),
           "secure_context": bool(e.get("secure_context")),
           "screen": {"width": num(scr.get("width"), 1, 65536), "height": num(scr.get("height"), 1, 65536),
                      "dpr": num(scr.get("dpr"), 0.1, 16)},
           "webgl": {"available": bool(gl.get("available")), "version": _s(gl.get("version"), 120), "vendor": _s(gl.get("vendor"), 160),
                     "renderer": _s(gl.get("renderer"), 240), "masked": bool(gl.get("masked")), "shading": _s(gl.get("shading"), 120),
                     "max_texture": num(gl.get("max_texture"), 1, 1 << 20),
                     "major_performance_caveat": bool(gl.get("major_performance_caveat"))},
           "webgpu": {"available": bool(wg.get("available")), "reason": _s(wg.get("reason"), 200), "vendor": _s(wg.get("vendor"), 80),
                      "architecture": _s(wg.get("architecture"), 80), "device": _s(wg.get("device"), 120),
                      "description": _s(wg.get("description"), 240), "fallback": bool(wg.get("fallback"))}}
    # The verdict is ours, not the page's: a renderer named after a software rasteriser draws on the CPU.
    why = gpu.is_software_renderer(out["webgl"]["renderer"], out["webgl"]["vendor"])
    if not why and out["webgl"]["major_performance_caveat"]:
        why = "the browser reports a major performance caveat"
    out["software_rendering"] = bool(why)
    out["software_reason"] = why or ""
    wwhy = gpu.is_software_renderer(out["webgpu"]["description"], out["webgpu"]["device"], out["webgpu"]["architecture"])
    out["webgpu"]["software"] = bool(wwhy) or out["webgpu"]["fallback"]
    return out


def _clean_test(t):
    try:
        c = agents.clean_test(t, benchmarks.BROWSER_TESTS)
    except agents.AgentError as e:
        raise HTTPException(e.status if e.status in (413, 422) else 422, str(e))
    if c["status"] not in ("done", "skipped", "failed"):
        raise HTTPException(422, "a browser test is done, skipped or failed")
    c["commands"] = []
    return c


def resolve_host(c, host_id, device_name, actor, now):
    """The host the result belongs to: an existing one, or a browser-only device created (or found) by name."""
    if host_id is not None:
        h = c.execute("SELECT id, removed FROM hosts WHERE id=?", (host_id,)).fetchone()
        if not h or h["removed"]:
            raise HTTPException(404, "no such host")
        return h["id"], False
    name = (device_name or "").strip()
    if not _NAME.match(name):
        raise HTTPException(422, "name the device (2 to 60 letters, digits, spaces or . _ - ( ) / +), or choose a host")
    h = c.execute("SELECT id, kind, removed FROM hosts WHERE name=? OR display_name=?", (name, name)).fetchone()
    if h:
        if h["kind"] != "browser" or h["removed"]:
            raise HTTPException(409, f"{name!r} is already a host: choose it from the list instead")
        return h["id"], False
    hid = c.execute("INSERT INTO hosts(name, kind, created, display_name, classification, notes) VALUES(?,?,?,?,?,?)",
                    (name, "browser", now, name, "standalone", "Browser-only device: holds results measured from its browser.")).lastrowid
    c.execute("INSERT INTO audit(at,actor,action,target,detail) VALUES(?,?,?,?,?)",
              (now, actor, "host.browser_device", str(hid), json.dumps({"name": name})))
    return hid, True


def store(body, actor):
    tests = body.get("tests") if isinstance(body.get("tests"), list) else []
    if not tests or len(tests) > MAX_TESTS:
        raise HTTPException(422, f"between 1 and {MAX_TESTS} browser tests are expected")
    clean = [_clean_test(t) for t in tests]
    ids = [t["test_id"] for t in clean]
    if len(set(ids)) != len(ids):
        raise HTTPException(422, "each browser test may appear once")
    duration = body.get("duration")
    if isinstance(duration, bool) or not isinstance(duration, int) or not 1 <= duration <= 60:
        raise HTTPException(422, "duration must be a whole number of seconds between 1 and 60")
    pref = body.get("power_preference", "default")
    if pref not in POWER_PREFS:
        raise HTTPException(422, "unknown power preference")
    env = clean_env(body.get("env"))
    done = [t for t in clean if t["status"] == "done"]
    if not done:
        status = "failed"
    else:
        status = "done" if all(t["status"] in ("done", "skipped") for t in clean) else "partial"
    for t in done:
        if env["software_rendering"] and not t["test_id"].startswith("web.gpu."):
            t["notes"].insert(0, f"Software rendering ({env['software_reason']}): this measures the CPU, not a GPU")
        if env["webgpu"]["software"] and t["test_id"].startswith("web.gpu."):
            t["notes"].insert(0, "WebGPU used a software (fallback) adapter: this measures the CPU, not a GPU")
    now = time.time()
    started = min([t["started"] for t in clean if t["started"]] or [now])
    started = min(max(started, now - 3600), now)             # the page's clock is trusted only loosely
    cfg = {"tests": ids, "duration": duration, "power_preference": pref}
    run_env = {"browser": env, "platform": "browser", "tool_versions": {"browser": benchmarks.WEBBENCH_VERSION},
               "reported_by": actor, "benchlab_version": benchmarks.WEBBENCH_VERSION}
    agents._bounded_json(run_env, 64 * 1024, "env")
    with db.tx() as c:
        hid, created = resolve_host(c, body.get("host_id"), body.get("device_name"), actor, now)
        rid = c.execute("INSERT INTO runs(host_id,profile,label,status,config,progress,created,started,finished,env,source,"
                        "result_at,requested_by) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (hid, "browser", _s(body.get("label"), 80), status, json.dumps(cfg), 1.0, now, started, now,
                         json.dumps(run_env), "browser", now, actor)).lastrowid
        for i, t in enumerate(clean):
            c.execute("INSERT INTO run_tests(run_id,test_id,seq,status,started,finished,error,metrics,series,commands,notes,params,"
                      "tool_version,workload_v) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (rid, t["test_id"], i, t["status"], t["started"], t["finished"], t["error"], db.jd(t["metrics"]),
                       db.jd(t["series"]), "[]", json.dumps(t["notes"]), json.dumps(t["params"]), benchmarks.WEBBENCH_VERSION,
                       benchmarks.BROWSER_TESTS[t["test_id"]]["v"]))
        c.execute("INSERT INTO audit(at,actor,action,target,detail) VALUES(?,?,?,?,?)",
                  (now, actor, "runs.browser", str(rid), json.dumps({"host": hid, "status": status, "tests": len(clean)})))
    scheduler.bump()
    return {"id": rid, "host_id": hid, "host_created": created, "status": status, "software_rendering": env["software_rendering"]}
