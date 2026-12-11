"""Comparison, comparability, regression detection and export.

The rule throughout: two values are compared as equivalent only when the workload definition, tool version and every
parameter that changes the measured quantity are identical. Different hosts are allowed (that is the point of a
cross-host comparison) but are always labelled, with CPU allocation and start-of-run load shown for context.
"""
import csv
import io
import json
import statistics
import time

from benchcore import benchmarks

from . import db, memassess

HEADLINES = [
    ("cpu.int_single", "eps", "CPU single-thread", "events/s", True),
    ("cpu.int_multi", "eps", "CPU multi-thread", "events/s", True),
    ("mem.stream", "triad_mbs", "DRAM triad bandwidth", "MB/s", True),
    ("mem.latency", "mem_ns", "Memory latency (largest set)", "ns", False),
    ("sto.rand", "read_iops", "Storage 4K random read", "IOPS", True),
    ("sto.seq", "read_mib", "Storage sequential read", "MiB/s", True),
]
PARAM_KEYS = ("threads", "array_mib", "working_set_mib", "block", "ladder", "sizes_kib", "file_mb", "filesystem", "scratch",
              "cpu_max_prime", "block_bytes", "method", "mem_nodes", "cpu_node", "page_bytes", "placement",
              "direct_io", "array_bytes", "software", "dictionary_mib", "level", "library")
SNAPSHOT_KEYS = ("cpu", "threads", "sockets", "physical_cores", "vcpu_topology", "ram_gib", "numa_nodes", "kernel", "os",
                 "microcode", "bios", "governor", "virt", "dimms", "disks")


def load_run(rid):
    r = db.one("SELECT r.*, h.name host, h.display_name host_display, h.classification host_class, h.removed host_removed, "
               "h.inventory host_inventory FROM runs r JOIN hosts h ON h.id=r.host_id WHERE r.id=?", (rid,))
    if not r:
        return None
    r["config"] = db.jl(r["config"], {})
    r["env"] = db.jl(r["env"], {}) or {}
    r["snapshot"] = db.jl(r["snapshot"])
    r["power"] = db.jl(r["power"])
    r["hw_annotation"] = db.jl(r.get("hw_annotation"), {}) or {}
    inv = db.jl(r.pop("host_inventory"), {}) or {}
    r["host_summary"] = inv.get("summary") or {}
    tests = {}
    for t in db.query("SELECT * FROM run_tests WHERE run_id=? ORDER BY seq", (rid,)):
        t["metrics"] = db.jl(t["metrics"], []) or []
        t["params"] = db.jl(t["params"], {}) or {}
        t["series"] = db.jl(t["series"], {}) or {}
        t["commands"] = db.jl(t["commands"], []) or []
        t["notes"] = db.jl(t["notes"], []) or []
        t["power"] = db.jl(t["power"])
        tests[t["test_id"]] = t
    r["tests_by_id"] = tests
    return r


def set_annotation(rid, mem, actor):
    """Set (or with mem=None remove) the memory part of a run's hardware annotation, with an audit record."""
    r = db.one("SELECT hw_annotation FROM runs WHERE id=?", (rid,))
    ann = db.jl(r["hw_annotation"], {}) or {}
    before = ann.get("memory")
    if mem is None:
        ann.pop("memory", None)
    else:
        ann["memory"] = dict(mem, entered_by=actor, entered_at=time.time())
    db.execute("UPDATE runs SET hw_annotation=? WHERE id=?", (json.dumps(ann) if ann else None, rid))
    db.audit(actor, "run.annotate", rid, {"before": before, "after": ann.get("memory")})
    return ann


def mem_annotation(run):
    return (run.get("hw_annotation") or {}).get("memory") or {}


def tool_version(run, test):
    spec = benchmarks.TESTS.get(test["test_id"], {})
    return test.get("tool_version") or (run["env"].get("tool_versions") or {}).get(spec.get("tool"))


