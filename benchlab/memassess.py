"""Memory-result qualification: what a stored STREAM-style or latency result can and cannot be taken to mean.

Computed at read time from what was recorded (workload version, parameters, series, snapshot) plus the owner-supplied
memory configuration annotation, so historical results are explained, never rewritten. Each flag carries a level
(crit: the value cannot be what its label says; warn: likely contaminated; info: context) and a plain explanation.

Theoretical peak DRAM bandwidth = channels x MT/s x 8 bytes (64-bit DDR channel), in decimal MB/s. Sustained STREAM
triad on real servers typically reaches 60-85 % of it; a value above 100 % cannot be DRAM traffic.
"""
from benchcore import benchmarks

STREAM_TESTS = ("mem.stream", "mem.stream_scaling", "mem.numa")
MEM_ANNOTATION_KEYS = ("dimms", "channels", "mt_s", "source", "notes")
NEAR_PEAK = 0.95
BEST_MEDIAN_GAP = 1.05


def theoretical_mbs(ann):
    try:
        ch, mts = int(ann.get("channels") or 0), int(ann.get("mt_s") or 0)
    except (TypeError, ValueError, AttributeError):
        return None
    return ch * mts * 8 if ch > 0 and mts > 0 else None


def annotation_label(ann):
    if not ann:
        return None
    bits = [ann.get("dimms"), f"{ann['channels']} channels" if ann.get("channels") else None,
            f"{ann['mt_s']} MT/s" if ann.get("mt_s") else None]
    return ", ".join(b for b in bits if b) or None


def _host_view(run):
    """Host facts for cache_bound from the immutable snapshot (or the current inventory for runs without one)."""
    snap = run.get("snapshot") or {}
    s = snap.get("summary") or run.get("host_summary") or {}
    lat = (run.get("tests_by_id") or {}).get("mem.latency") or {}
    caches = (((lat.get("series") or {}).get("latency") or {}).get("analysis") or {}).get("reported_caches") or {}
    facts = ((run.get("env") or {}).get("facts") or {})
    return {"caches": facts.get("caches") or caches, "cache_detail": facts.get("cache_detail"),
            "platform": facts.get("platform") or s.get("platform"),
            "llc_bytes_total": s.get("llc_bytes_total"), "virt": s.get("virt"), "cpu": s.get("cpu"),
            "physical_cores": s.get("physical_cores") or s.get("vcpu_topology"), "threads": s.get("threads")}


def _flag(out, level, test, code, text):
    out.append({"level": level, "test": test, "code": code, "text": text})


def _mib(b):
    return f"{b / 1048576:.0f} MiB"


