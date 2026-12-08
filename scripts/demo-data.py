#!/usr/bin/env python3
"""Create a BenchLab data directory filled with synthetic demonstration data.

    python scripts/demo-data.py DATA_DIR [--password PW] [--days 42] [--seed 7]
    BENCHLAB_DATA=DATA_DIR python -m benchlab.cli serve

The fleet, its results and its history are invented. They are derived from genuine results of one small virtual
machine (scripts/demo/templates.json), scaled per synthetic host with a little noise, and submitted through the real
admin API and the real signed agent protocol, so they pass the same validation as real results. Run timestamps are
then spread over the past weeks so the overview, regression and comparison pages have history to show.

Use a demo database for evaluation, screenshots and UI development only. Its hosts cannot run anything: there are no
agents behind them, so they show as offline a minute and a half after seeding. Needs the development requirements
(requirements-dev.txt) for the in-process HTTP client.
"""
import argparse
import json
import math
import os
import random
import re
import secrets
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TEMPLATES = json.loads((ROOT / "scripts" / "demo" / "templates.json").read_text())
DEMO_URL = "https://benchlab.example.internal"

# Synthetic fleet. st: single-thread speed relative to the template VM; triad: sustained DRAM triad (MB/s);
# mem_ns: DRAM latency at 4 KiB pages; disk: storage factor; mem: channels and MT/s for the plausibility annotation.
FLEET = [
    dict(name="rack1-epyc9354", l2_mb=32, l3_mb=256, cls="physical", cpu="AMD EPYC 9354 32-Core Processor", cores=32, threads=64, sockets=1,
         numa=1, ram_gb=384, st=1.32, triad=318000, mem_ns=112, disk=2.2, mem=(12, 4800, "12 × 32 GB DDR5-4800 RDIMM"),
         virt="bare metal", group="rack1", power=(182, 455), runs=6),
    dict(name="rack1-xeon6230", l2_mb=40, l3_mb=55, cls="physical", cpu="Intel(R) Xeon(R) Gold 6230 CPU @ 2.10GHz", cores=40, threads=80,
         sockets=2, numa=2, ram_gb=192, st=0.86, triad=176000, mem_ns=96, disk=0.9, mem=(12, 2933, "12 × 16 GB DDR4-2933 RDIMM"),
         virt="bare metal", group="rack1", power=(208, 492), runs=6),
    dict(name="build-vm01", l2_mb=16, l3_mb=32, cls="vm", cpu="AMD EPYC 9354 32-Core Processor", cores=16, threads=16, sockets=1, numa=1,
         ram_gb=32, st=1.27, triad=96000, mem_ns=131, disk=1.6, virt="kvm", group="ci", parent="rack1-epyc9354", runs=7,
         regression=True),
    dict(name="ci-vm02", l2_mb=8, l3_mb=27.5, cls="vm", cpu="Intel Xeon Processor (Cascadelake)", cores=8, threads=8, sockets=1, numa=1,
         ram_gb=16, st=0.83, triad=47000, mem_ns=118, disk=0.7, virt="kvm", group="ci", parent="rack1-xeon6230", runs=5),
    dict(name="lab-ws01", l2_mb=16, l3_mb=64, cls="standalone", cpu="AMD Ryzen 9 7950X 16-Core Processor", cores=16, threads=32, sockets=1,
         numa=1, ram_gb=64, st=1.71, triad=63500, mem_ns=78, disk=2.6, mem=(2, 6000, "2 × 32 GB DDR5-6000 UDIMM"),
         virt="bare metal", group="", power=(71, 238), runs=4),
    dict(name="media-lxc", l2_mb=40, l3_mb=55, cls="container", cpu="Intel(R) Xeon(R) Gold 6230 CPU @ 2.10GHz", cores=4, threads=4, sockets=1,
         numa=1, ram_gb=8, st=0.84, triad=38000, mem_ns=97, disk=0.8, virt="lxc", group="", parent="rack1-xeon6230", runs=3,
         offline=True),
]
CANDIDATES = [
    dict(name="1U EPYC 9354, 384 GB", host="rack1-epyc9354", price=11850, watts_from="rack1-epyc9354"),
    dict(name="2U dual Xeon Gold 6230 (refurbished)", host="rack1-xeon6230", price=3900, watts_from="rack1-xeon6230"),
    dict(name="Ryzen 9 7950X workstation", host="lab-ws01", price=2450, watts_from="lab-ws01"),
]
CORE_TESTS = ["cpu.int_single", "cpu.int_multi", "cpu.scaling", "cpu.float", "cpu.compress", "cpu.crypto",
              "mem.stream", "mem.stream_scaling", "mem.latency", "mem.seq", "mem.rand"]