def _alloc(run):
    s = (run.get("snapshot") or {}).get("summary") or run.get("host_summary") or {}
    facts = (run.get("env") or {}).get("facts") or {}
    return {"class": run.get("host_class"), "logical": s.get("threads"), "usable": s.get("usable_cpus"),
            "virt": s.get("virt"), "platform": facts.get("platform") or s.get("platform") or "linux"}


def cfg_value(cfg, k):
    v = (cfg or {}).get(k)
    return benchmarks.DEFAULTS.get(k) if v is None else v


def comparability(a, b, test_id):
    """(comparable, reasons, context) for test_id between runs a and b."""
    reasons, context = [], []
    ta, tb = a["tests_by_id"].get(test_id), b["tests_by_id"].get(test_id)
    if not ta or not tb:
        return False, ["test not present in both runs"], context
    va, vb = ta.get("workload_v") or 1, tb.get("workload_v") or 1
    if va != vb:
        reasons.append(f"workload definition changed (v{va} vs v{vb})")
    spec = benchmarks.TESTS.get(test_id, {"compare": [], "tool": None})
    for k in spec["compare"]:
        # A key a run's record lacks (it predates the key) means the catalogue default, which is what that run measured.
        ca, cb = cfg_value(a["config"], k), cfg_value(b["config"], k)
        if ca != cb:
            reasons.append(f"{k.replace('_', ' ')} differs ({ca} vs {cb})")
    for k in PARAM_KEYS:
        if k in ta["params"] or k in tb["params"]:
            pa, pb = ta["params"].get(k), tb["params"].get(k)
            if pa is not None and pb is not None and pa != pb:
                reasons.append(f"{k.replace('_', ' ')} differs ({_short(pa)} vs {_short(pb)})")
    ja, jb = ta["params"].get("jobs"), tb["params"].get("jobs")
    if ja and jb and [(j.get("bs"), j.get("iodepth"), j.get("rw"), j.get("direct"), j.get("numjobs") or 1) for j in ja] != \
            [(j.get("bs"), j.get("iodepth"), j.get("rw"), j.get("direct"), j.get("numjobs") or 1) for j in jb]:
        reasons.append("fio job parameters differ")
    if test_id in memassess.STREAM_TESTS or test_id == "mem.latency":
        pa, pb = _alloc(a)["platform"], _alloc(b)["platform"]
        if pa != pb and "macos" in (pa, pb):
            reasons.append("macOS scheduler-managed workers differ from the other platform's memory placement")
            if test_id == "mem.latency":
                reasons.append("macOS base-page latency uses a different TLB workload")
        qa, qb = memassess.assess(a).get("classification", {}), memassess.assess(b).get("classification", {})
        for run, q in ((a, qa), (b, qb)):
            if q.get(test_id) in ("cache-assisted", "implausible"):
                reasons.append(f"run #{run['id']} is not a DRAM measurement ({q[test_id]})")
        la, lb = memassess.annotation_label(mem_annotation(a)), memassess.annotation_label(mem_annotation(b))
        if la != lb:
            context.append(f"memory configuration: {la or 'not recorded'} vs {lb or 'not recorded'}")
        va_, vb_ = (_alloc(a).get("virt"), _alloc(b).get("virt"))
        if va_ != vb_:
            context.append(f"execution environment differs ({va_} vs {vb_})")
        elif va_ == "wsl":
            context.append("both runs inside WSL2: host scheduling and contention are uncontrolled")
    if spec.get("tool") == "cpubench":
        # One source on every platform: comparable when placement (a recorded param, checked above), helper version and
        # workload version match. Platform, compiler and execution environment are context, as for the memory helpers.
        pa, pb = ta["params"].get("cpubench_platform"), tb["params"].get("cpubench_platform")
        if pa and pb and pa != pb:
            context.append(f"platform differs ({pa} vs {pb}); same kernel source")
        ca, cb = ta["params"].get("compiler"), tb["params"].get("compiler")
        if ca and cb and ca != cb:
            context.append(f"different compilers: {ca} vs {cb}")
        va_, vb_ = (_alloc(a).get("virt"), _alloc(b).get("virt"))
        if va_ != vb_:
            context.append(f"execution environment differs ({va_} vs {vb_})")
        sa, sb = ta["params"].get("smt_shared_cores"), tb["params"].get("smt_shared_cores")
        if sa is not None and sb is not None and bool(sa) != bool(sb):
            context.append("SMT siblings shared by workers in only one of the runs")
    if spec.get("tool") == "gpubench":
        for key in ("device", "driver", "platform"):
            left, right = (test["params"].get(key) for test in (ta, tb))
            if left and right and left != right:
                context.append(f"GPU {key} differs ({_short(left)} vs {_short(right)})")
    if spec.get("browser"):
        ba, bb = ((r.get("env") or {}).get("browser") or {} for r in (a, b))
        if ba.get("browser") and bb.get("browser") and ba["browser"] != bb["browser"]:
            reasons.append(f"browser differs ({ba['browser']} vs {bb['browser']})")
        software_runs = []
        for run, browser in ((a, ba), (b, bb)):
            software = ((browser.get("webgpu") or {}).get("software") if test_id.startswith("web.gpu.")
                        else browser.get("software_rendering"))
            if software:
                context.append(f"run #{run['id']} used software rendering")
                software_runs.append(run["id"])
        if len(software_runs) == 1:
            reasons.append("software rendering detected in only one run")
        field = "webgpu" if test_id.startswith("web.gpu.") else "webgl"
        da, db_ = (browser.get(field) or {} for browser in (ba, bb))
        name = lambda d: d.get("renderer") or d.get("description") or d.get("device")
        if name(da) and name(db_) and name(da) != name(db_):
            context.append(f"renderer differs ({_short(name(da))} vs {_short(name(db_))})")
    tva, tvb = tool_version(a, ta), tool_version(b, tb)
    if tva and tvb and tva != tvb:
        reasons.append(f"{spec['tool']} version differs ({tva} vs {tvb})")
    elif not (tva and tvb):
        context.append(f"{spec['tool']} version not recorded for both runs")
    if a["host_id"] != b["host_id"]:
        aa, ab = _alloc(a), _alloc(b)
        context.append(f"cross-host: {a['host_display'] or a['host']} ({aa['class']}, {aa['logical']} logical CPUs) vs "
                       f"{b['host_display'] or b['host']} ({ab['class']}, {ab['logical']} logical CPUs)")
        if {aa["class"], ab["class"]} & {"physical"} and {aa["class"], ab["class"]} & {"vm", "container"}:
            context.append("physical vs virtual: guest CPU allocation and contention from other guests on the hypervisor "
                           "are not controlled; compare equal worker counts only")
    for run in (a, b):
        la = (run["env"].get("loadavg") or [None])[0]
        busy = run["env"].get("cpu_busy_pct")
        cpus = _alloc(run)["usable"] or _alloc(run)["logical"]
        if la is not None and cpus and la / cpus > 0.25:
            context.append(f"run #{run['id']} started under load ({la:.2f} on {cpus} CPUs)")
        elif busy is not None and busy > 25:
            context.append(f"run #{run['id']} started with the CPUs {busy:.0f}% busy")
    return not reasons, reasons, context


