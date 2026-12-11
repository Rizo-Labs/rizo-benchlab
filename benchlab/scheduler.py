"""Distributed job orchestration: validation against host policy, campaigns, transactional claims with leases,
physical-host concurrency, lease expiry, and recovery after server restarts.

Run states
  queued → dispatched (leased to an agent, awaiting its first progress report) → running → done | partial | failed |
  cancelled | timeout | interrupted;  queued → unavailable (host offline/disabled for too long) | cancelled.
Interrupted runs are never re-queued automatically: re-running a resource-intensive job is an administrator decision.
"""
import json
import secrets
import threading
import time
import traceback

from benchcore import benchmarks

from . import config, db

ACTIVE = ("dispatched", "running")
PENDING = ("queued",) + ACTIVE
TERMINAL = ("done", "partial", "failed", "cancelled", "timeout", "interrupted", "unavailable")
AGENT_FINAL = {"done", "partial", "failed", "cancelled", "timeout", "interrupted", "unavailable", "rejected"}
TEST_STATES = {"queued", "running", "done", "failed", "timeout", "skipped", "cancelled", "interrupted"}

_change = [0]
_change_lock = threading.Lock()


def bump():
    with _change_lock:
        _change[0] += 1


def change_marker():
    return _change[0]


# ------------------------------------------------------------------ host state and limits
def host_state(h, now=None):
    """Display/scheduling state: removed | revoked | pending | disabled | offline | busy | unavailable | idle | legacy."""
    now = now or time.time()
    if h.get("removed"):
        return "removed"
    if h.get("kind") == "legacy":
        return "legacy"
    if h.get("kind") == "browser":
        return "browser"            # a device known only through its browser: holds results, never receives a job
    if h.get("revoked"):
        return "revoked"
    if not h.get("enrolled"):
        return "pending"
    if not h.get("enabled"):
        return "disabled"
    if not h.get("last_seen") or now - h["last_seen"] > config.HEARTBEAT_OFFLINE_S:
        return "offline"
    if h.get("agent_state") == "busy":
        return "busy"
    if h.get("agent_state") == "unavailable":
        return "unavailable"
    return "idle"


POLICY_FILE = {"linux": "/etc/rizobench-agent/policy.conf", "macos": "/Library/RizoBenchLab/etc/policy.conf",
               "windows": r"C:\ProgramData\RizoBench\etc\policy.conf"}
THREAD_PRESETS = ("single", "physical", "logical", "max")


def host_topology(h):
    """Detected hardware (from the agent's inventory), kept apart from what a benchmark is allowed to use."""
    inv = db.jl(h.get("inventory"), {}) or {}
    s, f = inv.get("summary") or {}, inv.get("facts") or {}
    logical = f.get("logical_cpus") or s.get("threads")
    phys = f.get("physical_cores") or s.get("physical_cores") or s.get("vcpu_topology")
    numa = f.get("numa") or []
    return {"logical_cpus": logical, "physical_cores": phys, "sockets": s.get("sockets"),
            "numa_nodes": len(numa) or s.get("numa_nodes"), "cpus_per_node": [len(n.get("cpus") or []) for n in numa] or None,
            "threads_per_core": round(logical / phys) if logical and phys else None, "ram_kib": s.get("ram_kib") or f.get("mem_total_kib"),
            "cpu": s.get("cpu") or f.get("cpu_model"), "virt": s.get("virt"), "usable_cpus": f.get("usable_cpus") or s.get("usable_cpus")}