STORAGE_TESTS = ["sto.seq", "sto.rand", "sto.mixed", "sto.latency"]


def eff_threads(h, t=None):
    """Throughput-equivalent cores for t threads: SMT siblings add about a quarter of a core each."""
    t = h["threads"] if t is None else t
    return min(t, h["cores"]) + 0.25 * max(0, t - h["cores"])


def cache_facts(h):
    return {"L2": int(h["l2_mb"] * 1048576), "L3": int(h["l3_mb"] * 1048576)}


def array_mib(h):
    """STREAM array size per methodology 2: at least 4x the cache bound and at least 256 MiB."""
    from benchcore import benchmarks
    view = {"caches": cache_facts(h), "llc_bytes_total": cache_facts(h)["L3"], "virt": h["virt"], "cpu": h["cpu"],
            "physical_cores": h["cores"], "threads": h["threads"], "platform": "linux"}
    bound, basis, _ = benchmarks.cache_bound(view)
    return max(256, math.ceil(4 * bound / 1048576 / 16) * 16), bound, basis


def ladder(t):
    xs, x = [], 1
    while x < t:
        xs.append(x)
        x *= 2
    return sorted(set(xs + [t]))


def noisy(v, rng, sd=0.012):
    return v * (1 + rng.gauss(0, sd))