def _short(v):
    s = json.dumps(v) if not isinstance(v, str) else v
    return s if len(s) <= 40 else s[:37] + "…"


def snapshot_diff(runs):
    """Configuration differences across runs (CPU, memory population, BIOS, kernel, microcode…)."""
    out = []
    fps = [(r["id"], ((r.get("snapshot") or {}).get("fingerprint")) or None) for r in runs]
    for k in SNAPSHOT_KEYS:
        vals = {rid: (fp or {}).get(k) for rid, fp in fps if fp}
        if len(vals) >= 2 and len({json.dumps(v, sort_keys=True) for v in vals.values()}) > 1:
            out.append({"key": k, "values": {str(rid): v for rid, v in vals.items()}})
    missing = [rid for rid, fp in fps if not fp]
    return {"differences": out, "no_snapshot": missing}


def run_overview(r):
    """Hardware, allocation, storage target and power context of a run for the comparison overview. Everything comes
    from what the run recorded (its immutable snapshot, parameters and power), never from the host's current state;
    fields the run did not record are None."""
    snap = r.get("snapshot") or {}
    s, fp = snap.get("summary") or {}, snap.get("fingerprint") or {}
    facts = (r.get("env") or {}).get("facts") or {}
    mem = mem_annotation(r)
    sto = next((t for tid, t in r["tests_by_id"].items() if tid.startswith(("sto.", "mac.storage")) and t["status"] == "done"), None)
    sp = (sto or {}).get("params") or {}
    jobs = sp.get("jobs") or []
    ram_kib = s.get("ram_kib") or facts.get("mem_total_kib")
    power = r.get("power") or {}
    test_power = {tid: {"avg_w": t["power"].get("avg_w"), "source": t["power"].get("source")}
                  for tid, t in r["tests_by_id"].items() if isinstance(t.get("power"), dict) and t["power"].get("avg_w") is not None}
    return {
        "cpu": s.get("cpu") or fp.get("cpu") or facts.get("cpu_model"),
        "sockets": s.get("sockets") or fp.get("sockets"),
        "physical_cores": s.get("physical_cores") or fp.get("physical_cores") or facts.get("physical_cores"),
        "vcpu_topology": s.get("vcpu_topology"),
        "logical_cpus": s.get("threads") or facts.get("logical_cpus"),
        "numa_nodes": s.get("numa_nodes") or len(facts.get("numa") or []) or None,
        "ram_gib": round(ram_kib / 1048576, 1) if ram_kib else fp.get("ram_gib"),
        "virt": s.get("virt") or fp.get("virt"),
        "dimms": fp.get("dimms") or None,
        "memory": {"label": memassess.annotation_label(mem) or None, "dimms": mem.get("dimms"), "channels": mem.get("channels"),
                   "mt_s": mem.get("mt_s"), "source": mem.get("source")} if mem else None,
        "threads": (r.get("config") or {}).get("max_threads"),
        "storage": {"scratch": sp.get("scratch"), "path": sp.get("scratch_path"), "filesystem": sp.get("filesystem"),
                    "file_mb": sp.get("file_mb"), "jobs": [{k: j.get(k) for k in ("name", "bs", "iodepth", "numjobs")} for j in jobs]}
        if sto else None,
        "power": {k: {"avg_w": v.get("avg_w") if v.get("avg_w") is not None else v.get("load_w"), "basis": v.get("basis"),
                      "shared": v.get("shared")} for k, v in power.items() if isinstance(v, dict)},
        "test_power": test_power,
        "agent_version": (r.get("env") or {}).get("agent_version"),
    }