def host_limits(h):
    """Effective limits a job for this host is validated against: the stricter of the agent's local policy (as last
    reported) and the administrator's server-side caps. The agent re-checks locally; this check gives early, clear
    errors and keeps the queue free of jobs the host would refuse. `limited_by` names whatever holds the worker ceiling
    below the detected logical CPU count, and `storage_blocked_by` whatever disables storage tests."""
    inv = db.jl(h.get("inventory"), {}) or {}
    pol = db.jl(h.get("policy"), {}) or {}
    sp = db.jl(h.get("server_policy"), {}) or {}
    topo = host_topology(h)
    logical = topo["logical_cpus"]
    caps = [x for x in (logical, pol.get("max_workers"), sp.get("max_workers")) if x]
    cats = set(pol.get("allowed_categories") or ["cpu", "memory", "storage"])
    storage_blocked = []
    if "storage" not in cats:
        storage_blocked.append("agent local policy (allowed_categories)")
    if sp.get("allow_storage") is False:
        cats.discard("storage")
        storage_blocked.append("server-side host setting")
    platform = (inv.get("summary") or {}).get("platform") or "linux"
    mw = min(caps) if caps else None
    limited_by = []
    if logical and mw and mw < logical:
        if pol.get("max_workers") and pol["max_workers"] < logical:
            limited_by.append({"source": "agent local policy", "max_workers": pol["max_workers"],
                               "how": f"max_workers / worker_fraction in {POLICY_FILE.get(platform, POLICY_FILE['linux'])}"
                                      + (" (generation-1 default: half the CPUs)" if not pol.get("policy_generation") and
                                         pol.get("max_workers") == logical // 2 else "")})
        if sp.get("max_workers") and sp["max_workers"] < logical:
            limited_by.append({"source": "server-side host setting", "max_workers": sp["max_workers"],
                               "how": "Hosts → edit → worker cap"})
    allow_sat = bool(pol.get("allow_saturation")) and sp.get("allow_saturation", True) is not False
    runnable, unavailable = benchmarks.host_tests(platform, pol.get("tests"))
    for t in runnable:
        if benchmarks.TESTS[t]["category"] not in cats:
            unavailable[t] = ("storage tests are disabled on this host" if benchmarks.TESTS[t]["category"] == "storage"
                              else f"{benchmarks.TESTS[t]['category']} tests are disabled by the agent's local policy")
    # Native GPU tests need a hardware GPU the agent's OpenCL runtime can reach. The agent reports what it found with its
    # inventory (2.7.0+); the test would otherwise be queued only to be skipped on the host.
    summ = inv.get("summary") or {}
    if "gpu_compute" in summ and not summ["gpu_compute"]:
        for t in runnable:
            if benchmarks.TESTS[t]["category"] == "gpu":
                unavailable.setdefault(t, "no GPU compute device on this host: " + (summ.get("gpu_compute_reason") or "none found"))
    return {"logical_cpus": logical, "max_workers": mw, "allow_saturation": allow_sat,
            "saturation_blocked_by": [] if allow_sat else (["agent local policy (allow_saturation)"] if not pol.get("allow_saturation") else [])
            + (["server-side host setting"] if sp.get("allow_saturation") is False else []),
            "categories": sorted(cats), "max_storage_mb": pol.get("max_storage_mb"), "max_mem_mb": pol.get("max_mem_mb"),
            "max_job_seconds": pol.get("max_job_seconds"), "scratch": sorted((pol.get("scratch") or {}).keys()) or ["default"],
            "scratch_targets": scratch_targets(h),
            "production": bool(pol.get("production")), "classification": h.get("classification"),
            "policy_class": pol.get("classification"), "policy_generation": pol.get("policy_generation") or 1,
            "tests": runnable, "unavailable": unavailable, "platform": platform, "topology": topo, "limited_by": limited_by,
            "storage_blocked_by": storage_blocked, "presets": thread_presets(topo, mw),
            "storage_params": not _ver(h.get("agent_version")) < benchmarks.STORAGE_PARAMS_AGENT}


def scratch_targets(h):
    """Named scratch directories from the local policy, with the path, filesystem and free space the agent last reported."""
    inv = db.jl(h.get("inventory"), {}) or {}
    pol = db.jl(h.get("policy"), {}) or {}
    seen = {}
    for sec in inv.get("sections") or []:
        for sc in ((sec.get("raw") or {}).get("scratch") or []) if isinstance(sec, dict) else []:
            if isinstance(sc, dict) and sc.get("name"):
                seen[sc["name"]] = sc
    out = []
    for name, path in sorted((pol.get("scratch") or {"default": None}).items()):
        sc = seen.get(name, {})
        out.append({"name": name, "path": sc.get("path") or path, "fs": sc.get("fs"), "free_bytes": sc.get("free_bytes"),
                    "total_bytes": sc.get("total_bytes"), "error": sc.get("error")})
    return out


def thread_presets(topo, max_workers):
    """Convenient worker counts for this host. Each says whether the current ceiling permits it."""
    logical, phys = topo.get("logical_cpus"), topo.get("physical_cores")
    out = {"single": 1, "physical": phys if phys and (not logical or phys <= logical) else logical, "logical": logical,
           "max": max_workers}
    return {k: {"threads": v, "allowed": bool(v) and bool(max_workers) and v <= max_workers} for k, v in out.items()}


METHODOLOGY2_AGENT = (2, 1, 0)   # first agent with memory methodology 2 (cache-proof sizing, pinning, repeats)


def _ver(v):
    try:
        return tuple(int(x) for x in str(v or "0").split(".")[:3])
    except ValueError:
        return (0, 0, 0)


def legacy_agent(h):
    """True when the host's agent predates memory methodology 2 and only understands LEGACY_LIMITS config keys."""
    return _ver(h.get("agent_version")) < METHODOLOGY2_AGENT


def agent_config(cfg, h):
    """The job configuration as sent to host h's agent. Agents refuse unknown keys, so keys an older agent does not know
    are removed (validate_for_host has already refused any value it could not honour). The stored run config keeps
    every key, so the record shows what was asked for."""
    known = benchmarks.agent_limits(_ver(h.get("agent_version")))
    return {k: v for k, v in cfg.items() if k in known or k in ("max_threads", "tests", "scratch")}


def _limit_note(lim):
    srcs = lim.get("limited_by") or []
    if not srcs:
        return ""
    return " (limited by " + "; ".join(f"{x['source']}: {x['max_workers']} via {x['how']}" for x in srcs) + ")"


def resolve_threads(cfg, h, preset, lim=None):
    """Apply a thread preset (single | physical | logical | max) to cfg for host h. Presets are per host, so a campaign
    across different machines can use, say, every logical CPU on each."""
    if not preset:
        return cfg
    if preset not in THREAD_PRESETS:
        raise ValueError(f"unknown thread preset {preset!r}")
    lim = lim or host_limits(h)
    p = lim["presets"][preset]
    name = h.get("display_name") or h["name"]
    if not p["threads"]:
        raise ValueError(f"{name}: the {preset} thread count is not known yet (no inventory from the agent)")
    if not p["allowed"]:
        raise ValueError(f"{name}: {p['threads']} workers ({preset}) exceeds the permitted {lim['max_workers']} of "
                         f"{lim['logical_cpus']} logical CPUs{_limit_note(lim)}")
    return dict(cfg, max_threads=p["threads"])


def validate_for_host(cfg, h, confirm_saturation=False, preset=None, confirm_production=False, skip_unavailable=False):
    """Return the normalised config for host h or raise ValueError with an operator-readable reason.

    skip_unavailable: tests this host cannot run (wrong platform, an agent that does not offer them, or a category its
    policy disables) are removed and recorded in the config's `skipped` map ({test: reason}) instead of refusing the job.
    Used for profiles, whose test lists span platforms; an explicit test selection is refused as before."""
    cfg = {k: v for k, v in cfg.items() if k != "skipped"}   # a recorded run config, re-submitted by "Run again"
    st = host_state(h)
    if st in ("removed", "revoked", "pending", "legacy", "disabled", "browser"):
        raise ValueError(f"{h.get('display_name') or h['name']}: host is {st} and cannot run benchmarks")
    lim = host_limits(h)
    if not lim["max_workers"]:
        raise ValueError(f"{h['name']}: no inventory or policy received from the agent yet")
    c = resolve_threads(dict(cfg), h, preset, lim)
    c.setdefault("max_threads", lim["max_workers"])
    mt = c.get("max_threads")
    if isinstance(mt, int) and not isinstance(mt, bool) and mt > lim["max_workers"]:
        raise ValueError(f"{h['name']}: {mt} workers exceeds the permitted {lim['max_workers']} of "
                         f"{lim['logical_cpus']} logical CPUs{_limit_note(lim)}")
    try:
        out = benchmarks.validate_config(c, ncpu_limit=lim["max_workers"])
    except ValueError as e:
        raise ValueError(f"{h['name']}: {e}")
    skipped = {t: lim["unavailable"][t] for t in out["tests"] if t in lim["unavailable"]}
    if skipped and skip_unavailable:
        out["tests"] = [t for t in out["tests"] if t not in skipped]
        if not out["tests"]:
            raise ValueError(f"{h.get('display_name') or h['name']}: none of the selected tests can run on this host ("
                             + "; ".join(f"{t}: {why}" for t, why in skipped.items()) + ")")
    elif skipped:
        # category refusals keep their own message below; platform and agent capability are reported here
        plat = sorted(t for t, why in skipped.items() if why.startswith("not available on"))
        if plat:
            raise ValueError(f"{h['name']}: tests unavailable on {lim['platform']}: {', '.join(plat)}")
        nogpu = sorted(t for t, why in skipped.items() if why.startswith("no GPU compute device"))
        if nogpu and benchmarks.TESTS[nogpu[0]]["category"] in lim["categories"]:
            raise ValueError(f"{h.get('display_name') or h['name']}: {', '.join(nogpu)}: {skipped[nogpu[0]]}")
        agent = sorted(t for t in skipped if benchmarks.TESTS[t]["category"] in lim["categories"])
        if agent:
            raise ValueError(f"{h.get('display_name') or h['name']}: {', '.join(agent)}: {skipped[agent[0]]} "
                             f"(this host runs agent {h.get('agent_version') or 'unknown'}); upgrade the agent")
    if legacy_agent(h):
        name = h.get("display_name") or h["name"]
        if out["repeats"] != 1:
            raise ValueError(f"{name}: repeated trials need agent 2.1.0 or later (this host runs "
                             f"{h.get('agent_version') or 'an unknown version'}); upgrade the agent or set repeats to 1")
        lo, hi = benchmarks.LEGACY_LIMITS["mem_mb"]
        if out["mem_mb"] > hi:
            raise ValueError(f"{name}: a latency set above {hi} MB needs agent 2.1.0 or later")
    known = benchmarks.agent_limits(_ver(h.get("agent_version")))
    name = h.get("display_name") or h["name"]
    need = ".".join(map(str, benchmarks.STORAGE_PARAMS_AGENT))
    for k in benchmarks.STORAGE_KEYS:
        if k not in known and out[k] != benchmarks.DEFAULTS[k]:
            raise ValueError(f"{name}: storage block size, queue depth and job settings need agent {need} or later "
                             f"(this host runs {h.get('agent_version') or 'an unknown version'}); upgrade the agent or use the defaults")
    if "storage_mb" in known and out["storage_mb"] > known["storage_mb"][1]:
        raise ValueError(f"{name}: a storage file above {known['storage_mb'][1]} MB needs agent {need} or later")
    cats = {benchmarks.TESTS[t]["category"] for t in out["tests"]}
    if out.get("gpu_device", -1) != -1:
        if "gpu" not in cats:
            raise ValueError(f"{name}: a GPU device is selected but the run has no GPU test")
        seen = next((s["raw"]["compute"]["devices"] for s in (db.jl(h.get("inventory"), {}) or {}).get("sections", [])
                     if s.get("title") == "GPU"), [])
        if out["gpu_device"] not in [d.get("index") for d in seen]:
            raise ValueError(f"{name}: GPU device {out['gpu_device']} is not in this host's compute device list "
                             f"({', '.join(str(d.get('index')) + ': ' + str(d.get('name')) for d in seen) or 'empty'})")
    bad = cats - set(lim["categories"])
    if bad:
        raise ValueError(f"{h['name']}: {', '.join(sorted(bad))} tests are disabled on this host")
    if out["scratch"] not in lim["scratch"]:
        raise ValueError(f"{h['name']}: scratch directory {out['scratch']!r} is not defined on this host")
    if "storage" in cats and lim["max_storage_mb"] and out["storage_mb"] > lim["max_storage_mb"]:
        raise ValueError(f"{h['name']}: storage file exceeds the host limit of {lim['max_storage_mb']} MB "
                         f"(max_storage_mb in the agent's local policy)")
    if "storage" in cats and lim["production"] and not confirm_production:
        raise ValueError(f"{h['name']}: storage tests on a production host; confirm benchmarking production storage to queue it")
    if benchmarks.is_saturating(out, lim["logical_cpus"]):
        if not lim["allow_saturation"]:
            raise ValueError(f"{h['name']}: full-host saturation ({out['max_threads']} of {lim['logical_cpus']} CPUs) "
                             f"is not permitted by {' and '.join(lim['saturation_blocked_by']) or 'this host policy'}")
        if not confirm_saturation:
            raise ValueError(f"{h['name']}: uses every logical CPU ({out['max_threads']}); confirm full-host saturation to queue it")
    est = benchmarks.estimate_seconds(out)
    if lim["max_job_seconds"] and est > lim["max_job_seconds"]:
        raise ValueError(f"{h['name']}: estimated {est}s exceeds the host limit of {lim['max_job_seconds']}s")
    if skipped and skip_unavailable:
        out["skipped"] = skipped      # stored with the run; agent_config never sends it to the agent
    return out


def job_timeout(cfg):
    est = benchmarks.estimate_seconds(cfg)
    return int(min(6 * 3600, est * 3 + 300))


# ------------------------------------------------------------------ enqueue
def create_campaign(host_ids, profile, cfg, *, label="", mode="sequential", max_parallel=1, confirm_saturation=False,
                    actor="system", name="", thread_preset=None, confirm_production=False, skip_unavailable=False):
    """Validate the job for every target first; create nothing unless all targets accept it."""
    if mode not in ("sequential", "parallel"):
        raise ValueError("mode must be sequential or parallel")
    if not host_ids or len(host_ids) > 64:
        raise ValueError("choose between 1 and 64 hosts")
    max_parallel = max(1, min(int(max_parallel or 1), 16))
    hosts, errors, normalised = [], [], {}
    for hid in dict.fromkeys(host_ids):
        h = db.one("SELECT * FROM hosts WHERE id=?", (hid,))
        if not h:
            errors.append(f"host #{hid} does not exist")
            continue
        try:
            normalised[hid] = validate_for_host(cfg, h, confirm_saturation, thread_preset, confirm_production, skip_unavailable)
            hosts.append(h)
        except ValueError as e:
            errors.append(str(e))
    if errors:
        raise ValueError("; ".join(errors))
    active = db.one(f"SELECT COUNT(*) n FROM runs WHERE status IN ({','.join('?' * len(PENDING))})", PENDING)["n"]
    if active + len(hosts) > config.MAX_ACTIVE_RUNS:
        raise OverflowError(f"queue limit reached ({config.MAX_ACTIVE_RUNS} active runs)")
    now = time.time()
    with db.tx() as c:
        cid = c.execute("INSERT INTO campaigns(name,profile,config,mode,max_parallel,created,created_by) VALUES(?,?,?,?,?,?,?)",
                        (name or label or "", profile, json.dumps(cfg), mode, max_parallel if mode == "parallel" else 1,
                         now, actor)).lastrowid
        rids = []
        for seq, h in enumerate(hosts):
            n = normalised[h["id"]]
            rid = c.execute("INSERT INTO runs(host_id,profile,label,status,config,created,source,campaign_id,seq,"
                            "confirm_saturation,confirm_production,timeout_s,requested_by) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (h["id"], profile, label, "queued", json.dumps(n), now, "agent", cid, seq,
                             1 if confirm_saturation else 0, 1 if confirm_production else 0, job_timeout(n), actor)).lastrowid
            for i, t in enumerate(n["tests"]):
                c.execute("INSERT INTO run_tests(run_id,test_id,seq,status,workload_v) VALUES(?,?,?,'queued',?)",
                          (rid, t, i, benchmarks.TESTS[t]["v"]))
            for i, (t, why) in enumerate((n.get("skipped") or {}).items(), start=len(n["tests"])):
                # disclosed, never silently dropped: the profile asked for it and this host cannot run it
                c.execute("INSERT INTO run_tests(run_id,test_id,seq,status,workload_v,error) VALUES(?,?,?,'skipped',?,?)",
                          (rid, t, i, benchmarks.TESTS[t]["v"], f"skipped for this host: {why}"))
            rids.append(rid)
    bump()
    return cid, rids


# ------------------------------------------------------------------ claim (called by an authenticated agent's poll)
def _group_ids(c, h):
    """Hosts sharing h's physical machine: h's parent (or h itself if physical) and every guest of that machine."""
    root = h["parent_id"] or h["id"]
    return [r[0] for r in c.execute("SELECT id FROM hosts WHERE id=? OR parent_id=?", (root, root))]


def claim(host_id):
    now = time.time()
    with db.tx() as c:
        h = dict(c.execute("SELECT * FROM hosts WHERE id=?", (host_id,)).fetchone())
        if not h["enabled"] or h["revoked"] or h["removed"]:
            return None
        if c.execute(f"SELECT 1 FROM runs WHERE host_id=? AND status IN ('dispatched','running')", (host_id,)).fetchone():
            return None
        group = _group_ids(c, h)
        ph = ",".join("?" * len(group))
        if c.execute(f"SELECT 1 FROM runs WHERE host_id IN ({ph}) AND status IN ('dispatched','running')", group).fetchone():
            return None
        for r in c.execute("SELECT * FROM runs WHERE host_id=? AND status='queued' ORDER BY id", (host_id,)).fetchall():
            r = dict(r)
            if r["campaign_id"]:
                camp = c.execute("SELECT * FROM campaigns WHERE id=?", (r["campaign_id"],)).fetchone()
                active = c.execute("SELECT COUNT(*) FROM runs WHERE campaign_id=? AND status IN ('dispatched','running')",
                                   (r["campaign_id"],)).fetchone()[0]
                if camp["mode"] == "sequential":
                    earlier = c.execute("SELECT 1 FROM runs WHERE campaign_id=? AND seq<? AND status IN ('queued','dispatched','running')",
                                        (r["campaign_id"], r["seq"])).fetchone()
                    if active or earlier:
                        continue
                elif active >= camp["max_parallel"]:
                    continue
            lease = secrets.token_hex(16)
            c.execute("UPDATE runs SET status='dispatched', lease=?, lease_expires=?, dispatched=? WHERE id=? AND status='queued'",
                      (lease, now + config.DISPATCH_ACK_S, now, r["id"]))
            cfg = json.loads(r["config"])
            return {"run_id": r["id"], "lease": lease, "config": agent_config(cfg, h), "confirm_saturation": bool(r["confirm_saturation"]),
                    "confirm_production": bool(r["confirm_production"]), "timeout_s": r["timeout_s"] or job_timeout(cfg), "lease_s": config.LEASE_S,
                    "lease_grace_s": config.LEASE_GRACE_S, "label": r["label"], "profile": r["profile"]}
    return None


def progress(host_id, run_id, payload):
    """Lease renewal + live progress. Returns {cancel, lease_valid}."""
    now = time.time()
    lease = str(payload.get("lease") or "")
    with db.tx() as c:
        r = c.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if not r or r["host_id"] != host_id:
            return None
        r = dict(r)
        if r["lease"] != lease or r["status"] not in ACTIVE:
            return {"cancel": True, "lease_valid": False}
        tests = payload.get("tests") if isinstance(payload.get("tests"), list) else []
        known = {row["test_id"]: dict(row) for row in c.execute("SELECT * FROM run_tests WHERE run_id=?", (run_id,))}
        cfg = json.loads(r["config"])
        total = max(1.0, sum(benchmarks.TESTS[t]["est"](cfg) for t in known))
        done = 0.0
        for t in tests[:64]:
            if not isinstance(t, dict) or t.get("test_id") not in known or t.get("status") not in TEST_STATES:
                continue
            k = known[t["test_id"]]
            if k["status"] in ("queued", "running"):   # never let progress overwrite a stored final result
                c.execute("UPDATE run_tests SET status=?, started=COALESCE(started, ?), finished=? WHERE id=?",
                          (t["status"], _num(t.get("started")), _num(t.get("finished")) if t["status"] not in ("queued", "running") else None, k["id"]))
            if t["status"] not in ("queued", "running"):
                done += benchmarks.TESTS[t["test_id"]]["est"](cfg)
        step = str(payload.get("current_step") or "")[:200]
        c.execute("UPDATE runs SET status='running', started=COALESCE(started, ?), lease_expires=?, last_progress=?, "
                  "current_step=?, progress=? WHERE id=?",
                  (now, now + config.LEASE_S, now, step, min(0.99, done / total), run_id))
        c.execute("UPDATE hosts SET agent_state='busy', last_seen=? WHERE id=?", (now, host_id))
        return {"cancel": bool(r["cancel_requested"]), "lease_valid": True, "lease_expires": now + config.LEASE_S}


def _num(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and abs(v) < 1e12 else None


def cancel(run_id, actor):
    with db.tx() as c:
        r = c.execute("SELECT status FROM runs WHERE id=?", (run_id,)).fetchone()
        if not r:
            return None
        st = r["status"]
        if st == "queued":
            now = time.time()
            c.execute("UPDATE runs SET status='cancelled', finished=?, error='cancelled before dispatch' WHERE id=?", (now, run_id))
            c.execute("UPDATE run_tests SET status='cancelled' WHERE run_id=? AND status='queued'", (run_id,))
            out = "cancelled"
        elif st in ACTIVE:
            c.execute("UPDATE runs SET cancel_requested=1 WHERE id=?", (run_id,))
            out = "cancelling"
        else:
            out = st
    db.audit(actor, "run.cancel", run_id, {"result": out})
    bump()
    return out


# ------------------------------------------------------------------ maintenance
def recover_after_restart():
    """Server restarted: give agents time to reconnect before any lease is treated as lost."""
    now = time.time()
    db.execute("UPDATE runs SET lease_expires=MAX(COALESCE(lease_expires,0), ?) WHERE status IN ('dispatched','running')",
               (now + config.LEASE_GRACE_S,))


def reap(now=None):
    now = now or time.time()
    changed = 0
    with db.tx() as c:
        for r in c.execute("SELECT id, cancel_requested, status FROM runs WHERE status IN ('dispatched','running') AND lease_expires < ?",
                           (now,)).fetchall():
            status = "cancelled" if r["cancel_requested"] else "interrupted"
            why = ("agent did not acknowledge the dispatched job" if r["status"] == "dispatched"
                   else "lost contact with the agent (lease expired); the agent stops the job locally after its grace period")
            c.execute("UPDATE runs SET status=?, finished=?, error=? WHERE id=?", (status, now, why, r["id"]))
            c.execute("UPDATE run_tests SET status='interrupted', finished=? WHERE run_id=? AND status IN ('running')", (now, r["id"]))
            c.execute("UPDATE run_tests SET status='cancelled' WHERE run_id=? AND status='queued'", (r["id"],))
            changed += 1
        for r in c.execute("SELECT r.id, r.created, h.enabled, h.revoked, h.removed, h.last_seen FROM runs r JOIN hosts h ON h.id=r.host_id "
                           "WHERE r.status='queued'").fetchall():
            why = None
            if r["removed"] or r["revoked"]:
                why = "host was removed or its credential revoked"
            elif not r["enabled"]:
                why = "host is disabled"
            elif (not r["last_seen"] or now - r["last_seen"] > config.HEARTBEAT_OFFLINE_S) and now - r["created"] > config.QUEUE_UNAVAILABLE_S:
                why = f"host was offline for more than {config.QUEUE_UNAVAILABLE_S // 60} minutes after the run was queued"
            if why:
                c.execute("UPDATE runs SET status='unavailable', finished=?, error=? WHERE id=?", (now, why, r["id"]))
                c.execute("UPDATE run_tests SET status='cancelled' WHERE run_id=? AND status='queued'", (r["id"],))
                changed += 1
        c.execute("DELETE FROM agent_nonces WHERE expires < ?", (now,))
        c.execute("DELETE FROM sessions WHERE expires < ?", (now,))
    if changed:
        bump()
    return changed


class Reaper:
    def __init__(self, interval=5.0):
        self.interval = interval
        self._stop = threading.Event()
        self._t = None

    def start(self):
        self._stop.clear()
        self._t = threading.Thread(target=self._loop, name="reaper", daemon=True)
        self._t.start()

    def stop(self):
        self._stop.set()
        if self._t:
            self._t.join(timeout=10)

    def _loop(self):
        while not self._stop.wait(self.interval):
            try:
                reap()
            except Exception:
                traceback.print_exc()


reaper = Reaper()