def assess(run, annotation=None):
    """{"theoretical_mbs", "annotation", "flags": [...], "classification": {test_id: str}} for one loaded run
    (benchlab.analysis.load_run shape: tests_by_id with parsed params/series/metrics)."""
    flags, cls = [], {}
    ann = annotation if annotation is not None else ((run.get("hw_annotation") or {}).get("memory") or {})
    peak = theoretical_mbs(ann)
    host = _host_view(run)
    peak_label = annotation_label(ann)
    darwin = host.get("platform") == "macos"
    if darwin and host.get("virt") in (None, "", "bare metal") and not peak:
        # Apple Mac mini (2024) and MacBook Pro (2024) chip specifications, decimal MB/s.
        peak = {"Apple M4": 120000, "Apple M4 Pro": 273000}.get(host.get("cpu"))
        if peak:
            peak_label = f"{host['cpu']} unified memory bandwidth, Apple specification"
    bound, basis, _ = benchmarks.cache_bound(host)
    virt = host.get("virt")
    tests = run.get("tests_by_id") or {}
    for tid in STREAM_TESTS:
        t = tests.get(tid)
        if not t or t.get("status") != "done":
            continue
        v = t.get("workload_v") or 1
        p, series = t.get("params") or {}, t.get("series") or {}
        metrics = {m["key"]: m["value"] for m in t.get("metrics") or []}
        verdict = "dram" if v >= 2 and p.get("dram_qualified") else "dram (methodology 1)" if v < 2 else "cache-assisted"
        if v < 2:
            _flag(flags, "info", tid, "methodology-1",
                  "Methodology 1: arrays were sized from the reported last-level cache only (L2 ignored, virtual topologies trusted), threads floated unpinned and "
                  "a single trial was taken. Not comparable with methodology 2 results.")
        array = p.get("array_mib")
        if array and bound and array * 1048576 < 4 * bound:
            frac = bound / (3 * array * 1048576)
            share = "the whole working set" if frac >= 1 else f"up to {frac * 100:.0f}% of the working set"
            text = (f"Each array was {array} MiB, below STREAM's rule of 4× the cache that could hold it ({_mib(4 * bound)}; "
                    f"cache bound {_mib(bound)}: {basis}). {share[0].upper() + share[1:]} could be cache-resident.")
            if frac > 0.25:
                verdict = "cache-assisted"
                _flag(flags, "warn", tid, "working-set", text + " This is not a sustained DRAM bandwidth measurement.")
            else:
                _flag(flags, "info", tid, "working-set-minor", text + " The result is DRAM-dominated; the cache share "
                      "inflates it by at most a few percent and equally for runs with the same sizing on the same CPU.")
        pts = (series.get("scaling") or {}).get("points") or []
        detail_l3 = ((host.get("cache_detail") or {}).get("L3") or {}).get("size_bytes")
        untrusted = host.get("virt") not in (None, "", "bare metal", "root partition")
        l3_inst = detail_l3 or ((host.get("caches") or {}).get("L3") or host.get("llc_bytes_total") if untrusted else None)
        if pts and array and l3_inst and benchmarks._vendor(host) != "intel":
            cores = host.get("physical_cores") or 0
            for q in pts:
                slice_b = 3 * array * 1048576 / q["x"]
                if q["x"] > 1 and slice_b <= l3_inst and (not cores or q["x"] <= cores):
                    _flag(flags, "warn", tid, "slice-fits-l3",
                          f"At {q['x']} threads each thread's slice of the working set ({slice_b / 1048576:.1f} MiB) fits in "
                          f"one {_mib(l3_inst)} L3 instance; on CPUs with one L3 per core or CCX (EPYC 7F52: 16 × 16 MB) "
                          "every slice can stay in its own L3, so that point measures aggregate L3 bandwidth.")
                    break
        for a in benchmarks.scaling_anomalies(pts) if pts else []:
            verdict = "cache-assisted"
            _flag(flags, "warn", tid, "scaling-spike",
                  f"Triad at {a['threads']} threads ({a['value']:,.0f} MB/s) is {a['value'] / a['previous_max']:.1f}× every "
                  f"lower thread count and collapses at higher counts ({a['later_max']:,.0f} MB/s): a cache-resident or "
                  "disturbed point, not a bandwidth plateau.")
        if peak:
            vals = [(k, val) for k, val in metrics.items() if k.endswith("_mbs") or k in ("peak_triad", "single_triad",
                                                                                         "local_triad", "remote_triad")]
            vals += [(f"{q['x']}-thread {k.split('_')[0]}", q[k]) for q in pts for k in ("triad_mbs", "copy_mbs") if q.get(k)]
            vals += [(f"trial {i} {k}", tr[k]["mb_s"]) for i, tr in enumerate(series.get("trials") or [], 1)
                     for k in sorted(tr) if isinstance(tr[k], dict) and tr[k].get("mb_s")]
            over = [(k, val) for k, val in vals if val > peak]
            near = [(k, val) for k, val in vals if NEAR_PEAK * peak < val <= peak]
            if over:
                verdict = "implausible"
                k, val = max(over, key=lambda x: x[1])
                _flag(flags, "crit", tid, "exceeds-theoretical",
                      f"{k.replace('_mbs', '').replace('_', ' ')} = {val:,.0f} MB/s exceeds the theoretical DRAM peak of "
                      f"{peak:,.0f} MB/s ({peak_label}) by {(val / peak - 1) * 100:.0f}%. It cannot be DRAM "
                      f"traffic. {len(over)} value(s) in this test are above the physical limit.")
            elif near:
                k, val = max(near, key=lambda x: x[1])
                _flag(flags, "warn", tid, "near-theoretical",
                      f"{k.replace('_mbs', '').replace('_', ' ')} = {val:,.0f} MB/s is {val / peak * 100:.0f}% of the "
                      f"theoretical DRAM peak ({peak:,.0f} MB/s). Sustained STREAM rarely exceeds ~85%; suspect cache assistance.")
        gaps = [tr["triad"]["mb_s"] / tr["triad"]["mb_s_median"] for tr in series.get("trials") or []
                if isinstance(tr.get("triad"), dict) and tr["triad"].get("mb_s_median")]
        if gaps and benchmarks._median(gaps) > BEST_MEDIAN_GAP:
            g = benchmarks._median(gaps)
            timing = p.get("timing") or "thread-0 clock after barrier (native 2.0)"
            _flag(flags, "warn", tid, "best-median-gap",
                  f"The best triad repetition is {(g - 1) * 100:.0f}% above the median repetition (typical: 1-3%). "
                  + ("Repetitions vary strongly, and native 2.0 timed each repetition from thread 0's clock, which "
                     "under-times it when thread 0 is descheduled and lets best-of selection favour those repetitions. "
                     "Either way the headline leans high; the median repetition "
                     f"({benchmarks._median([tr['triad']['mb_s_median'] for tr in series['trials']]):,.0f} MB/s) "
                     "is the safer figure." if "2.0" in timing else
                     "Repetitions vary strongly (host contention or placement): prefer the median repetition "
                     f"({benchmarks._median([tr['triad']['mb_s_median'] for tr in series['trials']]):,.0f} MB/s)."))
        imb = metrics.get("triad_imbalance")
        if imb and imb > 1.5:
            _flag(flags, "warn", tid, "imbalance",
                  f"Triad threads finished up to {imb:.1f}× apart: the wall time measures stragglers (descheduled vCPUs, "
                  "host contention) as much as the memory system.")
        cv = metrics.get("triad_trial_cv")
        if cv and cv > 5:
            _flag(flags, "warn", tid, "variability", f"Trial-to-trial variation is {cv:.1f}% (CV): treat differences "
                                                      "smaller than about twice this as noise.")
        cls[tid] = verdict
    lat = tests.get("mem.latency")
    if lat and lat.get("status") == "done":
        v = lat.get("workload_v") or 1
        p = lat.get("params") or {}
        pts = ((lat.get("series") or {}).get("latency") or {}).get("points") or []
        if v < 2:
            _flag(flags, "info", "mem.latency", "methodology-1",
                  "Methodology 1 latency: one 0.8 s pass per size, unpinned, page size left to the host's transparent "
                  "huge-page policy. Large-set values include an uncontrolled share of TLB-miss cost and run-to-run noise "
                  "that was not measured.")
            ys = [q["ns"] for q in pts if q["x"] >= 32768]
            if len(ys) >= 3 and any(b < a * 0.9 for a, b in zip(ys, ys[1:])):
                _flag(flags, "warn", "mem.latency", "non-monotonic",
                      "Latency falls by more than 10% between successive large working sets, which a single memory "
                      "hierarchy cannot do: single-pass noise of that order is present, so differences under ~10% between "
                      "runs are not significant.")
        if pts and bound and pts[-1]["x"] * 1024 < 4 * bound:
            _flag(flags, "info", "mem.latency", "largest-set",
                  f"The largest set ({pts[-1]['x'] // 1024} MiB) is under 4× the cache bound ({_mib(4 * bound)}). For a single "
                  "thread on chiplet CPUs only the core's own L3 slice is reachable, so the point is usually DRAM, but this "
                  "is not guaranteed.")
        if darwin:
            page_bytes = p.get("page_bytes")
            sized = pts and bound and pts[-1]["x"] * 1024 >= 4 * bound
            page = f"{page_bytes // 1024} KiB base pages" if isinstance(page_bytes, int) and page_bytes > 0 else "system pages"
            cls["mem.latency"] = f"{'dram+tlb' if sized else 'cache/DRAM sweep'} ({page})"
        else:
            cls["mem.latency"] = "dram+tlb (4 KiB pages)" if v >= 2 else "dram+tlb (page size uncontrolled)"
    if darwin and (set(STREAM_TESTS) | {"mem.latency"}) & set(cls):
        _flag(flags, "info", None, "macos-placement",
              "macOS schedules these workers across performance and efficiency cores. Core type and migration are uncontrolled. "
              "The CPU shares unified memory bandwidth with other SoC users.")
    if virt == "root partition":
        _flag(flags, "info", None, "root-partition",
              "Measured natively on Windows running as the Hyper-V root partition (WSL2, VBS or the Hyper-V role is active): "
              "the processor and cache topology are physical and threads are placed by the Windows scheduler, but the "
              "hypervisor is present underneath.")
    if virt == "wsl":
        _flag(flags, "info", None, "wsl",
              "Measured inside WSL2: Hyper-V schedules the virtual CPUs on physical cores and may move them, Windows host "
              "activity competes for the same cores, and the guest sees a virtual cache topology (one L3 instance). "
              "Thread pinning binds virtual CPUs only.")
    return {"theoretical_mbs": peak, "annotation": ann or None, "annotation_label": peak_label,
            "cache_bound_bytes": bound, "cache_bound_basis": basis, "flags": flags, "classification": cls}


def validate_annotation(d):
    """Normalise an owner-supplied memory configuration. Raises ValueError."""
    if not isinstance(d, dict):
        raise ValueError("annotation must be an object")
    out = {}
    for k in ("dimms", "source", "notes"):
        v = d.get(k, "")
        if not isinstance(v, str) or len(v) > 300:
            raise ValueError(f"{k} must be text of at most 300 characters")
        out[k] = v.strip()
    for k, lo, hi in (("channels", 1, 64), ("mt_s", 400, 12800)):
        v = d.get(k)
        if v in (None, ""):
            out[k] = None
            continue
        if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
            raise ValueError(f"{k} must be a whole number between {lo} and {hi}")
        out[k] = v
    out["source"] = out["source"] or "owner"
    return out