def compare(ids):
    runs = [r for r in (load_run(i) for i in ids) if r]
    base = runs[0] if runs else None
    rows = {}
    for r in runs:
        for t in r["tests_by_id"].values():
            if t["status"] != "done":
                continue
            for m in t["metrics"]:
                k = f"{t['test_id']}::{m['key']}"
                spec = benchmarks.TESTS.get(t["test_id"], {})
                row = rows.setdefault(k, {"key": k, "test": t["test_id"], "test_title": spec.get("title", t["test_id"]),
                                          "category": spec.get("category"), "label": m["label"], "unit": m["unit"],
                                          "hib": m["hib"], "values": {}, "comparable": {}, "reasons": {}, "context": {}})
                row["values"][str(r["id"])] = m["value"]
    for row in rows.values():
        for r in runs:
            if str(r["id"]) not in row["values"] or r is base:
                continue
            ok, reasons, ctx = comparability(base, r, row["test"])
            row["comparable"][str(r["id"])] = ok
            row["reasons"][str(r["id"])] = reasons
            row["context"][str(r["id"])] = ctx
    return runs, list(rows.values()), snapshot_diff(runs)


# Comparison overview: a deliberately short list. Each entry: (section, id, label, test, metric key, unit, higher-is-better,
# note). DRAM figures come only from the STREAM-style test (never the cache-resident sysbench memory tests) and power only
# from what was measured, labelled with its scope: RAPL is CPU package + DRAM, not the whole system.
OVERVIEW = [
    ("cpu", "cpu_single", "Integer, single thread", "cpu.int_single", "eps", "events/s", True, "sysbench cpu, 1 thread"),
    ("cpu", "cpu_multi", "Integer, multithread", "cpu.int_multi", "eps", "events/s", True, "sysbench cpu, benchmark threads"),
    ("cpu", "cpu_float", "Floating point, multithread", "cpu.float", "multi_ops", "bogo-ops/s", True, "stress-ng matrix product"),
    ("cpu", "cpu_compress", "Compression, multithread", "cpu.compress", "multi_ops", "bogo-ops/s", True, "stress-ng zlib"),
    ("cpu", "cpu_crypto", "AES-256-GCM, multithread", "cpu.crypto", "aes-256-gcm_n", "MB/s", True, "openssl speed, 8 KiB blocks"),
    ("memory", "dram_bw", "Sustained DRAM bandwidth", "mem.stream", "triad_mbs", "MB/s", True, "STREAM-style triad, cache-proof arrays"),
    ("memory", "dram_lat", "Memory latency, largest set", "mem.latency", "mem_ns", "ns", False, "pointer chase, DRAM-sized working set"),
    ("memory", "numa_bw", "NUMA remote / local bandwidth", "mem.numa", "remote_bw_ratio", "%", True, "triad, remote node vs local"),
    ("memory", "numa_lat", "NUMA remote latency", "mem.numa", "remote_ns", "ns", False, "pointer chase, remote node"),
    ("storage", "seq_read", "Sequential read", "sto.seq", "read_mib", "MiB/s", True, "fio, direct I/O"),
    ("storage", "seq_write", "Sequential write", "sto.seq", "write_mib", "MiB/s", True, "fio, direct I/O"),
    ("storage", "rand_read", "Random read IOPS", "sto.rand", "read_iops", "IOPS", True, "fio, direct I/O"),
    ("storage", "rand_write", "Random write IOPS", "sto.rand", "write_iops", "IOPS", True, "fio, direct I/O"),
    ("storage", "lat_r95", "QD1 read latency p95", "sto.latency", "read_p95", "µs", False, "fio 4 KiB QD1"),
    ("storage", "lat_r99", "QD1 read latency p99", "sto.latency", "read_p99", "µs", False, "fio 4 KiB QD1"),
    ("storage", "lat_w99", "QD1 write latency p99", "sto.latency", "write_p99", "µs", False, "fio 4 KiB QD1"),
    ("power", "pkg_w", "CPU package + DRAM power, multithread integer", "cpu.int_multi", "@power", "W", False,
     "RAPL energy counters during the test: excludes PSU, fans, disks and the rest of the system"),
    ("power", "eff", "Multithread integer per package watt", "cpu.int_multi", "@eff", "events/s per W", True,
     "integer throughput ÷ RAPL package + DRAM power over the same test"),
    ("power", "sys_w", "Whole-system power (wall meter / iDRAC)", None, "@system", "W", False,
     "measured at the plug or by the BMC for the whole run"),
]


