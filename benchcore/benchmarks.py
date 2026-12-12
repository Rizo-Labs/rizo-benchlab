"""Fixed, validated benchmark catalogue shared by the central server (validation, estimates, labels) and the agent
(execution). No user-supplied commands ever reach a shell: a job names catalogue test IDs and numeric parameters only.

Each test definition carries a workload version ``v``. Changing what a test measures (tool arguments, kernel, sizing
rule) must bump ``v`` so the comparison engine refuses to treat old and new results as equivalent.
"""
import json
import math
import os
import re
import shutil
import subprocess

from .runner import Skipped, ToolError, tool_path

# Storage parameters (agent 2.4.0+): 0 = the test's own default, so a run that does not set them measures exactly what
# earlier runs measured. Block sizes are KiB and must be a power of two; queue depth applies to the sequential, random and
# mixed tests (the QD1 latency test is QD1 by definition); jobs = fio numjobs against the same disposable file.
LIMITS = {"duration": (1, 60), "storage_mb": (64, 65536), "mem_mb": (16, 4096), "stream_mb": (0, 196608), "repeats": (1, 10),
          "sto_seq_bs_kib": (0, 16384), "sto_rand_bs_kib": (0, 1024), "sto_qd": (0, 256), "sto_jobs": (1, 64),
          "gpu_device": (-1, 31)}
# gpu_device (agent 2.7.0+): the native GPU tests' device, by its position in the host's compute device list (Hardware
# page); -1 lets the helper choose the first hardware GPU. Tests of other categories ignore it.
DEFAULTS = {"duration": 5, "storage_mb": 512, "mem_mb": 256, "stream_mb": 0, "repeats": 1,
            "sto_seq_bs_kib": 0, "sto_rand_bs_kib": 0, "sto_qd": 0, "sto_jobs": 1, "gpu_device": -1}
STORAGE_KEYS = ("sto_seq_bs_kib", "sto_rand_bs_kib", "sto_qd", "sto_jobs")
# Keys and ranges understood by agents older than 2.1.0 (benchcore methodology 1). The server must never send these
# agents anything else: their own validate_config refuses unknown keys. See benchlab.scheduler.agent_config.
LEGACY_LIMITS = {"duration": (1, 60), "storage_mb": (64, 8192), "mem_mb": (16, 1024), "stream_mb": (0, 196608)}
# Keys and ranges understood by agents 2.1.0 to 2.3.x (no storage parameters, storage file at most 8 GiB).
LIMITS_2_1 = {"duration": (1, 60), "storage_mb": (64, 8192), "mem_mb": (16, 4096), "stream_mb": (0, 196608), "repeats": (1, 10)}
STORAGE_PARAMS_AGENT = (2, 4, 0)
# Keys understood by agents 2.4.0 to 2.6.x (no GPU device selection).
GPU_AGENT = (2, 7, 0)
LIMITS_2_4 = {k: v for k, v in LIMITS.items() if k != "gpu_device"}


def agent_limits(version):
    """The config keys and ranges an agent of `version` (a 3-tuple) accepts."""
    if version < (2, 1, 0):
        return LEGACY_LIMITS
    if version < STORAGE_PARAMS_AGENT:
        return LIMITS_2_1
    if version < GPU_AGENT:
        return LIMITS_2_4
    return LIMITS
METHODOLOGY = 2          # memory methodology generation; bump with the workload versions of the memory tests
NATIVE_VERSION = "benchlab-native 2.1"   # 2.1: membw times each repetition from the earliest thread start


def ncpu():
    return os.cpu_count() or 1