def scale_test(tpl, h, rng, T, slow=1.0):
    """One test result for host h, derived from the template. `slow` < 1 simulates a regression."""
    t = json.loads(json.dumps(tpl))
    base = TEMPLATES["base"]
    st = h["st"]
    multi = st * eff_threads(h, T) / base["threads"]
    bw = h["triad"] / base["triad_mbs"]
    tid = t["test_id"]
    for m in t["metrics"]:
        k, v = m["key"], m["value"]
        if tid == "cpu.int_single":
            f = st if m["hib"] else 1 / st
        elif tid in ("cpu.int_multi", "cpu.float", "cpu.compress", "cpu.crypto", "cpu.scaling"):
            if k in ("peak_threads",):
                m["value"] = float(T)
                continue
            if k in ("speedup_max",):
                m["value"] = round(eff_threads(h, T) * 0.97, 2)
                continue
            if k in ("scale_eff", "marginal_last"):
                m["value"] = round(100 * eff_threads(h, T) * 0.97 / T, 1)
                continue
            single = k.endswith("_1") or k.startswith("single")
            f = (st if single else multi * 0.97 * slow) if m["hib"] else 1 / st
        elif tid == "mem.stream":
            f = bw if m["unit"] == "MB/s" else 1.0
        elif tid == "mem.stream_scaling":
            if k in ("peak_threads", "sat_threads"):
                m["value"] = float(T if k == "peak_threads" else max(1, T // 2))
                continue
            f = (bw * 1.04) if k == "peak_triad" else min(st, bw * 3)
        elif tid == "mem.latency":
            f = {"l1_ns": 1 / st, "mem_ns": h["mem_ns"] / base["mem_ns"] / slow,
                 "mem_ns_thp": h["mem_ns"] * 0.89 / base["mem_ns"] / slow}.get(k, 1.0)
        elif tid in ("mem.seq", "mem.rand"):
            f = st if k.endswith("_1") else min(multi, bw * 4)
        elif tid.startswith("sto."):
            f = h["disk"] if m["hib"] else 1 / h["disk"]
        else:
            f = 1.0
        m["value"] = round(noisy(v * f, rng), 4)
        m["label"] = re.sub(r"\(4 threads\)", f"({T} threads)", m["label"])
    # Thread-dependent metric keys, parameters, commands and series.
    for m in t["metrics"]:
        m["key"] = re.sub(r"_4$", f"_{T}", m["key"])
    t["commands"] = [re.sub(r"--threads=4\b", f"--threads={T}", c) for c in t.get("commands") or []]
    t["commands"] = [re.sub(r"^membw (\d+) 4 ", rf"membw \g<1> {T} ", c) for c in t["commands"]]
    t["commands"] = [re.sub(r"--cpu 4 |--zlib 4 ", lambda mm: mm.group(0).replace("4", str(T)), c) for c in t["commands"]]
    p = t.get("params") or {}
    if "threads" in p:
        p["threads"] = T
    if "cpus" in p:
        p["cpus"] = list(range(min(T, h["cores"])))
    if tid in ("mem.stream", "mem.stream_scaling"):
        arr, bound, basis = array_mib(h)
        p.update(array_mib=arr, working_set_mib=3 * arr, llc_bytes_total=cache_facts(h)["L3"], cache_bound_bytes=bound,
                 cache_bound_basis=basis, rule_array_mib=arr, array_to_cache_ratio=round(arr * 1048576 / bound, 2),
                 dram_qualified=True)
        for m in t["metrics"]:
            if m["key"] == "working_set_mib":
                m["value"] = float(3 * arr)
        t["commands"] = [re.sub(r"^membw \d+ ", f"membw {arr} ", c) for c in t["commands"]]
    s = t.get("series") or {}
    if tid == "cpu.scaling":
        e1 = next(m["value"] for m in t["metrics"] if m["key"] == "peak_eps") / (eff_threads(h, T) * 0.97)
        pts = []
        for x in ladder(T):
            eff = min(x, h["cores"]) + 0.25 * max(0, x - h["cores"])
            eps = noisy(e1 * eff * (0.97 if x > 1 else 1.0), rng, 0.006)
            pts.append({"x": x, "eps": round(eps, 2), "speedup": round(eps / e1, 3),
                        "efficiency": round(100 * eps / e1 / x, 2), "marginal_pct": 0.0})
        for i in range(1, len(pts)):
            d = pts[i]["x"] - pts[i - 1]["x"]
            pts[i]["marginal_pct"] = round(100 * (pts[i]["eps"] - pts[i - 1]["eps"]) / (e1 * d), 2)
        pts[0]["marginal_pct"] = 100.0
        s = {"scaling": {"x": "threads", "points": pts}}
        t["commands"] = [f"sysbench cpu --threads={x} --time=6 --cpu-max-prime=20000 run" for x in ladder(T)]
    elif tid == "mem.stream_scaling":
        peak = next(m["value"] for m in t["metrics"] if m["key"] == "peak_triad")
        single = next(m["value"] for m in t["metrics"] if m["key"] == "single_triad")
        pts = []
        for x in ladder(T):
            v = noisy(peak * (1 - math.exp(-x * single / peak)), rng, 0.008)
            pts.append({"x": x, "triad_mbs": round(v, 1), "triad_min": round(v * 0.99, 1), "triad_max": round(v * 1.004, 1),
                        "triad_median_rep": round(v * 0.985, 1), "imbalance": round(1 + 0.01 * math.log2(x + 1), 3),
                        "copy_mbs": round(v * 0.8, 1), "read_mbs": round(v * 0.74, 1), "speedup": round(v / single, 3)})
        s = {"scaling": {"x": "threads", "points": pts}}
        arr = (p.get("array_mib") or 272)
        t["commands"] = [f"membw {arr} {x} 7 1" for x in ladder(T)]
    elif tid == "mem.latency" and "latency" in s:
        ratio = h["mem_ns"] / TEMPLATES["base"]["mem_ns"] / slow
        for pt in s["latency"]["points"]:
            f = ratio if pt["x"] >= 32768 else (1 / st)
            for k in ("ns", "ns_min", "ns_max"):
                if k in pt:
                    pt[k] = round(noisy(pt[k] * f, rng, 0.004), 3)
    elif tid == "mem.stream" and "trials" in s:
        for tr in s["trials"]:
            for kern in tr.values():
                if isinstance(kern, dict):
                    for k in ("mb_s", "mb_s_median"):
                        if k in kern:
                            kern[k] = round(kern[k] * bw, 1)
    t["series"] = s
    t["started"] = time.time() - 5
    t["finished"] = time.time()
    return t


L3_INSTANCES = {"AMD EPYC 9354 32-Core Processor": 8, "AMD Ryzen 9 7950X 16-Core Processor": 2,
                "Intel(R) Xeon(R) Gold 6230 CPU @ 2.10GHz": 2}


def cpu_facts(h):
    """The cache facts the real inventory emits from lscpu (total size, instance count, provenance)."""
    src = "hypervisor" if h["cls"] == "vm" else "verified"
    def size(mib):
        return f"{mib * 1024:g} KiB" if mib < 1 else f"{mib:g} MiB"
    l3i = 1 if h["cls"] == "vm" else L3_INSTANCES.get(h["cpu"], 1)
    return [{"label": "L1d cache", "value": f"{size(h['cores'] * 32 / 1024)} ({h['cores']} instances)", "source": src},
            {"label": "L2 cache", "value": f"{size(h['l2_mb'])} ({h['cores']} instances)", "source": src},
            {"label": "L3 cache", "value": f"{size(h['l3_mb'])} ({l3i} instance{'s' if l3i > 1 else ''})", "source": src}]


def inventory(h):
    summary = {"cpu": h["cpu"], "threads": h["threads"], "usable_cpus": h["threads"],
               "physical_cores": h["cores"] if h["virt"] == "bare metal" else None, "sockets": h["sockets"],
               "ram_kib": h["ram_gb"] * 1048576, "numa_nodes": h["numa"], "virt": h["virt"],
               "container": "lxc" if h["virt"] == "lxc" else None, "os": "Debian GNU/Linux 13 (trixie)",
               "kernel": "6.12.57+deb13-amd64", "llc_bytes_total": int(h["l3_mb"] * 1048576), "platform": "linux"}
    return {"sections": [{"title": t, "facts": cpu_facts(h) if t == "CPU" else [], "raw": {}}
                         for t in ("System", "CPU", "Memory", "Storage", "Power & temperature")],
            "summary": summary, "facts": {"logical_cpus": h["threads"]},
            "fingerprint": {"cpu": h["cpu"], "threads": h["threads"], "ram_kib": summary["ram_kib"], "kernel": summary["kernel"],
                            "hostname": h["name"]}}


def policy(h):
    phys = h["cls"] == "physical"
    return {"classification": h["cls"], "production": phys, "max_workers": h["threads"],
            "allow_saturation": h["cls"] != "container", "allowed_categories": ["cpu", "memory", "storage"],
            "max_storage_mb": 16384 if h["cls"] in ("physical", "standalone") else 8192, "max_mem_mb": 4096,
            "max_job_seconds": 3600, "scratch": {"default": "/var/lib/rizobench-agent/scratch"}}


class Agent:
    def __init__(self, c, protocol, j, h):
        self.c, self.protocol, self.h = c, protocol, h
        self.id, self.secret, self.host_id = j["agent_id"], j["secret"], j["host_id"]

    def post(self, path, payload):
        body = json.dumps(payload).encode()
        full = "/api/agent/v1" + path
        hdr = self.protocol.header(self.id, self.secret, "POST", full, body)
        r = self.c.post(full, content=body, headers={"Authorization": hdr, "Content-Type": "application/json"})
        if r.status_code != 200:
            raise SystemExit(f"agent {self.h['name']}: {path}: {r.status_code} {r.text[:300]}")
        return r.json()

    def poll(self):
        return self.post("/poll", {"status": "idle", "agent_version": "2.5.0", "wait": 0})


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("data_dir")
    ap.add_argument("--password", help="password for the 'demo' administrator (default: generated and printed)")
    ap.add_argument("--days", type=int, default=42, help="spread the run history over this many days")
    ap.add_argument("--seed", type=int, default=7)
    a = ap.parse_args()
    data = Path(a.data_dir).resolve()
    if data.exists() and any(data.iterdir()):
        sys.exit(f"{data} is not empty; demo data is only written to a new, empty directory")
    data.mkdir(parents=True, exist_ok=True)
    os.environ.update(BENCHLAB_DATA=str(data), BENCHLAB_PUBLIC_URL=DEMO_URL, BENCHLAB_CURRENCY="GBP")
    sys.path.insert(0, str(ROOT))
    from fastapi.testclient import TestClient
    from benchcore import protocol
    from benchlab import app as A, auth, config, db, hosts

    rng = random.Random(a.seed)
    db.init()
    A.seed_profiles()
    pw = a.password or secrets.token_urlsafe(12)
    auth.create_user("demo", pw)
    # A placeholder manifest lets the API issue enrolment tokens; it is removed again below.
    config.BUNDLE_DIR.mkdir(parents=True, exist_ok=True)
    (config.BUNDLE_DIR / "manifest.json").write_text(json.dumps({"version": "2.5.0", "file": "demo-placeholder.tar.gz",
                                                                 "sha256": "0" * 64, "commit": "demo"}))
    hosts._manifest.clear()

    with TestClient(A.app, client=("127.0.0.1", 50000), headers={"X-Requested-With": "benchlab"}) as c:
        assert c.post("/api/auth/login", json={"username": "demo", "password": pw}).status_code == 200
        agents, ids = {}, {}
        for h in FLEET:
            body = {"name": h["name"], "classification": h["cls"], "group": h.get("group", ""), "system_trust": True,
                    "parent_id": ids.get(h.get("parent"))}
            r = c.post("/api/enroll-tokens", json=body)
            r.raise_for_status()
            tok = re.search(r"printf %s ([A-Za-z0-9_\-]+) >", r.json()["command"]).group(1)
            e = c.post("/api/agent/v1/enroll", json={"token": tok, "agent_version": "2.5.0", "protocol": 1,
                                                     "hostname": h["name"], "inventory": inventory(h), "policy": policy(h),
                                                     "machine_hash": "demo-" + h["name"]})
            e.raise_for_status()
            ag = Agent(c, protocol, e.json(), h)
            ag.poll()
            agents[h["name"]], ids[h["name"]] = ag, ag.host_id
        # A host whose agent was never installed, to show the pending state.
        c.post("/api/enroll-tokens", json={"name": "spare-node", "classification": "physical", "system_trust": True})

        tpl = {t["test_id"]: t for t in TEMPLATES["tests"]}
        runs = []          # (run_id, host, run index)
        # Seed the flagship host last: the overview opens on the host with the newest run.
        for h in sorted(FLEET, key=lambda x: x["name"] == "rack1-epyc9354"):
            ag = agents[h["name"]]
            for i in range(h["runs"]):
                tests = CORE_TESTS + (STORAGE_TESTS if i % 2 == 0 and h["cls"] != "container" else [])
                label = "baseline" if i == 0 else ("after kernel update" if h.get("regression") and i == h["runs"] - 1 else "")
                r = c.post("/api/runs", json={"profile": "standard", "host_ids": [ag.host_id], "label": label,
                                              "overrides": {"tests": tests, "storage_mb": 1024,
                                                            "max_threads": h["threads"] - (h["cls"] == "container")},
                                              "confirm_saturation": True, "confirm_production": True})
                if r.status_code != 200:
                    raise SystemExit(f"queue {h['name']}: {r.status_code} {r.text[:300]}")
                rid = r.json()["id"]
                job = ag.poll().get("job")
                assert job and job["run_id"] == rid, f"no job for {h['name']}"
                slow = 0.82 if h.get("regression") and i == h["runs"] - 1 else 1.0
                T = int(job["config"].get("max_threads") or h["threads"])
                results = [scale_test(tpl[t], h, rng, T, slow) for t in job["config"]["tests"] if t in tpl]
                ag.post(f"/jobs/{rid}/result", {"lease": job["lease"], "status": "done", "tests": results,
                                                "env": {"agent_version": "2.5.0", "platform": "linux",
                                                        "facts": {"caches": cache_facts(h), "platform": "linux"},
                                                        "tool_versions": TEMPLATES["tool_versions"]},
                                                "snapshot": {"summary": inventory(h)["summary"], "agent_version": "2.5.0"}})
                runs.append((rid, h, i))
                if h.get("mem"):
                    ch, mts, dimms = h["mem"]
                    c.put(f"/api/runs/{rid}/annotation", json={"dimms": dimms, "channels": ch, "mt_s": mts,
                                                               "source": "demo data"}).raise_for_status()
                if h.get("power") and i == h["runs"] - 1:
                    idle, load = h["power"]
                    c.put(f"/api/runs/{rid}/power", json={"idle_w": idle, "load_w": load,
                                                          "notes": "wall meter (demo data)"}).raise_for_status()
        last = {h["name"]: max(rid for rid, hh, _ in runs if hh is h) for h in FLEET}
        for cand in CANDIDATES:
            h = next(x for x in FLEET if x["name"] == cand["host"])
            c.post("/api/candidates", json={"name": cand["name"], "cpu": h["cpu"], "price_gbp": cand["price"],
                                            "cores": h["cores"], "threads": h["threads"], "ram_gb": h["ram_gb"],
                                            "watts": h["power"][1], "watts_kind": "measured", "run_id": last[h["name"]],
                                            "notes": "demo data"}).raise_for_status()
        c.put("/api/settings", json={"kwh_price": 0.28, "hours_per_year": 8760, "currency": "GBP"}).raise_for_status()

    # Spread the history over the past weeks: run i of n lands at an even step, at a plausible hour.
    con = sqlite3.connect(config.DB_PATH)
    now = time.time()
    for rid, h, i in runs:
        n = h["runs"]
        when = now - a.days * 86400 * (1 - (i + 0.5) / n) - rng.uniform(0, 4) * 3600 - 7200
        dur = 240 + rng.uniform(0, 120)
        row = con.execute("SELECT created, finished FROM runs WHERE id=?", (rid,)).fetchone()
        shift = when - row[1]
        con.execute("UPDATE runs SET created=created+?, started=started+?, finished=finished+?, result_at=result_at+?, "
                    "dispatched=dispatched+?, last_progress=last_progress+? WHERE id=?", (shift,) * 6 + (rid,))
        con.execute("UPDATE runs SET started=finished-? WHERE id=?", (dur, rid))
        con.execute("UPDATE run_tests SET started=started+?, finished=finished+? WHERE run_id=?", (shift, shift, rid))
    for k, h in enumerate(FLEET):
        con.execute("UPDATE hosts SET last_ip=?, created=?, enrolled=? WHERE name=?",
                    (f"192.0.2.{10 + k}", now - (a.days + 3) * 86400, now - (a.days + 2) * 86400, h["name"]))
        if h.get("offline"):
            con.execute("UPDATE hosts SET last_seen=? WHERE name=?", (now - 3 * 86400, h["name"]))
    con.execute("UPDATE campaigns SET created=(SELECT MIN(created) FROM runs WHERE runs.campaign_id=campaigns.id)")
    con.commit()
    con.close()
    for f in config.BUNDLE_DIR.iterdir():
        f.unlink()
    print(f"demo data written to {data}")
    print(f"username: demo\npassword: {pw}" if not a.password else "username: demo")
    print(f"start: BENCHLAB_DATA={data} python -m benchlab.cli serve")


if __name__ == "__main__":
    main()