def _series_metric(t, key):
    """read_p95/write_p95 for sto.latency runs recorded before p95 became a metric: the run's own percentile series."""
    if t["test_id"] == "sto.latency" and key in ("read_p95", "write_p95"):
        for pt in ((t.get("series") or {}).get("percentiles") or {}).get("points") or []:
            if pt.get("x") == "p95":
                return pt.get("read_us" if key.startswith("read") else "write_us")
    return None


def _metric(run, test_id, key):
    t = run["tests_by_id"].get(test_id)
    if not t or t["status"] != "done":
        return None
    if key in ("@power", "@eff"):
        pw = t.get("power") if isinstance(t.get("power"), dict) else None
        if not pw or not pw.get("avg_w"):
            return None
        if key == "@power":
            return pw["avg_w"]
        eps = next((m["value"] for m in t["metrics"] if m["key"] == "eps"), None)
        return eps / pw["avg_w"] if eps else None
    v = next((m["value"] for m in t["metrics"] if m["key"] == key), None)
    return v if v is not None else _series_metric(t, key)


def _system_power(run):
    p = run.get("power") or {}
    for k in ("wall", "redfish"):
        v = p.get(k)
        if isinstance(v, dict):
            w = v.get("load_w") if v.get("load_w") is not None else v.get("avg_w")
            if w is not None:
                return w, k, bool(v.get("shared"))
    return None, None, False