def validate_config(cfg, ncpu_limit=None):
    """Return a normalised config or raise ValueError. Enforces all catalogue-level parameter limits.

    ncpu_limit is the host's permitted worker ceiling (logical CPUs, or a lower policy limit). The server passes the
    target host's value; the agent passes its own. Absent a value, this machine's CPU count is used.
    """
    if not isinstance(cfg, dict):
        raise ValueError("config must be an object")
    unknown = set(cfg) - set(LIMITS) - {"max_threads", "tests", "scratch"}
    if unknown:
        raise ValueError(f"unknown config keys: {', '.join(sorted(unknown))}")
    out = {}
    for key, (lo, hi) in LIMITS.items():
        v = cfg.get(key, DEFAULTS[key])
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi or (isinstance(v, float) and not v.is_integer()):
            raise ValueError(f"{key} must be a whole number between {lo} and {hi}")
        out[key] = int(v)
    if out["stream_mb"] and out["stream_mb"] < 96:
        raise ValueError("stream_mb must be 0 (automatic sizing) or at least 96")
    for key, lo in (("sto_seq_bs_kib", 4), ("sto_rand_bs_kib", 4)):
        v = out[key]
        if v and (v < lo or v & (v - 1)):
            raise ValueError(f"{key} must be 0 (test default) or a power of two from {lo} KiB")
    top = int(ncpu_limit or ncpu())
    mt = cfg.get("max_threads", top)
    if isinstance(mt, bool) or not isinstance(mt, int) or not 1 <= mt <= top:
        raise ValueError(f"max_threads must be between 1 and {top}")
    out["max_threads"] = mt
    if out["sto_jobs"] > top:
        raise ValueError(f"sto_jobs must be between 1 and {top} (the host's worker ceiling)")
    sc = cfg.get("scratch", "default")
    if not isinstance(sc, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", sc):
        raise ValueError("scratch must be the name of a scratch directory defined in the host's local policy")
    out["scratch"] = sc
    tests = cfg.get("tests")
    if not isinstance(tests, list) or not tests or len(tests) > len(TESTS):
        raise ValueError("tests must be a non-empty list of catalogue test IDs")
    for t in tests:
        if not isinstance(t, str) or t not in TESTS:
            raise ValueError(f"unknown test {str(t)[:40]!r}")
        if TESTS[t].get("browser"):
            raise ValueError(f"{t} runs in a browser (GPU page), not through an agent")
    out["tests"] = list(dict.fromkeys(tests))
    return out


def thread_ladder(n, marks=()):
    """1, 2, 4 … n, plus any topology marks below n (physical-core count, CPUs per NUMA node) so a scaling curve shows
    where SMT siblings and socket boundaries start."""
    s, t = [], 1
    while t < n:
        s.append(t)
        t *= 2
    s.append(n)
    s += [m for m in marks if isinstance(m, int) and 1 <= m < n]
    return sorted(set(s))


def topology_marks(host):
    """Worker counts where the topology changes, from the host facts the agent collects."""
    marks = [host.get("physical_cores")]
    nodes = host.get("numa") or []
    if len(nodes) > 1:
        marks.append(len(nodes[0].get("cpus") or []))
    return [m for m in marks if isinstance(m, int) and m > 0]


def metric(key, label, value, unit, hib=True):
    return {"key": key, "label": label, "value": round(float(value), 4), "unit": unit, "hib": hib}


def _num(rx, text, what):
    m = re.search(rx, text)
    if not m:
        raise ToolError(f"could not parse {what} from tool output")
    return float(m.group(1))


def _mac_json(ctx, operation, extra=()):
    out, _ = ctx.exec(["macbench", operation, str(ctx.cfg["duration"]), str(ctx.cfg["max_threads"]), *map(str, extra)],
                      ctx.cfg["duration"] + 45)
    try:
        return json.loads(out.splitlines()[-1])
    except (ValueError, IndexError):
        raise ToolError(f"macbench {operation} produced invalid JSON")


def t_mac_cpu(ctx):
    r = _mac_json(ctx, "cpu")
    return {"metrics": [metric("single_ops", "Integer operations/s (1 worker)", r["single_ops"], "ops/s"),
                        metric("multi_ops", f"Integer operations/s ({r['threads']} workers)", r["multi_ops"], "ops/s")],
            "params": {"threads": r["threads"], "method": r["method"], "placement": "scheduler-managed"}}


def t_mac_compress(ctx):
    r = _mac_json(ctx, "compress")
    return {"metrics": [metric("single_mib_s", "zlib compression (1 worker)", r["single_mib_s"], "MiB/s"),
                        metric("multi_mib_s", f"zlib compression ({r['threads']} workers)", r["multi_mib_s"], "MiB/s")],
            "params": {"threads": r["threads"], "library": "system zlib", "level": 6}}


def t_mac_crypto(ctx):
    r = _mac_json(ctx, "crypto")
    return {"metrics": [metric("aes_cbc_mib_s", "AES-256-CBC, 8 KiB blocks", r["aes_mib_s"], "MiB/s"),
                        metric("sha256_mib_s", "SHA-256, 8 KiB blocks", r["sha256_mib_s"], "MiB/s")],
            "params": {"library": "Apple CommonCrypto", "block_bytes": 8192, "threads": 1}}


def t_mac_storage(ctx):
    size = min(ctx.cfg["storage_mb"], int(ctx.policy.get("max_storage_mb") or 8192))
    if size < 64:
        raise Skipped("local storage policy is below the native scratch benchmark minimum of 64 MiB")
    ctx.workdir.mkdir(parents=True, exist_ok=True)
    path = ctx.workdir / "macbench-storage.dat"
    fs = storage_guard(ctx, path, size)
    facts = {}
    try:
        from .darwin import storage_facts
        facts = storage_facts(ctx.scratch_root)
    except (ImportError, AttributeError):
        pass
    if not facts.get("local") or str(facts.get("fs", "")).lower() not in ("apfs", "hfs", "hfs+"):
        raise Skipped("macOS storage benchmark requires verified local APFS or HFS scratch storage")
    ctx.status(f"macbench disposable scratch storage, {size} MiB")
    try:
        r = _mac_json(ctx, "storage", (str(path), size))
    finally:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
    return {"metrics": [metric("write_mib_s", "Sequential scratch write", r["write_mib_s"], "MiB/s"),
                        metric("read_mib_s", "Sequential scratch read", r["read_mib_s"], "MiB/s"),
                        metric("random_read_iops", "Random 4 KiB scratch reads", r["random_iops"], "IOPS")],
            "params": {"file_mb": size, "filesystem": facts.get("fs"), "device": facts.get("device"),
                       "mount": facts.get("mount"), "scratch_path": str(ctx.scratch_root), "direct_io": False,
                       "cache_note": "buffered filesystem I/O; OS cache may affect results"}}


def t_mac_7zip(ctx):
    # Tool resolution is fixed to the Homebrew ARM64 path by the runner; the agent does not accept user argv.
    threads = min(ctx.cfg["max_threads"], 2)
    dictionary_mib = 16
    out, _ = ctx.exec(["7zz", "b", "1", f"-mmt={threads}", f"-md={dictionary_mib}m"], ctx.cfg["duration"] + 60)
    m = re.search(r"Tot:\s+\d+\s+\d+\s+([\d.]+)", out)
    if not m:
        raise ToolError("7zz benchmark output did not contain a total rating")
    return {"metrics": [metric("mips", "7-Zip benchmark rating", float(m.group(1)), "MIPS")],
            "params": {"tool": "7zz", "threads": threads, "dictionary_mib": dictionary_mib,
                       "agent_memory_budget_mib": 768, "buffering": "7zz internal benchmark"}}


# ---------------------------------------------------------------- parsers (pure, unit tested)
# ---------------------------------------------------------------- native CPU kernels (cpubench: Linux, Windows, macOS)
CPUBENCH_VERSION = "benchlab-native cpubench 1"
CPUBENCH_PLACEMENT = {True: "pinned: cores first, nodes interleaved", False: "scheduler-managed"}


def parse_cpubench(out):
    try:
        r = json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise ToolError("cpubench produced invalid JSON")
    if r.get("cpubench") != 1 or not isinstance(r.get("rates"), list) or len(r["rates"]) != r.get("workers"):
        raise ToolError("cpubench output is not a version-1 result")
    if not r["total"] > 0:
        raise ToolError("cpubench measured no work")
    return r


def _cpubench(ctx, kernel, workers):
    pin = 0 if ctx.host.get("platform") == "macos" else 1
    d = ctx.cfg["duration"]
    out, _ = ctx.exec(["cpubench", kernel, str(d), str(workers), str(pin)], d + 30)
    r = parse_cpubench(out)
    if r["oversubscribed"]:
        ctx.note(f"{workers} workers exceed the {r['permitted_cpus']} CPUs this agent may use; some CPUs ran two workers")
    return r


def _placement_params(r):
    return {"placement": r["placement"], "compiler": r.get("compiler"), "cpubench_platform": r["platform"]}


def _smt_note(ctx, r, phys):
    if r["smt_shared_cores"]:
        ctx.note(f"{r['workers']} workers on {phys or '?'} physical cores: {r['smt_shared_cores']} cores ran two workers "
                 "(SMT siblings), so per-worker throughput is shared on those cores")


SLOW_WORKER = 0.9   # a worker below this fraction of the median worker is named in a note


def _slow_workers_note(ctx, r, what):
    """Name the workers well below the median, with CPU and node, so an imbalance can be traced to its CPUs."""
    rates = r["rates"]
    if len(rates) < 2:
        return
    med = sorted(rates)[len(rates) // 2]
    slow = sorted((x, i) for i, x in enumerate(rates) if x < SLOW_WORKER * med)
    if not slow:
        return
    where = lambda i: (f"CPU {r['cpus'][i]}" + (f" (node {r['nodes'][i]})" if r["nodes"][i] >= 0 else "")
                       if r["cpus"][i] >= 0 else f"worker {i}")
    shown = ", ".join(f"{where(i)} {x / med * 100:.0f} %" for x, i in slow[:6])
    more = f" and {len(slow) - 6} more" if len(slow) > 6 else ""
    ctx.note(f"{what}, {r['workers']} workers: {len(slow)} below {SLOW_WORKER * 100:.0f} % of the median worker: {shown}{more}")


def _worker_points(iN, fN):
    """Per-worker record of the multi-worker runs. Placement is deterministic, so worker i is on the same CPU in both
    kernels when pinned; the CPUs are kept for each kernel all the same."""
    return [{"x": i, "cpu": iN["cpus"][i], "node": iN["nodes"][i], "int_ops": iN["rates"][i], "int_ran_s": (iN.get("ran_s") or [None] * iN["workers"])[i],
             "fp_cpu": fN["cpus"][i], "fp_flops": fN["rates"][i]} for i in range(iN["workers"])]


def t_cpu_native(ctx):
    n, phys = ctx.cfg["max_threads"], ctx.host.get("physical_cores")
    res = {}
    for kernel in ("int", "fp"):
        ctx.status(f"cpubench {kernel}, 1 worker")
        one = _cpubench(ctx, kernel, 1)
        ctx.status(f"cpubench {kernel}, {n} workers")
        many = _cpubench(ctx, kernel, n)
        res[kernel] = (one, many)
    i1, iN = res["int"]
    f1, fN = res["fp"]
    _smt_note(ctx, iN, phys)
    _slow_workers_note(ctx, iN, "Integer")
    _slow_workers_note(ctx, fN, "FP64")
    return {"series": {"workers": {"x": "worker", "points": _worker_points(iN, fN)}},
            "metrics": [metric("int_single", "Integer ops/s (1 worker)", i1["total"], "ops/s"),
                        metric("int_multi", f"Integer ops/s ({n} workers, aggregate)", iN["total"], "ops/s"),
                        metric("fp_single", "FP64 multiply-add FLOP/s (1 worker)", f1["total"], "FLOP/s"),
                        metric("fp_multi", f"FP64 multiply-add FLOP/s ({n} workers, aggregate)", fN["total"], "FLOP/s"),
                        metric("int_speedup", f"Integer speed-up at {n} workers", iN["total"] / i1["total"], "×"),
                        metric("int_imbalance", "Integer worker imbalance (fastest ÷ slowest)", iN["imbalance"], "×", False)],
            "params": {"threads": n, "method": "xorshift64 integer loop; 8 dependent FP64 multiply-add chains",
                       "aggregation": "sum of per-worker rates", "cpus": iN["cpus"], "nodes": iN["nodes"],
                       "smt_shared_cores": iN["smt_shared_cores"], "nodes_used": iN["nodes_used"], **_placement_params(iN)}}


def t_cpu_native_scaling(ctx):
    phys = ctx.host.get("physical_cores")
    pts, base = [], None
    for t in thread_ladder(ctx.cfg["max_threads"], topology_marks(ctx.host)):
        ctx.status(f"cpubench int scaling, {t} workers")
        r = _cpubench(ctx, "int", t)
        base = base or r["total"]
        prev = pts[-1] if pts else None
        marginal = ((r["total"] - prev["ops"]) / (t - prev["x"]) / base * 100) if prev else 100.0
        pts.append({"x": t, "ops": r["total"], "speedup": r["total"] / base, "efficiency": r["total"] / base / t * 100,
                    "marginal_pct": marginal, "imbalance": r["imbalance"], "smt_shared_cores": r["smt_shared_cores"],
                    "nodes_used": r["nodes_used"], "cpus": r["cpus"], "rates": r["rates"]})
    _slow_workers_note(ctx, r, "Integer scaling, largest step")
    best = max(pts, key=lambda p: p["ops"])
    ms = [metric("peak_ops", "Peak integer ops/s", best["ops"], "ops/s"),
          metric("peak_threads", "Workers at peak", best["x"], "threads"),
          metric("speedup_max", "Speed-up at max workers", pts[-1]["speedup"], "×"),
          metric("scale_eff", "Scaling efficiency at max workers", pts[-1]["efficiency"], "%"),
          metric("marginal_last", "Marginal gain per added worker (last step)", pts[-1]["marginal_pct"], "%")]
    at_phys = next((p for p in pts if p["x"] == phys), None)
    if at_phys and pts[-1]["x"] > phys:
        # every core busy once vs. SMT siblings added: what the second hardware thread per core contributes
        ms.append(metric("smt_gain", f"Gain from SMT ({phys} → {pts[-1]['x']} workers)",
                         (pts[-1]["ops"] / at_phys["ops"] - 1) * 100, "%"))
    return {"metrics": ms, "series": {"scaling": {"x": "threads", "points": pts}},
            "params": {"ladder": [p["x"] for p in pts], "method": "xorshift64 integer loop",
                       "aggregation": "sum of per-worker rates", **_placement_params(r)}}


def parse_sysbench_cpu(out):
    return {"eps": _num(r"events per second:\s+([\d.]+)", out, "events/s"),
            "lat_avg_ms": _num(r"avg:\s+([\d.]+)", out, "avg latency"),
            "lat_p95_ms": _num(r"95th percentile:\s+([\d.]+)", out, "p95 latency")}


def parse_sysbench_mem(out):
    return {"mib_s": _num(r"\(([\d.]+) MiB/sec\)", out, "MiB/sec"),
            "ops_s": _num(r"Total operations:\s+\d+ \(\s*([\d.]+) per second\)", out, "ops/s")}


def parse_stress_ng(out, stressor):
    """Parse the `--metrics` table line for a stressor (bogo ops/s, real time)."""
    rx = (r"\]\s+" + re.escape(stressor) +
          r"\s+(\d+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)")
    m = re.search(rx, out)
    if not m:
        raise ToolError(f"could not parse stress-ng metrics for {stressor}")
    return {"bogo_ops": float(m.group(1)), "real_s": float(m.group(2)), "ops_s": float(m.group(5))}


def parse_openssl_speed(out):
    """Return {algorithm: MB/s (decimal)} from `openssl speed -evp` output."""
    res = {}
    for line in out.splitlines():
        m = re.match(r"^(\S+)\s+([\d.]+)k\s*$", line.strip())
        if m:
            res[m.group(1).lower()] = float(m.group(2)) * 1000 / 1e6
    if not res:
        raise ToolError("could not parse openssl speed output")
    return res


def parse_fio(out):
    """Return per-direction stats from fio --output-format=json."""
    start = out.find("{")
    if start < 0:
        raise ToolError("fio produced no JSON")
    try:
        data = json.loads(out[start:])
        job = data["jobs"][0]
    except (ValueError, KeyError, IndexError) as e:
        raise ToolError(f"fio JSON not understood: {e}")
    res = {}
    for d in ("read", "write"):
        sec = job.get(d, {})
        if not sec.get("io_bytes"):
            continue
        pct = sec.get("clat_ns", {}).get("percentile", {})
        res[d] = {
            "iops": float(sec["iops"]), "mib_s": sec["bw_bytes"] / 1048576.0,
            "lat_mean_us": sec.get("clat_ns", {}).get("mean", 0) / 1000.0,
            "p50_us": pct.get("50.000000", 0) / 1000.0, "p95_us": pct.get("95.000000", 0) / 1000.0,
            "p99_us": pct.get("99.000000", 0) / 1000.0, "p999_us": pct.get("99.900000", 0) / 1000.0,
        }
    if not res:
        raise ToolError("fio reported no I/O")
    return res


def parse_memlat(out):
    pts = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
    if not pts:
        raise ToolError("memlat produced no data")
    return pts


def parse_membw(out):
    """Kernel results keyed by name. A v2 helper also prints a {"meta": …} line, returned under "_meta". Throughput is
    decimal MB/s exactly as the helper computed it (bytes counted / best time / 1e6): nothing is summed or scaled here."""
    res = {}
    for line in out.splitlines():
        if line.startswith("{"):
            d = json.loads(line)
            if "meta" in d:
                res["_meta"] = d["meta"]
            elif "kernel" in d:
                res[d["kernel"]] = d
    if not {"copy", "scale", "add", "triad"} <= set(res):
        raise ToolError("membw produced incomplete results")
    return res


def analyse_latency(points, caches=None):
    """Infer cache-hierarchy plateaus from a pointer-chase sweep: consecutive working sets whose latency rises by
    more than 35% mark a boundary. Returns plateaus with their median latency, plus reported cache sizes for
    reference. Inference only: labelled as such wherever it is shown."""
    if len(points) < 3:
        return {"plateaus": [], "method": "insufficient points"}
    plateaus, cur = [], [points[0]]
    for prev, p in zip(points, points[1:]):
        if prev["ns"] > 0 and p["ns"] / prev["ns"] > 1.35:
            plateaus.append(cur)
            cur = [p]
        else:
            cur.append(p)
    plateaus.append(cur)
    out = []
    for seg in plateaus:
        ns = sorted(x["ns"] for x in seg)
        out.append({"from_kb": seg[0]["x"], "to_kb": seg[-1]["x"], "median_ns": ns[len(ns) // 2], "points": len(seg)})
    return {"plateaus": out, "reported_caches": caches or {},
            "method": "boundary where latency rises >35% between successive working-set sizes (inferred)"}


# ---------------------------------------------------------------- tool versions
def tool_versions(bin_dir=None):
    v = {}
    if os.name == "nt":
        comp = "MinGW-w64 gcc, win32"
        v["memlat"] = f"{NATIVE_VERSION} (pointer-chase, page-size controlled, repeated passes)"
        v["membw"] = f"{NATIVE_VERSION} (STREAM-style kernels, pinned spread placement, per-thread timing, start-to-end span)"
        v["native_build"] = comp
        v["cpubench"] = CPUBENCH_VERSION
        v["gpubench"] = GPUBENCH_VERSION
        for name in ("sysbench", "fio", "stress-ng", "openssl", "numactl"):
            v[name] = "unavailable"
        return v
    for name, argv in (("sysbench", ["sysbench", "--version"]), ("fio", ["fio", "--version"]),
                       ("stress-ng", ["stress-ng", "--version"]), ("openssl", ["openssl", "version"]),
                       ("numactl", ["numactl", "--show"])):
        try:
            r = subprocess.run(argv, capture_output=True, text=True, timeout=5,
                               env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"})
            first = (r.stdout or r.stderr).strip().split("\n")[0]
            v[name] = ("installed" if name == "numactl" and r.returncode == 0 else first) or "unavailable"
        except Exception:
            v[name] = "unavailable"
    v["memlat"] = f"{NATIVE_VERSION} (pointer-chase, page-size controlled, repeated passes)"
    v["cpubench"] = CPUBENCH_VERSION
    v["gpubench"] = GPUBENCH_VERSION
    placement = "scheduler-managed placement" if __import__("sys").platform == "darwin" else "pinned spread placement"
    v["membw"] = f"{NATIVE_VERSION} (STREAM-style kernels, {placement}, per-thread timing, start-to-end span)"
    if __import__("sys").platform == "darwin":
        v["macbench"] = "benchlab-native macOS 1 (fixed CPU, zlib, CommonCrypto and scratch storage kernels)"
        try:
            p = subprocess.run([tool_path("7zz", bin_dir), "i"], capture_output=True, text=True, timeout=5,
                               env={"PATH": "/opt/homebrew/bin:/usr/bin:/bin", "LC_ALL": "C"})
            v["7zz"] = (p.stdout or p.stderr).splitlines()[0] if p.returncode == 0 else "unavailable"
        except (OSError, subprocess.SubprocessError, Skipped, ToolError):
            v["7zz"] = "unavailable"
    return v


# ---------------------------------------------------------------- host facts used for sizing
def _mem_available_mb():
    if os.name == "nt":
        from . import winplat
        return (winplat.memory_status().get("available_kib") or 0) // 1024 or None
    if __import__("sys").platform == "darwin":
        try:
            from .darwin import memory_available_kib
            return int(memory_available_kib()) // 1024
        except (ImportError, AttributeError, TypeError, ValueError):
            return None
    try:
        for line in open("/proc/meminfo"):
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except OSError:
        pass
    return None


def _mem_budget_mb(ctx):
    """Largest memory a single benchmark process may allocate: the policy cap, further limited by currently available
    memory minus the policy's free-memory reserve. Re-read at each step so a busy host shrinks the budget."""
    cap = int(ctx.policy.get("max_mem_mb") or 1024)
    if ctx.host.get("platform") == "macos" and ctx.host.get("mem_available_kib") is None:
        return 0
    avail = int(ctx.host["mem_available_kib"]) // 1024 if ctx.host.get("platform") == "macos" else _mem_available_mb()
    reserve = int(ctx.policy.get("min_free_mem_mb") or 1024)
    if avail is not None:
        cap = min(cap, avail - reserve)
    return cap


# ---------------------------------------------------------------- CPU
def _sb_cpu(ctx, threads, prefix=None):
    d = ctx.cfg["duration"]
    out, _ = ctx.exec(["sysbench", "cpu", f"--threads={threads}", f"--time={d}", "--cpu-max-prime=20000", "run"], d + 30,
                      prefix=prefix)
    return parse_sysbench_cpu(out)


def t_cpu_int_single(ctx):
    ctx.status("sysbench cpu, 1 thread")
    r = _sb_cpu(ctx, 1)
    return {"metrics": [metric("eps", "Events/s (1 thread)", r["eps"], "events/s"),
                        metric("lat_avg", "Mean event latency", r["lat_avg_ms"], "ms", False),
                        metric("lat_p95", "p95 event latency", r["lat_p95_ms"], "ms", False)],
            "params": {"threads": 1, "cpu_max_prime": 20000}}


def t_cpu_int_multi(ctx):
    n = ctx.cfg["max_threads"]
    ctx.status(f"sysbench cpu, {n} threads")
    r = _sb_cpu(ctx, n)
    return {"metrics": [metric("eps", f"Events/s ({n} threads)", r["eps"], "events/s"),
                        metric("lat_avg", "Mean event latency", r["lat_avg_ms"], "ms", False)],
            "params": {"threads": n, "cpu_max_prime": 20000}}


def t_cpu_scaling(ctx):
    pts, base = [], None
    for t in thread_ladder(ctx.cfg["max_threads"], topology_marks(ctx.host)):
        ctx.status(f"sysbench cpu scaling, {t} threads")
        r = _sb_cpu(ctx, t)
        base = base or r["eps"]
        prev = pts[-1] if pts else None
        marginal = ((r["eps"] - prev["eps"]) / (t - prev["x"]) / base * 100) if prev else 100.0
        pts.append({"x": t, "eps": r["eps"], "speedup": r["eps"] / base, "efficiency": r["eps"] / base / t * 100,
                    "marginal_pct": marginal})
    best = max(pts, key=lambda p: p["eps"])
    return {"metrics": [metric("peak_eps", "Peak events/s", best["eps"], "events/s"),
                        metric("peak_threads", "Threads at peak", best["x"], "threads"),
                        metric("speedup_max", "Speed-up at max threads", pts[-1]["speedup"], "×"),
                        metric("scale_eff", "Scaling efficiency at max threads", pts[-1]["efficiency"], "%"),
                        metric("marginal_last", "Marginal gain per added thread (last step)", pts[-1]["marginal_pct"], "%")],
            "series": {"scaling": {"x": "threads", "points": pts}},
            "params": {"ladder": [p["x"] for p in pts], "cpu_max_prime": 20000}}


def _stress(ctx, stressor, method_args, workers):
    d = ctx.cfg["duration"]
    out, _ = ctx.exec(["stress-ng", f"--{stressor}", str(workers), *method_args, "--timeout", f"{d}s", "--metrics"],
                      d + 30, merge_stderr=True)
    return parse_stress_ng(out, stressor)


def t_cpu_float(ctx):
    n = ctx.cfg["max_threads"]
    ctx.status("stress-ng matrixprod, 1 worker")
    a = _stress(ctx, "cpu", ["--cpu-method", "matrixprod"], 1)
    ctx.status(f"stress-ng matrixprod, {n} workers")
    b = _stress(ctx, "cpu", ["--cpu-method", "matrixprod"], n)
    return {"metrics": [metric("single_ops", "Matrix-product bogo-ops/s (1 worker)", a["ops_s"], "bogo-ops/s"),
                        metric("multi_ops", f"Matrix-product bogo-ops/s ({n} workers)", b["ops_s"], "bogo-ops/s")],
            "params": {"method": "matrixprod", "threads": n}}


def t_cpu_compress(ctx):
    n = ctx.cfg["max_threads"]
    ctx.status("stress-ng zlib, 1 worker")
    a = _stress(ctx, "zlib", [], 1)
    ctx.status(f"stress-ng zlib, {n} workers")
    b = _stress(ctx, "zlib", [], n)
    return {"metrics": [metric("single_ops", "zlib deflate/inflate bogo-ops/s (1 worker)", a["ops_s"], "bogo-ops/s"),
                        metric("multi_ops", f"zlib deflate/inflate bogo-ops/s ({n} workers)", b["ops_s"], "bogo-ops/s")],
            "params": {"threads": n}}


def t_cpu_crypto(ctx):
    d, n = ctx.cfg["duration"], ctx.cfg["max_threads"]
    algos = ["aes-256-gcm", "sha256", "chacha20-poly1305"]
    evp = {"aes-256-gcm": "aes-256-gcm", "sha256": "sha256", "chacha20-poly1305": "ChaCha20-Poly1305"}
    metrics = []
    for mode, extra in (("1 thread", []), (f"{n} threads", ["-multi", str(n)])):
        for a in algos:  # `-evp` accepts exactly one algorithm per invocation
            ctx.status(f"openssl speed {a}, {mode}")
            out, _ = ctx.exec(["openssl", "speed", "-seconds", str(d), "-bytes", "8192", "-evp", evp[a], *extra], d + 30)
            res = parse_openssl_speed(out)
            if a in res:
                metrics.append(metric(f"{a}_{'1' if not extra else 'n'}", f"{a} 8 KiB blocks ({mode})", res[a], "MB/s"))
    if not metrics:
        raise ToolError("openssl produced no results")
    return {"metrics": metrics, "params": {"threads": n, "block_bytes": 8192}}


def _numa_nodes(ctx):
    return ctx.host.get("numa") or []


def t_cpu_per_node(ctx):
    nodes = _numa_nodes(ctx)
    if len(nodes) < 2:
        raise Skipped("only one NUMA node is visible on this system; per-node testing needs two or more")
    pts, ms = [], []
    for nd in nodes:
        t = max(1, min(len(nd["cpus"]), ctx.cfg["max_threads"]))
        ctx.status(f"sysbench cpu on NUMA node {nd['id']} ({t} threads)")
        r = _sb_cpu(ctx, t, prefix=["numactl", f"--cpunodebind={nd['id']}", f"--membind={nd['id']}"])
        pts.append({"x": nd["id"], "eps": r["eps"], "threads": t})
        ms.append(metric(f"node{nd['id']}_eps", f"Events/s on node {nd['id']} ({t} threads)", r["eps"], "events/s"))
    lo, hi = min(p["eps"] for p in pts), max(p["eps"] for p in pts)
    ms.append(metric("node_spread", "Spread between fastest and slowest node", (hi - lo) / hi * 100 if hi else 0, "%", False))
    return {"metrics": ms, "series": {"nodes": {"x": "node", "points": pts}},
            "params": {"nodes": [n["id"] for n in nodes], "threads_cap": ctx.cfg["max_threads"]}}


# ---------------------------------------------------------------- memory
def _sb_mem(ctx, threads, oper, mode, block):
    d = ctx.cfg["duration"]
    out, _ = ctx.exec(["sysbench", "memory", f"--threads={threads}", f"--time={d}", f"--memory-block-size={block}",
                       "--memory-total-size=1024G", f"--memory-oper={oper}", f"--memory-access-mode={mode}", "run"], d + 30)
    return parse_sysbench_mem(out)


SYSBENCH_MEM_NOTE = ("sysbench memory repeatedly walks one per-thread buffer of the block size; with 1 MiB blocks the "
                     "buffer stays cache-resident, so this is cache/memory-subsystem throughput, not sustained DRAM "
                     "bandwidth. Use mem.stream for DRAM bandwidth.")


def t_mem_seq(ctx):
    n, ms = ctx.cfg["max_threads"], []
    for oper in ("read", "write"):
        for t in sorted({1, n}):
            ctx.status(f"sysbench memory seq {oper}, {t} threads")
            ms.append(metric(f"{oper}_{t}", f"sysbench sequential {oper}, {t} thread{'s' if t > 1 else ''} (1 MiB block, cache-resident)",
                             _sb_mem(ctx, t, oper, "seq", "1M")["mib_s"], "MiB/s"))
    ctx.note(SYSBENCH_MEM_NOTE)
    return {"metrics": ms, "params": {"threads": n, "block": "1M", "buffer_per_thread_bytes": 1048576}}


def t_mem_rand(ctx):
    n, ms = ctx.cfg["max_threads"], []
    for oper in ("read", "write"):
        for t in sorted({1, n}):
            ctx.status(f"sysbench memory random {oper}, {t} threads")
            r = _sb_mem(ctx, t, oper, "rnd", "4K")
            ms.append(metric(f"{oper}_{t}", f"sysbench random {oper}, {t} thread{'s' if t > 1 else ''} (4 KiB block, cache-resident)",
                             r["mib_s"], "MiB/s"))
    ctx.note(SYSBENCH_MEM_NOTE)
    return {"metrics": ms, "params": {"threads": n, "block": "4K", "buffer_per_thread_bytes": 4096}}


def t_mem_scaling(ctx):
    pts, base = [], None
    for t in thread_ladder(ctx.cfg["max_threads"], topology_marks(ctx.host)):
        ctx.status(f"sysbench memory scaling, {t} threads")
        r = _sb_mem(ctx, t, "read", "seq", "1M")
        base = base or r["mib_s"]
        pts.append({"x": t, "mib_s": r["mib_s"], "speedup": r["mib_s"] / base})
    best = max(pts, key=lambda p: p["mib_s"])
    ctx.note(SYSBENCH_MEM_NOTE)
    return {"metrics": [metric("peak_bw", "Peak sysbench sequential read (cache-resident)", best["mib_s"], "MiB/s"),
                        metric("peak_threads", "Threads at peak", best["x"], "threads")],
            "series": {"scaling": {"x": "threads", "points": pts}},
            "params": {"ladder": [p["x"] for p in pts], "block": "1M"}}


# ---------------------------------------------------------------- memory methodology v2
# Sizing rule. STREAM requires each array to be at least 4x the cache that could hold it. Methodology 1 used the
# guest-reported last-level cache, which is wrong in exactly the cases that matter: WSL2 and most hypervisors expose one
# L3 instance (e.g. 16 MiB on an EPYC 7F52 whose sixteen CCXs carry 256 MB), and it ignored non-inclusive L2. Because
# membw's threads each re-touch only their own slice, any slice that fits in the cache its core can reach is served
# from that cache on every repetition (run #26: 16 threads x 12 MiB slices in sixteen private 16 MiB L3s = 281 GB/s).
STREAM_FLOOR_MIB = 256        # minimum per-array size whatever the cache report says (768 MiB working set)
SCALING_JUMP = 1.5            # a ladder point this much above every earlier point, then falling back, is anomalous


def _vendor(host):
    m = (host.get("cpu_model") or host.get("cpu") or "").lower()
    return "amd" if ("amd" in m or "epyc" in m or "ryzen" in m) else "intel" if ("intel" in m or "xeon" in m) else "other"


def cache_bound(host):
    """Upper bound, in bytes, on the cache a streaming working set could stay resident in.

    host: agent host facts (or a run snapshot summary with ``caches``/``llc_bytes_total``). Returns
    ``(bytes, basis, notes)``. On bare metal the sysfs topology is trusted: sum of L2 + L3 (+ L4) over distinct instances.
    Inside a VM, WSL2 or anything that is not bare metal the reported topology is not trusted and a worst case is used:
    AMD parts may have one L3 instance per core (EPYC 7F52/7F72 do), so per-instance L3 x cores; Intel parts share one
    LLC per socket, but a guest's vCPUs may span sockets, so 2 x reported. Over-estimating only makes the arrays larger.
    """
    caches = host.get("caches") or {}
    detail = host.get("cache_detail") or {}
    l2 = int(caches.get("L2") or 0)
    l3 = int(caches.get("L3") or 0)
    l4 = int(caches.get("L4") or 0)
    if not (l2 or l3 or l4):
        l3 = int(host.get("llc_bytes_total") or 0)
    reported = l2 + l3 + l4
    virt = host.get("virt")
    trusted = virt in (None, "", "bare metal", "root partition")   # root partition: Windows on Hyper-V sees physical topology
    notes = []
    if host.get("platform") == "macos":
        # Apple does not expose a complete cache topology on every supported release. Use a conservative bound
        # covering the largest supported Apple Silicon system cache; if facts provide more, retain the larger value.
        guard = 64 * 1048576
        return max(reported, guard), "max(reported cache total, conservative macOS system-cache guard of 64 MiB)", [
            "reported macOS cache sizes are not assumed exhaustive for STREAM sizing; a conservative 64 MiB guard is applied"]
    if not reported:
        return 0, "unknown", ["cache sizes are not visible; the fixed minimum array size is used"]
    if trusted:
        return reported, "reported (bare-metal topology: L2 + L3 over distinct instances)", notes
    inst = (detail.get("L3") or {}).get("instances") or 1
    l3_inst = (detail.get("L3") or {}).get("size_bytes") or (l3 // max(1, inst))
    cores = int(host.get("physical_cores") or 0) or max(1, int(host.get("logical_cpus") or host.get("threads") or 1) // 2)
    if _vendor(host) == "intel":
        bound, basis = 2 * reported, "worst case for a virtualised Intel topology: 2 x reported L2 + L3"
    else:
        bound = max(reported, l3_inst * cores + l2 + l4)
        basis = f"worst case for a virtualised topology: L3 per instance x {cores} cores (one L3 per core) + L2"
    notes.append(f"cache topology reported inside {virt} is not trusted for sizing; {basis} = {bound / 1048576:.0f} MiB")
    return bound, basis, notes


def stream_size(ctx):
    """Choose the per-array size (MiB) for membw: each array at least 4 x cache_bound and at least STREAM_FLOOR_MIB,
    or the operator's explicit stream_mb (total). Returns (array_mib, sizing) where sizing records the bound, its basis,
    the ratio achieved and whether the working set qualifies as DRAM-dominated. Refuses (Skipped) if the memory budget
    cannot hold a meaningful working set. Notes are added to the context."""
    bound, basis, notes = cache_bound(ctx.host)
    rule_mib = math.ceil(4 * bound / 1048576) if bound else 0
    budget = _mem_budget_mb(ctx)
    req_total = ctx.cfg.get("stream_mb") or 0
    if req_total:
        array = req_total // 3
    else:
        array = int(math.ceil(max(rule_mib, STREAM_FLOOR_MIB) / 16.0) * 16)
    if 3 * array > budget:
        array = budget // 3
        notes.append(f"working set limited by the host memory budget ({budget} MiB after the free-memory reserve)")
    if array < 32:
        raise Skipped(f"memory budget ({budget} MiB) is too small for a sustained-bandwidth working set")
    qualified = array >= rule_mib and (bool(bound) or ctx.host.get("platform") == "macos")
    if bound and not qualified:
        notes.append(f"each array is {array} MiB, below 4x the cache bound ({rule_mib} MiB): results are cache-assisted "
                     "and are not a sustained DRAM bandwidth measurement")
    for x in notes:
        ctx.note(x)
    return int(array), {"cache_bound_bytes": bound, "cache_bound_basis": basis, "rule_array_mib": rule_mib,
                        "array_to_cache_ratio": round(array * 1048576 / bound, 2) if bound else None,
                        "dram_qualified": qualified}


def _membw(ctx, array, threads, reps, prefix=None, pin=1):
    if ctx.host.get("platform") == "macos":
        pin = 0
    out, _ = ctx.exec(["membw", str(array), str(threads), str(reps), str(pin)], 120 + reps * array * 0.06, prefix=prefix)
    return parse_membw(out)


def _reps(ctx, lo=5, hi=40):
    return max(lo, min(hi, int(ctx.cfg["duration"] * 3)))


def _median(xs):
    s = sorted(xs)
    n = len(s)
    return s[n // 2] if n % 2 else 0.5 * (s[n // 2 - 1] + s[n // 2])


def _spread(xs):
    """min, max and coefficient of variation (%) of independent trials; cv None for fewer than three."""
    if len(xs) < 3:
        return min(xs), max(xs), None
    m = sum(xs) / len(xs)
    sd = math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))
    return min(xs), max(xs), (sd / m * 100 if m else None)


def _trials(ctx, array, threads, reps, prefix=None):
    """Run membw `repeats` times as independent processes (fresh allocation and placement each time)."""
    return [_membw(ctx, array, threads, reps, prefix=prefix) for _ in range(int(ctx.cfg.get("repeats") or 1))]


def _kernel_summary(trials, k):
    best = [t[k]["mb_s"] for t in trials]
    med = [t[k].get("mb_s_median", t[k]["mb_s"]) for t in trials]
    lo, hi, cv = _spread(best)
    return {"best": _median(best), "median_rep": _median(med), "min": lo, "max": hi, "cv_pct": cv,
            "rep_cv": _median([t[k].get("cv", 0) for t in trials]), "imbalance": _median([t[k].get("imbalance", 1) for t in trials])}


def scaling_anomalies(points, key="triad_mbs"):
    """Ladder points that jump far above every earlier point and are not sustained at higher thread counts. Sustained
    DRAM bandwidth rises and then plateaus; a spike that collapses again means that point's per-thread slices fitted
    in private caches (or the timer was disturbed), so it is not a bandwidth measurement."""
    out = []
    for i, p in enumerate(points):
        prev = [q[key] for q in points[:i] if q.get(key)]
        later = [q[key] for q in points[i + 1:] if q.get(key)]
        if prev and later and p[key] > SCALING_JUMP * max(prev) and max(later) < p[key] / SCALING_JUMP:
            out.append({"threads": p["x"], "value": p[key], "previous_max": max(prev), "later_max": max(later)})
    return out


def t_mem_stream(ctx):
    n = ctx.cfg["max_threads"]
    array, sizing = stream_size(ctx)
    reps = _reps(ctx)
    ctx.status(f"membw STREAM-style kernels, {n} threads, 3 x {array} MiB, {ctx.cfg.get('repeats') or 1} trial(s)")
    trials = _trials(ctx, array, n, reps)
    ks = [k for k in ("copy", "scale", "add", "triad", "read", "write") if all(k in t for t in trials)]
    summ = {k: _kernel_summary(trials, k) for k in ks}
    ms = [metric(f"{k}_mbs", f"{k.capitalize()} bandwidth ({n} threads)", summ[k]["best"], "MB/s") for k in ks]
    tri = summ["triad"]
    if len(trials) > 1:
        ms += [metric("triad_min_mbs", f"Triad, lowest of {len(trials)} trials", tri["min"], "MB/s"),
               metric("triad_max_mbs", f"Triad, highest of {len(trials)} trials", tri["max"], "MB/s")]
        if tri["cv_pct"] is not None:
            ms.append(metric("triad_trial_cv", "Triad trial-to-trial variation (CV)", tri["cv_pct"], "%", False))
    ms.append(metric("triad_imbalance", "Triad thread imbalance (slowest / fastest thread)", tri["imbalance"], "ratio", False))
    ms.append(metric("working_set_mib", "Working set (3 arrays)", 3 * array, "MiB"))
    if tri["imbalance"] > 1.5:
        ctx.note(f"triad threads finished up to {tri['imbalance']:.1f}x apart: some threads were descheduled or served "
                 "from a different cache level; the wall time is set by stragglers")
    meta = trials[0].get("_meta") or {}
    return {"metrics": ms,
            "series": {"trials": [{k: {f: t[k].get(f) for f in ("mb_s", "mb_s_median", "cv", "imbalance")} for k in ks}
                                  for t in trials], "summary": summ},
            "params": {"threads": n, "array_mib": array, "working_set_mib": 3 * array, "reps": reps,
                       "repeats": len(trials), "pinned": meta.get("pinned"),
                       "cpus": None if ctx.host.get("platform") == "macos" else meta.get("cpus"),
                       "placement": "scheduler-managed" if ctx.host.get("platform") == "macos" else "pinned",
                       "timing": meta.get("timing") or "thread-0 clock after barrier (native 2.0)",
                       "triad_start_skew_ms": round(_median([(t.get("_meta") or {}).get("triad_start_skew_s") or 0 for t in trials]) * 1000, 3)
                       if meta.get("timing") else None,
                       "llc_bytes_total": ctx.host.get("llc_bytes_total"), **sizing, "best_of": reps - 1,
                       "headline": "median over trials of each trial's best repetition (STREAM convention per trial)",
                       "byte_counting": "STREAM convention (write-allocate traffic not counted)", "methodology": METHODOLOGY}}


def t_mem_stream_scaling(ctx):
    array, sizing = stream_size(ctx)
    pts, base = [], None
    reps = max(4, _reps(ctx) // 2)
    for t in thread_ladder(ctx.cfg["max_threads"], topology_marks(ctx.host)):
        ctx.status(f"membw triad scaling, {t} threads")
        trials = _trials(ctx, array, t, reps)
        tri, cp = _kernel_summary(trials, "triad"), _kernel_summary(trials, "copy")
        rd = _kernel_summary(trials, "read") if all("read" in x for x in trials) else {}
        base = base or tri["best"]
        pts.append({"x": t, "triad_mbs": tri["best"], "triad_min": tri["min"], "triad_max": tri["max"],
                    "triad_median_rep": tri["median_rep"], "imbalance": tri["imbalance"], "copy_mbs": cp["best"],
                    "read_mbs": rd.get("best"), "speedup": tri["best"] / base})
    anomalies = scaling_anomalies(pts)
    clean = [p for p in pts if p["x"] not in {a["threads"] for a in anomalies}]
    best = max(clean or pts, key=lambda p: p["triad_mbs"])
    sat = next((p["x"] for p in clean if p["triad_mbs"] >= 0.9 * best["triad_mbs"]), best["x"])
    for a in anomalies:
        ctx.note(f"triad at {a['threads']} threads ({a['value']:.0f} MB/s) jumps above every lower thread count "
                 f"({a['previous_max']:.0f}) and is not sustained at higher counts ({a['later_max']:.0f}): excluded from "
                 "the peak as a cache-resident or disturbed measurement")
    last_meta = trials[0].get("_meta") or {}
    return {"metrics": [metric("peak_triad", "Peak triad bandwidth", best["triad_mbs"], "MB/s"),
                        metric("peak_threads", "Threads at peak", best["x"], "threads"),
                        metric("sat_threads", "Threads reaching 90% of peak", sat, "threads", False),
                        metric("single_triad", "Single-thread triad bandwidth", pts[0]["triad_mbs"], "MB/s")],
            "series": {"scaling": {"x": "threads", "points": pts, "anomalies": anomalies}},
            "params": {"ladder": [p["x"] for p in pts], "array_mib": array, "working_set_mib": 3 * array, "reps": reps,
                       "repeats": int(ctx.cfg.get("repeats") or 1), **sizing, "methodology": METHODOLOGY,
                       "pinned": last_meta.get("pinned"),
                       "placement": "scheduler-managed" if ctx.host.get("platform") == "macos" else "pinned",
                       "peak_rule": "highest ladder point by median-of-trials best, excluding anomalous spikes"}}


def t_mem_numa(ctx):
    if ctx.host.get("platform") == "macos":
        raise Skipped("NUMA placement is not exposed by macOS")
    nodes = _numa_nodes(ctx)
    if len(nodes) < 2:
        raise Skipped("only one NUMA node is visible on this system; local-versus-remote needs two or more")
    array, sizing = stream_size(ctx)
    a, b = nodes[0]["id"], nodes[1]["id"]
    t = max(1, min(len(nodes[0]["cpus"]), ctx.cfg["max_threads"]))
    reps = max(4, _reps(ctx) // 2)
    ctx.status(f"membw triad, CPUs on node {a}, memory on node {a}")
    local = _kernel_summary(_trials(ctx, array, t, reps, prefix=["numactl", f"--cpunodebind={a}", f"--membind={a}"]), "triad")
    ctx.status(f"membw triad, CPUs on node {a}, memory on node {b}")
    remote = _kernel_summary(_trials(ctx, array, t, reps, prefix=["numactl", f"--cpunodebind={a}", f"--membind={b}"]), "triad")
    size_kb = min(ctx.cfg["mem_mb"], 1024) * 1024
    ctx.status("memlat pointer chase, local vs remote")
    lo, _ = ctx.exec(["memlat", "--passes=3", "--pin", "0.6", str(size_kb)], 60, prefix=["numactl", f"--cpunodebind={a}", f"--membind={a}"])
    ro, _ = ctx.exec(["memlat", "--passes=3", "--pin", "0.6", str(size_kb)], 60, prefix=["numactl", f"--cpunodebind={a}", f"--membind={b}"])
    lns, rns = parse_memlat(lo)[0]["ns"], parse_memlat(ro)[0]["ns"]
    lt, rt = local["best"], remote["best"]
    return {"metrics": [metric("local_triad", f"Triad, node {a} CPUs + node {a} memory", lt, "MB/s"),
                        metric("remote_triad", f"Triad, node {a} CPUs + node {b} memory", rt, "MB/s"),
                        metric("remote_bw_ratio", "Remote / local bandwidth", rt / lt * 100 if lt else 0, "%"),
                        metric("local_ns", f"Latency, local ({size_kb // 1024} MiB set)", lns, "ns", False),
                        metric("remote_ns", f"Latency, remote ({size_kb // 1024} MiB set)", rns, "ns", False)],
            "params": {"cpu_node": a, "mem_nodes": [a, b], "threads": t, "array_mib": array, "latency_set_kib": size_kb,
                       "repeats": int(ctx.cfg.get("repeats") or 1), **sizing, "methodology": METHODOLOGY}}


LAT_SIZES_KIB = (16, 32, 64, 128, 256, 512, 1024, 2048, 4096, 8192, 16384, 32768, 65536, 131072, 262144, 524288,
                 1048576, 2097152, 4194304)


def t_mem_latency(ctx):
    sizes = [s for s in LAT_SIZES_KIB if s <= ctx.cfg["mem_mb"] * 1024]
    budget_kb = max(16, _mem_budget_mb(ctx)) * 1024
    sizes = [s for s in sizes if s * 1.1 <= budget_kb] or [16]   # 1.1: the permutation array adds 1/16 of the set
    per = max(0.15, min(1.0, ctx.cfg["duration"] / 10))
    passes = 3
    darwin = ctx.host.get("platform") == "macos"
    page_mode = "system" if darwin else "4k"
    pin_args = [] if darwin else ["--pin"]
    ctx.status(f"memlat pointer chase over {len(sizes)} working-set sizes, actual {page_mode} pages, {passes} passes each")
    out, _ = ctx.exec(["memlat", f"--passes={passes}", *pin_args, f"--pages={page_mode}", f"{per:.2f}", *map(str, sizes)],
                      per * len(sizes) + 60)
    raw = parse_memlat(out)
    pts = [{"x": p["size_kb"], "ns": p["ns"], "ns_min": p.get("ns_min"), "ns_max": p.get("ns_max")} for p in raw]
    windows = os.name == "nt"
    if darwin:
        h = raw[-1]
    else:
        ctx.status("memlat largest set with transparent huge pages requested (separates page-walk cost from DRAM latency)")
        try:
            hout, _ = ctx.exec(["memlat", f"--passes={passes}", "--pin", "--pages=thp", f"{max(per, 0.5):.2f}", str(sizes[-1])], 90)
            h = parse_memlat(hout)[0]
        except ToolError as e:
            if "large pages unavailable" not in str(e) and "large-page allocation failed" not in str(e):
                raise
            h = {"size_kb": sizes[-1], "ns": None, "thp_pct": 0.0}
            ctx.note("large pages are not available to the agent (Windows: SeLockMemoryPrivilege not granted to the service "
                     "account, or no contiguous memory); the huge-page latency figure was not measured")
    bound, basis, _ = cache_bound(ctx.host)
    if windows:
        thp_policy = "n/a (Windows: large pages only on explicit request with SeLockMemoryPrivilege)"
    else:
        try:
            thp_policy = open("/sys/kernel/mm/transparent_hugepage/enabled").read().strip()
        except OSError:
            thp_policy = "unavailable"
    last = pts[-1]
    ms = [metric("l1_ns", "Latency, smallest set (L1-resident)", pts[0]["ns"], "ns", False),
          metric("mem_ns", f"Latency, {last['x'] // 1024} MiB set (largest, {page_mode} pages)", last["ns"], "ns", False)]
    if not darwin and h.get("ns") is not None:
        ms.append(metric("mem_ns_thp", f"Latency, {last['x'] // 1024} MiB set, huge pages requested", h["ns"], "ns", False))
    if last.get("ns_min") and last.get("ns_max"):
        ms.append(metric("mem_ns_spread", "Largest-set pass spread ((max - min) / median)",
                         (last["ns_max"] - last["ns_min"]) / last["ns"] * 100, "%", False))
    if bound and last["x"] * 1024 < 4 * bound:
        ctx.note(f"largest working set ({last['x'] // 1024} MiB) is under 4x the cache bound ({4 * bound // 1048576} MiB); "
                 "the final point may still be partly cache-resident")
    if not darwin and h.get("ns") is not None and (h.get("thp_pct") or 0) < 50:
        ctx.note(f"huge pages covered only {h.get('thp_pct', -1):.0f}% of the huge-page pass (THP disabled or fragmented); "
                 "mem_ns_thp still includes most TLB-miss cost")
    series = {"latency": {"x": "working set KiB", "points": pts,
                          "analysis": analyse_latency(pts, ctx.host.get("caches"))}}
    if not darwin and h.get("ns") is not None:
        series["thp"] = {"size_kb": h["size_kb"], "ns": h["ns"], "ns_min": h.get("ns_min"), "ns_max": h.get("ns_max"),
                         "thp_pct": h.get("thp_pct")}
    pages = ("4k (VirtualAlloc, no large pages)" if windows else "4k (MADV_NOHUGEPAGE)") if not darwin else f"{page_mode} (actual OS page size)"
    params = {"sizes_kib": sizes, "seconds_per_size": per, "passes": passes, "pages": pages, "platform": PLATFORM,
              "page_bytes": raw[-1].get("page_bytes", ctx.host.get("page_bytes")),
              "pinned": not darwin, "placement": "scheduler-managed" if darwin else "pinned",
              "stride": "random cache-line permutation", "cache_bound_bytes": bound,
              "cache_bound_basis": basis, "methodology": METHODOLOGY}
    if not darwin:
        params.update({"thp_pct_largest": h.get("thp_pct"), "thp_pct_4k_pass": raw[-1].get("thp_pct"), "thp_policy": thp_policy})
    return {"metrics": ms, "series": series, "params": params}


# ---- storage -------------------------------------------------------------------------------
BAD_FS = {"nfs", "nfs4", "cifs", "smb3", "smbfs", "fuse", "fuseblk", "tmpfs", "ramfs", "overlay", "autofs", "proc", "sysfs", "devtmpfs"}


def storage_guard(ctx, path, size_mb):
    """Refuse anything but a fresh, disposable file on a local disk inside the job's scratch directory."""
    p = os.path.realpath(path)
    root = os.path.realpath(ctx.scratch_root)
    if not p.startswith(root + os.sep):
        raise ToolError("storage test path escapes the scratch directory")
    if os.path.lexists(p):
        raise ToolError("refusing to overwrite an existing file")
    cap = int(ctx.policy.get("max_storage_mb") or LIMITS["storage_mb"][1])
    if size_mb > cap:
        raise ToolError(f"storage test file {size_mb} MB exceeds this host's policy limit of {cap} MB")
    d = os.path.dirname(p)
    if __import__("sys").platform == "darwin":
        fs = subprocess.run(["stat", "-f", "%T", d], capture_output=True, text=True,
                            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"}).stdout.strip()
    else:
        fs = subprocess.run(["stat", "-f", "-c", "%T", d], capture_output=True, text=True,
                            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"}).stdout.strip()
    if fs in BAD_FS:
        raise ToolError(f"refusing to benchmark filesystem type {fs!r} (not a local disk)")
    free = shutil.disk_usage(d).free
    need = size_mb * 2 * 1048576 + ctx.min_free_gb * 1073741824
    if free < need:
        raise ToolError(f"insufficient free space: {free / 1e9:.1f} GB free, need {need / 1e9:.1f} GB")
    return fs


def _bs(kib):
    """fio block-size spelling; 1024 → "1M" and 4 → "4k", exactly as recorded before storage parameters existed."""
    return f"{kib // 1024}M" if kib % 1024 == 0 else f"{kib}k"


def _bs_label(kib):
    return f"{kib // 1024} MiB" if kib % 1024 == 0 else f"{kib} KiB"


def sto_params(cfg):
    """Effective storage parameters for a config (test defaults where a key is 0 or absent)."""
    return {"seq_bs_kib": cfg.get("sto_seq_bs_kib") or 1024, "rand_bs_kib": cfg.get("sto_rand_bs_kib") or 4,
            "seq_qd": cfg.get("sto_qd") or 16, "rand_qd": cfg.get("sto_qd") or 32, "jobs": cfg.get("sto_jobs") or 1}


def _fio(ctx, name, rw, bs, iodepth, extra=(), jobs=1):
    d, size = ctx.cfg["duration"], ctx.cfg["storage_mb"]
    ctx.workdir.mkdir(parents=True, exist_ok=True)
    target = ctx.workdir / f"fio-{name}.dat"
    fs = storage_guard(ctx, target, size)
    ctx.status(f"fio {name}")
    try:
        out, _ = ctx.exec(["fio", f"--name={name}", f"--filename={target}", f"--size={size}M", f"--rw={rw}", f"--bs={bs}",
                           f"--iodepth={iodepth}", "--ioengine=libaio", "--direct=1", f"--numjobs={jobs}", f"--runtime={d}",
                           "--time_based", "--randrepeat=0", "--group_reporting", "--output-format=json", *extra],
                          d + size / 20 + 60)
    finally:
        try:
            os.unlink(target)
        except FileNotFoundError:
            pass
    ctx.fio_jobs = getattr(ctx, "fio_jobs", []) + [{"name": name, "rw": rw, "bs": bs, "iodepth": iodepth, "direct": 1,
                                                    "ioengine": "libaio", "size_mb": size, "numjobs": jobs,
                                                    "extra": list(extra)}]
    ctx.fio_fs = fs
    return parse_fio(out)


def _sto_params(ctx):
    return {"filesystem": getattr(ctx, "fio_fs", None), "scratch": ctx.cfg.get("scratch", "default"),
            "scratch_path": str(ctx.scratch_root), "file_mb": ctx.cfg["storage_mb"], "direct_io": True,
            "jobs": getattr(ctx, "fio_jobs", [])}


def _jl(n):
    return f", {n} jobs" if n > 1 else ""


def t_sto_seq(ctx):
    p = sto_params(ctx.cfg)
    bs, qd, j = p["seq_bs_kib"], p["seq_qd"], p["jobs"]
    r = _fio(ctx, "seqread", "read", _bs(bs), qd, jobs=j)["read"]
    w = _fio(ctx, "seqwrite", "write", _bs(bs), qd, jobs=j)["write"]
    tag = f"{_bs_label(bs)}, QD{qd}{_jl(j)}"
    return {"metrics": [metric("read_mib", f"Sequential read ({tag})", r["mib_s"], "MiB/s"),
                        metric("write_mib", f"Sequential write ({tag})", w["mib_s"], "MiB/s"),
                        metric("read_p99", "Read p99 latency", r["p99_us"], "µs", False),
                        metric("write_p99", "Write p99 latency", w["p99_us"], "µs", False)], "params": _sto_params(ctx)}


def t_sto_rand(ctx):
    p = sto_params(ctx.cfg)
    bs, qd, j = p["rand_bs_kib"], p["rand_qd"], p["jobs"]
    k = f"{bs}K" if bs < 1024 else f"{bs // 1024}M"
    r = _fio(ctx, "randread", "randread", _bs(bs), qd, jobs=j)["read"]
    w = _fio(ctx, "randwrite", "randwrite", _bs(bs), qd, jobs=j)["write"]
    return {"metrics": [metric("read_iops", f"Random {k} read (QD{qd}{_jl(j)})", r["iops"], "IOPS"),
                        metric("write_iops", f"Random {k} write (QD{qd}{_jl(j)})", w["iops"], "IOPS"),
                        metric("read_mib", "Random read throughput", r["mib_s"], "MiB/s"),
                        metric("write_mib", "Random write throughput", w["mib_s"], "MiB/s"),
                        metric("read_p99", "Random read p99 latency", r["p99_us"], "µs", False),
                        metric("write_p99", "Random write p99 latency", w["p99_us"], "µs", False)], "params": _sto_params(ctx)}


def t_sto_mixed(ctx):
    p = sto_params(ctx.cfg)
    res = _fio(ctx, "mixed", "randrw", _bs(p["rand_bs_kib"]), p["rand_qd"], ["--rwmixread=70"], jobs=p["jobs"])
    r, w = res["read"], res["write"]
    return {"metrics": [metric("read_iops", "Mixed 70/30 read IOPS", r["iops"], "IOPS"),
                        metric("write_iops", "Mixed 70/30 write IOPS", w["iops"], "IOPS"),
                        metric("total_iops", "Mixed 70/30 total IOPS", r["iops"] + w["iops"], "IOPS"),
                        metric("read_p99", "Mixed read p99 latency", r["p99_us"], "µs", False),
                        metric("write_p99", "Mixed write p99 latency", w["p99_us"], "µs", False)], "params": _sto_params(ctx)}


def t_sto_latency(ctx):
    # Fixed by definition (4 KiB, QD1, one job): the storage parameters do not apply, so results stay comparable.
    r = _fio(ctx, "qd1read", "randread", "4k", 1)["read"]
    w = _fio(ctx, "qd1write", "randwrite", "4k", 1)["write"]
    pts = [{"x": k, "read_us": r[f], "write_us": w[f]} for k, f in
           (("p50", "p50_us"), ("p95", "p95_us"), ("p99", "p99_us"), ("p99.9", "p999_us"))]
    return {"metrics": [metric("read_p50", "QD1 random read p50", r["p50_us"], "µs", False),
                        metric("read_p95", "QD1 random read p95", r["p95_us"], "µs", False),
                        metric("read_p99", "QD1 random read p99", r["p99_us"], "µs", False),
                        metric("write_p50", "QD1 random write p50", w["p50_us"], "µs", False),
                        metric("write_p95", "QD1 random write p95", w["p95_us"], "µs", False),
                        metric("write_p99", "QD1 random write p99", w["p99_us"], "µs", False)],
            "series": {"percentiles": {"x": "percentile", "points": pts}}, "params": _sto_params(ctx)}


# ---------------------------------------------------------------- native GPU compute (gpubench: OpenCL on Linux, Windows, macOS)
# These measure compute only. Rendering is measured in a browser (benchlab/browserbench.py) and the two families are never
# combined into one figure: a device that is fast at one may be slow at the other, and the software stacks differ.
GPUBENCH_VERSION = "benchlab-native gpubench 1 (OpenCL loaded at run time)"
SUSTAINED_MIN_S, SUSTAINED_MAX_S = 30, 300


def sustained_seconds(cfg):
    return max(SUSTAINED_MIN_S, min(SUSTAINED_MAX_S, 6 * cfg["duration"]))


def parse_gpubench(out, mode):
    """The helper's result for `mode`. A machine that cannot run the test (no OpenCL runtime, no hardware GPU in it, no
    such device index) is reported by the helper as status "unavailable" and becomes a skipped test with that reason."""
    try:
        r = json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise ToolError("gpubench produced invalid JSON")
    if not isinstance(r, dict) or r.get("gpubench") != 1 or r.get("mode") != mode:
        raise ToolError("gpubench output is not a version-1 result for this test")
    if r.get("status") == "unavailable":
        raise Skipped(str(r.get("reason") or "no GPU compute device is available")[:300])
    if r.get("status") != "ok" or not isinstance(r.get("device"), dict) or r.get("verified") is not True:
        raise ToolError(f"gpubench failed: {str(r.get('reason') or 'no verified result')[:300]}")
    return r


def _gpubench(ctx, mode, seconds, *extra):
    argv = ["gpubench", mode, str(seconds), str(ctx.cfg.get("gpu_device", -1)), *map(str, extra)]
    out, _ = ctx.exec(argv, 4 * seconds + 90)
    r = parse_gpubench(out, mode)
    d = r["device"]
    if d.get("software"):
        ctx.note(f"Device {d.get('index')} ({d.get('name')}) is a software device ({d.get('software_reason')}): this result "
                 "measures the CPU through OpenCL, not a GPU")
    if d.get("unified_memory"):
        ctx.note("This GPU shares host memory: device memory and transfer figures are system-memory figures")
    return r


def _gpu_params(r):
    d = r["device"]
    return {"api": r.get("api"), "device": d.get("name"), "device_index": d.get("index"), "selection": r.get("selection"),
            "vendor": d.get("vendor"), "driver": d.get("driver"), "platform": d.get("platform"),
            "device_version": d.get("device_version"), "device_type": d.get("type"), "software": bool(d.get("software")),
            "unified_memory": bool(d.get("unified_memory")), "device_memory_bytes": d.get("memory_bytes"),
            "devices_seen": r.get("devices_seen")}


def _stat(r, key):
    s = r.get(key)
    if not isinstance(s, dict) or not isinstance(s.get("median"), (int, float)) or not s["median"] > 0:
        raise ToolError(f"gpubench measured no work for {key}")
    return s


def t_gpu_compute(ctx):
    r = _gpubench(ctx, "compute", ctx.cfg["duration"])
    i, f = _stat(r, "int_ops"), _stat(r, "fp_flops")
    return {"metrics": [metric("gpu_int_ops", "GPU integer ops/s (xorshift32)", i["median"], "ops/s"),
                        metric("gpu_fp_flops", "GPU FP32 multiply-add FLOP/s", f["median"], "FLOP/s"),
                        metric("gpu_int_cv", "Integer run-to-run variation", i["cv"] * 100, "%", False),
                        metric("gpu_fp_cv", "FP32 run-to-run variation", f["cv"] * 100, "%", False)],
            "params": {"method": "2^20 work items per dispatch, rounds calibrated to about 150 ms; two warm-up dispatches "
                                 "discarded; median over dispatches; results checked against the host",
                       "items": r.get("items"), "int_iters": r.get("int_iters"), "fp_iters": r.get("fp_iters"),
                       "int_samples": i["samples"], "fp_samples": f["samples"], "int_best": i["best"], "fp_best": f["best"],
                       **_gpu_params(r)}}


def t_gpu_memory(ctx):
    # three device arrays and two host copies of one array: keep the host side inside the benchmark memory budget
    budget = _mem_budget_mb(ctx)
    if budget < 80:
        raise Skipped(f"memory budget ({budget} MiB) is too small for the GPU transfer buffers")
    # Unified-memory GPUs can consume host RAM for all three device arrays as well as both host copies.
    array_mb = min(128, budget // 5 // 16 * 16)
    r = _gpubench(ctx, "memory", ctx.cfg["duration"], array_mb)
    tri, cp, wr, rd = (_stat(r, k) for k in ("triad_bps", "copy_bps", "write_bps", "read_bps"))
    return {"metrics": [metric("gpu_triad_mbs", "Device memory triad", tri["median"] / 1e6, "MB/s"),
                        metric("gpu_copy_mbs", "Device memory copy", cp["median"] / 1e6, "MB/s"),
                        metric("gpu_h2d_mbs", "Host to device transfer", wr["median"] / 1e6, "MB/s"),
                        metric("gpu_d2h_mbs", "Device to host transfer", rd["median"] / 1e6, "MB/s")],
            "params": {"method": "triad a=b+s*c (12 bytes moved per element) and buffer copy (8 bytes per element) on the "
                                 "device; write and read of one array from pageable host memory; median over repetitions; "
                                 "data verified",
                       "array_bytes": r.get("array_bytes"), "triad_best_mbs": tri["best"] / 1e6, "copy_best_mbs": cp["best"] / 1e6,
                       "h2d_best_mbs": wr["best"] / 1e6, "d2h_best_mbs": rd["best"] / 1e6,
                       "samples": {"triad": tri["samples"], "copy": cp["samples"], "h2d": wr["samples"], "d2h": rd["samples"]},
                       **_gpu_params(r)}}


def sustained_summary(points):
    """start = median of the first fifth of the windows, end = median of the last fifth; the ratio is what the device
    still delivers at the end of the run relative to the start (100 % = no throttling seen)."""
    v = [p["flops"] for p in points]
    k = max(1, len(v) // 5)
    start, end = _median(v[:k]), _median(v[-k:])
    return {"start": start, "end": end, "ratio_pct": end / start * 100, "lowest": min(v), "lowest_pct": min(v) / start * 100}


def t_gpu_sustained(ctx):
    secs = sustained_seconds(ctx.cfg)
    r = _gpubench(ctx, "sustained", secs)
    pts = [{"x": p["t"], "flops": p["flops"]} for p in r.get("points") or []
           if isinstance(p, dict) and isinstance(p.get("flops"), (int, float)) and p["flops"] > 0 and p.get("t", 0) <= secs + 1e-6]
    if len(pts) < 5:
        raise ToolError("gpubench returned too few sustained windows")
    s = sustained_summary(pts)
    if s["ratio_pct"] < 90:
        ctx.note(f"Throughput fell to {s['ratio_pct']:.0f} % of its starting level over {secs} s: thermal or power limiting, "
                 "or other work on the GPU")
    return {"series": {"sustained": {"x": "seconds", "points": pts}},
            "metrics": [metric("gpu_sustained_flops", f"FP32 FLOP/s at the end of {secs} s", s["end"], "FLOP/s"),
                        metric("gpu_sustained_ratio", "Sustained ÷ starting throughput", s["ratio_pct"], "%"),
                        metric("gpu_sustained_lowest", "Lowest window ÷ starting throughput", s["lowest_pct"], "%")],
            "params": {"method": "FP32 kernel dispatched continuously; mean rate per window; start and end are the medians "
                                 "of the first and last fifth of the windows",
                       "seconds": secs, "window_s": r.get("window_s"), "dispatches": r.get("dispatches"),
                       "start_flops": s["start"], "temperature": "not recorded", **_gpu_params(r)}}


def _stream_est(c):
    # v2 arrays are >= 768 MiB (often ~3 GiB): roughly 0.35 s per repetition of all kernels on a mid-range server
    return 10 + max(5, min(40, c["duration"] * 3)) * 0.35 * int(c.get("repeats") or 1)


# est(cfg): approximate wall seconds for progress/ETA display.
# compare: the config keys that change what this test measures (beyond its recorded params).
TESTS = {
    "mac.cpu.native": dict(title="Native CPU throughput", category="cpu", tool="macbench", fn=t_mac_cpu, v=2,
                           compare=["duration", "max_threads"], est=lambda c: 2 * (c["duration"] + 1),
                           desc="Fixed integer throughput loop with one worker and the configured worker count (aggregate); scheduler-managed. "
                                "v2: the multi-worker figure is the sum over workers (v1 reported one worker's rate)."),
    "mac.compress.native": dict(title="Native zlib compression", category="cpu", tool="macbench", fn=t_mac_compress, v=2,
                                compare=["duration", "max_threads"], est=lambda c: 2 * (c["duration"] + 1),
                                desc="System zlib compression throughput, one worker and configured worker count (aggregate). "
                                     "v2: the multi-worker figure is the sum over workers (v1 reported one worker's rate)."),
    "mac.crypto.native": dict(title="Native cryptography", category="cpu", tool="macbench", fn=t_mac_crypto, v=1,
                              compare=["duration"], est=lambda c: c["duration"] + 1,
                              desc="Apple CommonCrypto AES-256-CBC and SHA-256 throughput with 8 KiB blocks."),
    "mac.compress.7zip": dict(title="7-Zip compression benchmark", category="cpu", tool="7zz", fn=t_mac_7zip, v=1,
                              compare=["duration", "max_threads"], est=lambda c: c["duration"] + 60,
                              desc="Optional 7zz built-in benchmark, when a verified native ARM64 Homebrew binary is installed."),
    "mac.storage.native": dict(title="Native scratch storage", category="storage", tool="macbench", fn=t_mac_storage, v=1,
                                compare=["duration", "storage_mb", "scratch"], est=lambda c: c["duration"] + 20,
                                desc="Bounded disposable-file sequential read/write and random-read benchmark on verified local APFS/HFS scratch."),
    # Native kernels from one portable source (benchcore/native/cpubench.c): the same workload on Linux, Windows and
    # macOS, so results compare across platforms when placement and helper version match. `advertised`: dispatched only to
    # agents that list the test in what they report (agents up to 2.5.0 report nothing and never receive it).
    "cpu.native": dict(title="Native CPU throughput (integer and FP64)", category="cpu", tool="cpubench", fn=t_cpu_native, v=1,
                       compare=["duration", "max_threads"], est=lambda c: 4 * (c["duration"] + 1), advertised=True,
                       desc="Fixed xorshift64 integer loop (the macOS native kernel) and eight dependent FP64 multiply-add chains, "
                            "1 worker and max_threads workers (aggregate of per-worker rates). Workers are pinned one per "
                            "physical core first, alternating NUMA nodes/sockets, SMT siblings last; macOS is scheduler-managed. "
                            "Runs natively on Linux, Windows and macOS."),
    "cpu.native_scaling": dict(title="Native CPU worker-count scaling", category="cpu", tool="cpubench", fn=t_cpu_native_scaling, v=1,
                               compare=["duration", "max_threads"], advertised=True,
                               est=lambda c: len(thread_ladder(c["max_threads"])) * (c["duration"] + 1) + 2 * (c["duration"] + 1),
                               desc="Native integer kernel at 1, 2, 4 … max workers plus the physical-core and per-node counts: "
                                    "speed-up, parallel efficiency, marginal gain and the SMT contribution. Same placement as "
                                    "Native CPU throughput."),
    # Native GPU compute (benchcore/native/gpubench.c). Graphics is measured in a browser, not here.
    "gpu.compute": dict(title="GPU compute throughput (integer and FP32)", category="gpu", tool="gpubench", fn=t_gpu_compute, v=1,
                        compare=["duration", "gpu_device"], est=lambda c: 2 * (c["duration"] + 3) + 5, advertised=True, since="2.7.0",
                        desc="Fixed OpenCL kernels on one GPU: xorshift32 integer rounds and four FP32 multiply-add chains over "
                             "2^20 work items, calibrated to about 150 ms per dispatch. Median over dispatches after warm-up, "
                             "with the run-to-run variation; results are checked against the host. Compute only: no rendering."),
    "gpu.memory": dict(title="GPU memory bandwidth and host transfers", category="gpu", tool="gpubench", fn=t_gpu_memory, v=1,
                       compare=["duration", "gpu_device"], est=lambda c: 4 * max(1, c["duration"] / 2) + 10, advertised=True, since="2.7.0",
                       desc="Triad and copy over three arrays in device memory (up to 128 MiB each), then host-to-device and "
                            "device-to-host transfers of one array from pageable host memory; the data read back is verified. "
                            "On a GPU that shares host memory these are system-memory figures."),
    "gpu.sustained": dict(title="GPU sustained compute", category="gpu", tool="gpubench", fn=t_gpu_sustained, v=1,
                          compare=["duration", "gpu_device"], est=lambda c: sustained_seconds(c) + 8, advertised=True, since="2.7.0",
                          desc="The FP32 kernel run continuously for six times the sample duration (30 s to 5 min): throughput "
                               "per window, and what the device still delivers at the end relative to the start. Shows thermal "
                               "and power limiting. Temperatures are not recorded."),
    "cpu.int_single": dict(title="Integer, single thread", category="cpu", tool="sysbench", fn=t_cpu_int_single, v=1,
                           compare=["duration"], est=lambda c: c["duration"] + 1, desc="sysbench cpu, prime search to 20000, 1 thread."),
    "cpu.int_multi": dict(title="Integer, all threads", category="cpu", tool="sysbench", fn=t_cpu_int_multi, v=1,
                          compare=["duration", "max_threads"], est=lambda c: c["duration"] + 1, desc="sysbench cpu with max_threads threads."),
    "cpu.scaling": dict(title="Worker-count scaling", category="cpu", tool="sysbench", fn=t_cpu_scaling, v=1,
                        compare=["duration", "max_threads"],
                        est=lambda c: (len(thread_ladder(c["max_threads"]))) * (c["duration"] + 1),
                        desc="sysbench cpu at 1, 2, 4 … max threads: speed-up, parallel efficiency and marginal gain."),
    "cpu.float": dict(title="Floating point (matrix product)", category="cpu", tool="stress-ng", fn=t_cpu_float, v=1,
                      compare=["duration", "max_threads"], est=lambda c: 2 * (c["duration"] + 1),
                      desc="stress-ng cpu matrixprod method, 1 and N workers."),
    "cpu.compress": dict(title="Compression (zlib)", category="cpu", tool="stress-ng", fn=t_cpu_compress, v=1,
                         compare=["duration", "max_threads"], est=lambda c: 2 * (c["duration"] + 1),
                         desc="stress-ng zlib deflate/inflate stressor, 1 and N workers."),
    "cpu.crypto": dict(title="Cryptographic throughput", category="cpu", tool="openssl", fn=t_cpu_crypto, v=1,
                       compare=["duration", "max_threads"], est=lambda c: 6 * (c["duration"] + 1),
                       desc="openssl speed -evp: AES-256-GCM, SHA-256, ChaCha20-Poly1305."),
    "cpu.per_node": dict(title="Per-NUMA-node throughput", category="cpu", tool="sysbench", fn=t_cpu_per_node, v=1,
                         compare=["duration", "max_threads"], est=lambda c: 2 * (c["duration"] + 1), needs="numactl",
                         desc="sysbench cpu bound to each NUMA node in turn (numactl). Skipped on single-node systems."),
    "mem.seq": dict(title="sysbench memory, sequential (cache-resident)", category="memory", tool="sysbench", fn=t_mem_seq, v=1,
                    compare=["duration", "max_threads"], est=lambda c: 4 * (c["duration"] + 1),
                    desc="sysbench memory, 1 MiB per-thread block walked repeatedly. Measures cache/memory-subsystem "
                         "throughput, not sustained DRAM bandwidth (see STREAM-style bandwidth)."),
    "mem.rand": dict(title="sysbench memory, random (cache-resident)", category="memory", tool="sysbench", fn=t_mem_rand, v=1,
                     compare=["duration", "max_threads"], est=lambda c: 4 * (c["duration"] + 1),
                     desc="sysbench memory, 4 KiB random-access blocks. Cache-resident by construction."),
    "mem.scaling": dict(title="sysbench memory scaling (cache-resident)", category="memory", tool="sysbench", fn=t_mem_scaling, v=1,
                        compare=["duration", "max_threads"],
                        est=lambda c: len(thread_ladder(c["max_threads"])) * (c["duration"] + 1),
                        desc="sysbench sequential read throughput versus worker count (cache-resident buffer)."),
    "mem.stream": dict(title="Sustained DRAM bandwidth (STREAM-style)", category="memory", tool="membw", fn=t_mem_stream, v=2,
                       compare=["duration", "max_threads", "stream_mb", "repeats"], est=_stream_est,
                       desc="Copy, scale, add, triad, read and write kernels over three arrays each ≥4× an upper bound of the "
                            "physical cache (virtualised cache reports are not trusted) and ≥256 MiB, bounded by host memory policy. "
                            "Workers are pinned one per core where supported; macOS uses scheduler-managed placement. "
                            "Best repetition per trial, median over trials."),
    "mem.stream_scaling": dict(title="DRAM bandwidth scaling", category="memory", tool="membw", fn=t_mem_stream_scaling, v=2,
                               compare=["duration", "max_threads", "stream_mb", "repeats"],
                               est=lambda c: len(thread_ladder(c["max_threads"])) * _stream_est(c) * 0.6,
                               desc="Triad bandwidth at 1, 2, 4 … max threads, same working set at every count: where memory bandwidth "
                                    "saturates. Placement is pinned where supported and scheduler-managed on macOS. "
                                    "Spikes that collapse again are flagged and excluded from the peak."),
    "mem.numa": dict(title="NUMA local vs remote memory", category="memory", tool="membw", fn=t_mem_numa, v=2,
                     compare=["duration", "max_threads", "stream_mb", "mem_mb", "repeats"], est=lambda c: 2 * _stream_est(c) + 4, needs="numactl",
                     desc="Triad bandwidth and pointer-chase latency with memory bound to the local then a remote node. "
                          "Skipped on single-node systems."),
    "mem.latency": dict(title="Memory latency", category="memory", tool="memlat", fn=t_mem_latency, v=2,
                        compare=["mem_mb", "duration"],
                        est=lambda c: 19 * max(0.15, min(1.0, c["duration"] / 10)) + 8 + c["mem_mb"] / 256,
                        desc="Native pointer-chase latency across working sets from 16 KiB upward. Linux and Windows control page modes "
                             "and compare huge pages; macOS reports actual OS page size with scheduler-managed placement."),
    "sto.seq": dict(title="Sequential read/write", category="storage", tool="fio", fn=t_sto_seq, v=1,
                    compare=["duration", "storage_mb", "scratch", *STORAGE_KEYS],
                    est=lambda c: 2 * (c["duration"] + 2 + c["storage_mb"] / 400), desc="fio sequential read then write, direct I/O. Default 1 MiB blocks at QD16, one job; block size, queue depth and jobs are configurable."),
    "sto.rand": dict(title="Random 4K read/write", category="storage", tool="fio", fn=t_sto_rand, v=1,
                     compare=["duration", "storage_mb", "scratch", *STORAGE_KEYS],
                     est=lambda c: 2 * (c["duration"] + 2 + c["storage_mb"] / 400), desc="fio random read then write, direct I/O. Default 4 KiB blocks at QD32, one job; block size, queue depth and jobs are configurable."),
    "sto.mixed": dict(title="Mixed 70/30 4K", category="storage", tool="fio", fn=t_sto_mixed, v=1,
                      compare=["duration", "storage_mb", "scratch", *STORAGE_KEYS],
                      est=lambda c: c["duration"] + 2 + c["storage_mb"] / 400, desc="fio random 70% read / 30% write, direct I/O. Uses the random block size, queue depth and jobs (default 4 KiB, QD32, one job)."),
    "sto.latency": dict(title="QD1 latency percentiles", category="storage", tool="fio", fn=t_sto_latency, v=1,
                        compare=["duration", "storage_mb", "scratch"],
                        est=lambda c: 2 * (c["duration"] + 2 + c["storage_mb"] / 400), desc="fio 4 KiB QD1, one job (fixed): p50/p95/p99/p99.9 completion latency."),
}

_CORE = ["cpu.int_single", "cpu.int_multi", "cpu.scaling", "cpu.float", "cpu.compress", "cpu.crypto", "cpu.native",
         "mem.seq", "mem.rand", "mem.scaling", "mem.latency", "sto.seq", "sto.rand", "sto.mixed", "sto.latency"]
BUILTIN_PROFILES = {
    "quick": ({"duration": 3, "storage_mb": 256, "mem_mb": 128,
               "tests": ["cpu.int_single", "cpu.int_multi", "cpu.native", "mem.seq", "mem.latency", "sto.rand"]},
              "Fast smoke profile (~1 minute)."),
    "standard": ({"duration": 6, "storage_mb": 1024, "mem_mb": 256, "tests": _CORE + ["mem.stream"]},
                 "Full core catalogue plus sustained DRAM bandwidth, balanced durations."),
    "thorough": ({"duration": 15, "storage_mb": 2048, "mem_mb": 512,
                  "tests": [t for t in TESTS if not t.startswith(("mac.", "gpu."))]},
                 "Every test including NUMA and bandwidth scaling, longer samples for stable numbers."),
    "macos-bounded": ({"duration": 2, "storage_mb": 64, "mem_mb": 256, "repeats": 3, "max_threads": 2,
                        "tests": ["mac.cpu.native", "mac.compress.native", "mac.crypto.native", "mem.stream",
                                  "mem.stream_scaling", "mem.latency", "mac.storage.native"]},
                       "Bounded Apple Silicon qualification: at most two workers, three 256 MiB STREAM-style arrays, short samples, and disposable local scratch I/O."),
    "cpu-only": ({"duration": 8, "storage_mb": 256, "mem_mb": 128, "tests": [t for t in TESTS if t.startswith("cpu.")]},
                 "CPU tests only."),
    "memory-only": ({"duration": 8, "storage_mb": 256, "mem_mb": 512, "tests": [t for t in TESTS if t.startswith("mem.")]},
                    "Memory tests only, including STREAM-style bandwidth and NUMA where present."),
    "dram-qualification": ({"duration": 10, "storage_mb": 256, "mem_mb": 1024, "repeats": 5,
                            "tests": ["mem.stream", "mem.stream_scaling", "mem.latency"]},
                           "Sustained DRAM bandwidth and latency for memory configuration decisions: cache-proof working "
                           "set, pinned threads, 5 independent trials with spread. Set max_threads, stream_mb and repeats as needed."),
    "gpu-compute": ({"duration": 5, "storage_mb": 256, "mem_mb": 512, "tests": [t for t in TESTS if t.startswith("gpu.")]},
                    "Native GPU compute through OpenCL: throughput, device memory and transfers, and a sustained run. The "
                    "host's policy must allow the gpu category. Rendering is measured from a browser on the GPU page."),
    "storage-only": ({"duration": 10, "storage_mb": 1024, "mem_mb": 128, "tests": [t for t in TESTS if t.startswith("sto.")]},
                     "Storage tests only (disposable scratch files)."),
}
CATALOGUE_VERSION = 6

# ---------------------------------------------------------------- browser rendering tests (never run by an agent)
# Measured by the BenchLab page itself in the browser of the device being judged, and stored as a run with
# source "browser" (benchlab/browserbench.py). They are in this registry so results, comparison and export know their
# titles, workload versions and comparability keys. They have no fn: validate_config refuses them and no platform offers
# them, so a job can never carry one. Rendering here, compute in the gpu.* tests: the two are not combined.
WEBBENCH_VERSION = "benchlab-web 1"
_WEB = dict(category="browser", tool="browser", fn=None, v=1, compare=["duration", "power_preference"], browser=True)
BROWSER_TESTS = {
    "web.render.pacing": dict(_WEB, title="Frame pacing (on-screen WebGL2)", est=lambda c: c["duration"] + 14,
                              desc="A fixed dashboard-like scene drawn on screen with requestAnimationFrame: detected refresh "
                                   "rate, frame-interval percentiles and late frames, then a load ladder to find the largest "
                                   "scene still drawn at the refresh rate. The display's refresh rate caps the frame rate, so "
                                   "this measures smoothness, not throughput."),
    "web.render.throughput": dict(_WEB, title="Rendering throughput (off-screen WebGL2)", est=lambda c: 3 * (c["duration"] + 2),
                                  desc="Unthrottled rendering into a 1920x1080 off-screen target, each batch completed with a "
                                       "one-pixel read-back: blended fill rate, small-triangle geometry rate and the dashboard "
                                       "scene's frame rate. Median over batches after warm-up."),
    "web.render.sustained": dict(_WEB, title="Sustained rendering (off-screen WebGL2)", est=lambda c: 62,
                                 desc="The fill-rate workload run continuously for 60 s: throughput per two-second window and "
                                      "what is still delivered at the end relative to the start."),
    "web.canvas2d": dict(_WEB, title="Canvas 2D chart drawing", est=lambda c: c["duration"] + 2,
                         desc="A fixed chart scene (polylines, filled areas, grid and text) drawn with the Canvas 2D API at "
                              "1280x720, each frame completed with a one-pixel read-back. What chart libraries and many "
                              "dashboards actually use."),
    "web.transfer": dict(_WEB, title="Texture upload and read-back (WebGL2)", est=lambda c: c["duration"] + 2,
                         desc="Upload of a 2048x2048 RGBA texture from page memory and read-back of the same 2048x2048 frame, in MB/s; "
                              "the pixels read back are checked."),
    "web.gpu.compute": dict(_WEB, title="WebGPU compute throughput", est=lambda c: 2 * (c["duration"] + 2),
                            desc="The native GPU test's integer and FP32 kernels as WebGPU compute shaders over 2^20 items; "
                                 "results are checked. Skipped where the browser has no WebGPU. Not interchangeable with the "
                                 "native OpenCL figures: the shader compiler and driver path differ."),
    "web.gpu.memory": dict(_WEB, title="WebGPU buffer copy and transfers", est=lambda c: c["duration"] + 3,
                           desc="Buffer-to-buffer copy on the device, upload with writeBuffer and read-back through a mapped "
                                "buffer, 64 MiB each, in MB/s. Skipped where the browser has no WebGPU."),
}
TESTS.update(BROWSER_TESTS)


def estimate_seconds(cfg):
    return int(sum(TESTS[t]["est"](cfg) for t in cfg["tests"]))


def agent_tests():
    """The tests an agent can be asked to run, in catalogue order (everything except the browser tests)."""
    return [k for k, v in TESTS.items() if not v.get("browser")]


def catalogue():
    return [{"id": k, "title": v["title"], "category": v["category"], "tool": v["tool"], "description": v["desc"],
             "browser": bool(v.get("browser")),
             "v": v["v"], "compare": v["compare"], "needs": v.get("needs"), "advertised": bool(v.get("advertised")),
             "since": v.get("since", "2.6.0") if v.get("advertised") else None,
             "platforms": [p for p in PLATFORMS if k in platform_test_ids(p)]}
            for k, v in TESTS.items()]


# Platforms each test runs on. Tests whose tool has no build for a platform are refused by the server and reported as
# skipped by the agent there, never emulated with another tool under the same id. The Windows agent ships the native
# memory helpers and, from 2.6.0, the portable native CPU kernels (cpubench); sysbench, stress-ng, openssl and fio have no
# Windows build.
PLATFORMS = ("linux", "windows", "macos")
PLATFORM = "windows" if os.name == "nt" else "macos" if __import__("sys").platform == "darwin" else "linux"
MACOS_TEST_IDS = ("mac.cpu.native", "mem.stream", "mem.stream_scaling", "mem.latency", "mac.compress.native",
                  "mac.crypto.native", "mac.storage.native", "mac.compress.7zip", "cpu.native", "cpu.native_scaling",
                  "gpu.compute", "gpu.memory", "gpu.sustained")
WINDOWS_TEST_IDS = ("cpu.native", "cpu.native_scaling", "mem.stream", "mem.stream_scaling", "mem.latency",
                    "gpu.compute", "gpu.memory", "gpu.sustained")


def platform_test_ids(platform):
    """Test IDs supported by the platform catalogue; macOS and Windows offer only native or portable fixed workloads."""
    if platform in ("macos", "darwin"):
        return list(MACOS_TEST_IDS)
    if platform == "windows":
        return list(WINDOWS_TEST_IDS)
    return [k for k, v in TESTS.items() if not k.startswith("mac.") and not v.get("browser")]


def advertised_tests(bin_dir=None):
    """What this agent reports to the server as runnable here (sent with the policy on enrolment and every poll): the
    platform's tests, less any whose shipped native helper is missing (e.g. x86-64 helpers removed on an aarch64 host)."""
    from .runner import NATIVE_TOOLS
    out = []
    for t in platform_test_ids(PLATFORM):
        tool = TESTS[t]["tool"]
        if bin_dir and tool in NATIVE_TOOLS:
            try:
                tool_path(tool, bin_dir)
            except (ToolError, Skipped):
                continue
        out.append(t)
    return out


def host_tests(platform, advertised=None):
    """(runnable, unavailable) for a host: runnable test IDs in catalogue order, and {test_id: reason} for every other
    catalogue test. `advertised` is the list the agent reported; an agent that reports none (2.5.0 and earlier) is
    offered only tests every such agent ships, so new tests are never dispatched by guessing from a version number."""
    offered = set(platform_test_ids(platform))
    adv = set(advertised) if isinstance(advertised, (list, tuple)) else None
    ok, why = [], {}
    for k, v in TESTS.items():
        if v.get("browser"):
            continue                    # measured from a browser; neither runnable nor "unavailable" on an agent
        if k not in offered:
            why[k] = f"not available on {platform}"
        elif adv is not None and k not in adv:
            why[k] = "not offered by this host's agent version"
        elif adv is None and v.get("advertised"):
            why[k] = f"needs agent {v.get('since', '2.6.0')} or later"
        else:
            ok.append(k)
    return ok, why


def supported(test_id, platform=PLATFORM):
    return test_id in platform_test_ids(platform)


def is_saturating(cfg, logical_cpus):
    """A job saturates the host when a multi-worker test may occupy every logical CPU at once. Single-threaded tests
    (cpu.int_single, mem.latency, storage) never do, whatever max_threads says."""
    return bool(logical_cpus) and cfg["max_threads"] >= logical_cpus and any(
        "max_threads" in TESTS[t]["compare"] and TESTS[t]["category"] in ("cpu", "memory") for t in cfg["tests"])