def _pick(group, test_id, key):
    """Latest run of the group with a value for (test, key)."""
    for r in sorted(group, key=lambda x: x["id"], reverse=True):
        v = _system_power(r)[0] if key == "@system" else _metric(r, test_id, key)
        if v is not None:
            return r, v
    return None, None


def auto_groups(ids):
    """Combine complementary runs of one machine configuration (same host, CPU, socket/thread count, installed RAM and
    benchmark threads, no completed test in common) into one column, in first-seen order: e.g. a cpu-only and a
    memory-only run taken together. Runs that measured the same test stay apart, so a before/after pair is compared."""
    groups = []          # [key, ids, completed test ids]
    for i in ids:
        r = load_run(i)
        if not r:
            continue
        ov = run_overview(r)
        k = (r["host_id"], ov["cpu"], ov["sockets"], ov["logical_cpus"], round(ov["ram_gib"] or 0), ov["threads"])
        done = {t for t, x in r["tests_by_id"].items() if x["status"] == "done"}
        g = next((g for g in groups if g[0] == k and not g[2] & done), None)
        if g:
            g[1].append(i)
            g[2] |= done
        else:
            groups.append([k, [i], set(done)])
    return [g[1] for g in groups]


def compare_overview(groups):
    """Side-by-side overview of columns, each a group of runs of one machine configuration (e.g. a cpu-only and a
    memory-only run). The first column is the baseline. Each value comes from the latest run of its column that measured
    it; comparability is judged between the two runs that actually produced the two values."""
    cols = []
    for ids in groups:
        runs = [r for r in (load_run(i) for i in ids) if r]
        if runs:
            cols.append(runs)
    if not cols:
        return {"columns": [], "rows": []}
    columns = []
    for runs in cols:
        latest = max(runs, key=lambda r: r["id"])
        ov = run_overview(latest)
        merged_storage = next((run_overview(r)["storage"] for r in sorted(runs, key=lambda r: -r["id"]) if run_overview(r)["storage"]), None)
        hw = [run_overview(r) for r in runs]
        keys = ("cpu", "sockets", "physical_cores", "logical_cpus", "ram_gib")
        mismatch = [k for k in keys if len({json.dumps(h.get(k)) for h in hw}) > 1]
        mem = next((h["memory"] for h in hw if h.get("memory")), None)
        columns.append({"ids": [r["id"] for r in runs], "host": latest["host_display"] or latest["host"], "host_id": latest["host_id"],
                        "label": " · ".join(dict.fromkeys(r["label"] for r in runs if r.get("label"))) or None,
                        "profiles": list(dict.fromkeys(r["profile"] for r in runs if r.get("profile"))),
                        "first": min(r.get("finished") or r["created"] for r in runs), "last": max(r.get("finished") or r["created"] for r in runs),
                        "hardware": dict(ov, memory=mem, storage=merged_storage),
                        "threads": sorted({h["threads"] for h in hw if h.get("threads")}),
                        "hardware_mismatch": mismatch})
    base = cols[0]
    rows = []
    for sec, rid_, label, test, key, unit, hib, note in OVERVIEW:
        cells, bsrc = [], None
        bsrc, bval = _pick(base, test, key)
        for i, runs in enumerate(cols):
            src, v = _pick(runs, test, key)
            cell = {"value": v, "run": src["id"] if src else None}
            if i and src and bsrc:
                if test:
                    ok, reasons, ctx = comparability(bsrc, src, test)
                else:
                    ok, reasons, ctx = True, [], []
                if key in ("@power", "@eff"):
                    sa, sb = (bsrc["tests_by_id"][test].get("power") or {}).get("source"), (src["tests_by_id"][test].get("power") or {}).get("source")
                    if sa != sb:
                        ok, reasons = False, reasons + [f"power source differs ({sa} vs {sb})"]
                if key == "@system":
                    ka, kb = _system_power(bsrc)[1], _system_power(src)[1]
                    if ka != kb:
                        ok, reasons = False, [f"power measured differently ({ka} vs {kb})"]
                    if _system_power(bsrc)[2] or _system_power(src)[2]:
                        ctx = ctx + ["whole-chassis reading shared with other workloads on the machine"]
                if any(x.startswith("max threads differs") for x in reasons):   # the recorded param repeats the config key
                    reasons = [x for x in reasons if not x.startswith("threads differs")]
                cell.update(comparable=ok, reasons=reasons, context=ctx)
            cells.append(cell)
        if any(c["value"] is not None for c in cells):
            rows.append({"section": sec, "id": rid_, "label": label, "test": test, "key": key, "unit": unit, "hib": hib,
                         "note": note, "cells": cells})
    return {"columns": columns, "rows": rows,
            "not_recorded": ["Peak CPU temperature and sustained clock frequency are not recorded per run by the agent."]}


def regressions(limit_hosts=None):
    """Per host and headline metric: latest completed value against the median of up to five earlier comparable runs
    (at least two needed). Flagged when worse by more than max(5%, 3 × the baseline's median absolute deviation)."""
    out = []
    hosts = db.query("SELECT id, name, display_name FROM hosts WHERE removed IS NULL")
    for h in hosts:
        if limit_hosts and h["id"] not in limit_hosts:
            continue
        rids = [r["id"] for r in db.query("SELECT id FROM runs WHERE host_id=? AND status IN ('done','partial') ORDER BY id DESC LIMIT 40", (h["id"],))]
        if len(rids) < 3:
            continue
        runs = [load_run(i) for i in rids]
        for test, key, label, unit, hib in HEADLINES:
            have = [r for r in runs if test in r["tests_by_id"] and r["tests_by_id"][test]["status"] == "done"
                    and any(m["key"] == key for m in r["tests_by_id"][test]["metrics"])]
            if len(have) < 3:
                continue
            latest = have[0]
            prior = [r for r in have[1:] if comparability(latest, r, test)[0]][:5]
            if len(prior) < 2:
                continue
            val = lambda r: next(m["value"] for m in r["tests_by_id"][test]["metrics"] if m["key"] == key)
            pv = [val(r) for r in prior]
            med = statistics.median(pv)
            mad = statistics.median([abs(x - med) for x in pv]) / med * 100 if med else 0
            v = val(latest)
            change = (v - med) / med * 100 if med else 0
            worse = -change if hib else change
            band = max(5.0, 3 * mad)
            if worse > band:
                diff = snapshot_diff([prior[0], latest])
                out.append({"host_id": h["id"], "host": h["display_name"] or h["name"], "test": test, "key": key, "label": label,
                            "unit": unit, "hib": hib, "run_id": latest["id"], "value": v, "baseline_median": med,
                            "baseline_runs": [r["id"] for r in prior], "change_pct": change, "band_pct": band,
                            "config_changes": diff["differences"], "finished": latest["finished"]})
    return sorted(out, key=lambda x: -(x["finished"] or 0))


# ------------------------------------------------------------------ export
def export_rows(ids):
    rows = []
    for rid in ids:
        r = load_run(rid)
        if not r:
            continue
        for t in r["tests_by_id"].values():
            for m in t["metrics"] or []:
                rows.append([r["id"], r["host_display"] or r["host"], r["host_class"], r["profile"], r["label"], r["status"],
                             time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(r["finished"])) if r["finished"] else "",
                             t["test_id"], t.get("workload_v") or 1, m["key"], m["label"], m["value"], m["unit"],
                             "higher" if m["hib"] else "lower", t["params"].get("threads", ""), tool_version(r, t) or ""])
    return rows


EXPORT_HEADER = ["run_id", "host", "classification", "profile", "label", "status", "finished_utc", "test_id", "workload_v",
                 "metric", "metric_label", "value", "unit", "better", "threads", "tool_version"]


def to_csv(rows):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(EXPORT_HEADER)
    for row in rows:
        w.writerow([("'" + c) if isinstance(c, str) and c[:1] in ("=", "+", "-", "@", "\t", "\r", "\n") else c for c in row])
    return buf.getvalue()


def report_markdown(ids):
    runs, rows, diff = compare(ids)
    if not runs:
        return "# BenchLab comparison\n\nNo runs found.\n"
    base = runs[0]
    L = [f"# BenchLab comparison report", "", f"Generated {time.strftime('%d %b %Y %H:%M UTC', time.gmtime())}. "
         f"Baseline: run #{base['id']}.", "", "## Runs", "", "| Run | Host | Class | Profile | Label | Status | Finished |",
         "|---|---|---|---|---|---|---|"]
    for r in runs:
        L.append(f"| #{r['id']} | {r['host_display'] or r['host']} | {r['host_class']} | {r['profile']} | {r['label'] or ''} | "
                 f"{r['status']} | {time.strftime('%d %b %Y %H:%M', time.gmtime(r['finished'])) if r['finished'] else '—'} |")
    if diff["differences"]:
        L += ["", "## Configuration differences (from immutable run snapshots)", ""]
        for d in diff["differences"]:
            L.append(f"* **{d['key']}**: " + "; ".join(f"#{k}: {_short(v)}" for k, v in d["values"].items()))
    if diff["no_snapshot"]:
        L.append(f"\nRuns without a configuration snapshot (recorded before the distributed platform): "
                 + ", ".join(f"#{i}" for i in diff["no_snapshot"]))
    L += ["", "## Metrics", "", "| Test | Metric | " + " | ".join(f"#{r['id']}" for r in runs) + " | Comparable? |",
          "|---|---|" + "---|" * len(runs) + "---|"]
    for row in rows:
        cells = []
        for r in runs:
            v = row["values"].get(str(r["id"]))
            cells.append("—" if v is None else f"{v:,.4g} {row['unit']}")
        notes = [f"#{rid}: {', '.join(rs)}" for rid, rs in row["reasons"].items() if rs]
        L.append(f"| {row['test']} | {row['label']} | " + " | ".join(cells) + " | " + ("no — " + "; ".join(notes) if notes else "yes") + " |")
    ctxs = sorted({c for row in rows for cs in row["context"].values() for c in cs})
    if ctxs:
        L += ["", "## Context", ""] + [f"* {c}" for c in ctxs]
    L += ["", "Values from different workload versions, tool versions or parameters are listed but not treated as equivalent."]
    return "\n".join(L) + "\n"
