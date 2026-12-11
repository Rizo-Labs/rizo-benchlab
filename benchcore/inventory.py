"""Hardware inventory with explicit provenance for every fact.

source is one of: verified | hypervisor | inferred | unavailable
"""
import glob
import json
import os
import platform
import re
import subprocess
import sys
import time
from pathlib import Path


def _run(argv, timeout=8):
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env={"LC_ALL": "C", "PATH": "/usr/sbin:/usr/bin:/sbin:/bin"}).stdout
    except Exception:
        return ""


def _read(path):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return None


def fact(label, value, source, note=""):
    if value in (None, ""):
        return {"label": label, "value": "unavailable", "source": "unavailable", "note": note or "not exposed to this system"}
    return {"label": label, "value": value, "source": source, "note": note}


def lscpu_map():
    d = {}
    for line in _run(["lscpu"]).splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            d[k.strip()] = v.strip()
    return d


def detect_virt():
    v = _run(["systemd-detect-virt"]).strip()
    return v if v and v != "none" else None


def detect_container():
    v = _run(["systemd-detect-virt", "--container"]).strip()
    return v if v and v != "none" else None


def _cpulist(text):
    out = []
    for part in (text or "").strip().split(","):
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            out.extend(range(int(a), int(b) + 1))
        else:
            out.append(int(part))
    return out


def numa_nodes():
    nodes = []
    for n in sorted(glob.glob("/sys/devices/system/node/node[0-9]*"), key=lambda x: int(re.sub(r"\D", "", os.path.basename(x)))):
        cpus = _cpulist(_read(n + "/cpulist"))
        m = re.search(r"MemTotal:\s+(\d+) kB", _read(n + "/meminfo") or "")
        nodes.append({"id": int(os.path.basename(n)[4:]), "cpus": cpus, "mem_kib": int(m.group(1)) if m else None})
    return nodes


def caches():
    """Unique caches from sysfs: {"L1d": {"size_bytes":…, "instances":…}, …}. Instances are counted by distinct
    shared_cpu_list, so totals are correct on multi-socket and chiplet parts."""
    seen = {}
    for idx in glob.glob("/sys/devices/system/cpu/cpu[0-9]*/cache/index[0-9]*"):
        lvl, typ, size = _read(idx + "/level"), _read(idx + "/type"), _read(idx + "/size")
        shared = _read(idx + "/shared_cpu_list")
        if not (lvl and typ and size):
            continue
        m = re.match(r"(\d+)([KMG]?)", size)
        if not m:
            continue
        b = int(m.group(1)) * {"": 1, "K": 1024, "M": 1048576, "G": 1073741824}[m.group(2)]
        name = f"L{lvl}" + ({"Data": "d", "Instruction": "i"}.get(typ, ""))
        seen.setdefault(name, {})[shared] = b
    return {k: {"size_bytes": next(iter(v.values())), "instances": len(v), "total_bytes": sum(v.values())} for k, v in seen.items()}


def usable_cpus():
    try:
        return len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        return os.cpu_count() or 1


def cgroup_limits():
    """cgroup v2 limits applying to this process (meaningful inside containers)."""
    out = {}
    rel = (_read("/proc/self/cgroup") or "").split("::")[-1].strip() or "/"
    base = "/sys/fs/cgroup" + (rel if rel != "/" else "")
    cpu_max = _read(base + "/cpu.max") or _read("/sys/fs/cgroup/cpu.max")
    if cpu_max and not cpu_max.startswith("max"):
        q, per = cpu_max.split()
        out["cpu_quota_cpus"] = round(int(q) / int(per), 2)
    mem_max = _read(base + "/memory.max") or _read("/sys/fs/cgroup/memory.max")
    if mem_max and mem_max != "max" and mem_max.isdigit():
        out["memory_max_bytes"] = int(mem_max)
    return out


def host_facts():
    """Compact facts the agent uses to size and police workloads."""
    if sys.platform == "darwin":
        from . import darwin
        return darwin.host_facts()
    c = caches()
    llc = None
    for lvl in ("L4", "L3", "L2"):
        if lvl in c:
            llc = c[lvl]["total_bytes"]
            break
    mem = {}
    for line in (_read("/proc/meminfo") or "").splitlines():
        k, v = line.split(":", 1)
        mem[k] = int(v.split()[0])
    L = lscpu_map()
    sockets, cps = L.get("Socket(s)"), L.get("Core(s) per socket")
    phys = int(sockets) * int(cps) if sockets and cps and sockets.isdigit() and cps.isdigit() else None
    return {"logical_cpus": os.cpu_count() or 1, "usable_cpus": usable_cpus(), "numa": numa_nodes(),
            "caches": {k: v["total_bytes"] for k, v in c.items()}, "llc_bytes_total": llc,
            # per-level size and instance count: benchmarks.cache_bound needs the per-instance L3 when the reported
            # topology is virtual (WSL2/VMs typically expose one L3 instance whatever the physical layout)
            "cache_detail": c, "cpu_model": L.get("Model name"), "physical_cores": phys,
            "mem_total_kib": mem.get("MemTotal"), "mem_available_kib": mem.get("MemAvailable"),
            "virt": detect_virt(), "container": detect_container(), "cgroup": cgroup_limits()}


NOTABLE_FLAGS = ["sse4_2", "avx", "avx2", "fma", "avx512f", "avx512bw", "avx512vl", "avx512_vnni", "aes", "pclmulqdq",
                 "sha_ni", "vaes", "bmi2", "rdrand", "rdseed", "erms", "tsc_known_freq", "constant_tsc", "vmx", "svm", "hypervisor"]


def cpu_section(virt, container=None):
    L = lscpu_map()
    src = "hypervisor" if virt and not container else "verified"
    flags = set(L.get("Flags", "").split())
    model = L.get("Model name")
    nominal = None
    m = re.search(r"@\s*([\d.]+)\s*GHz", model or "")
    if m:
        nominal = f"{m.group(1)} GHz"
    sockets = L.get("Socket(s)")
    cps = L.get("Core(s) per socket")
    tpc = L.get("Thread(s) per core")
    logical = L.get("CPU(s)")
    phys = str(int(sockets) * int(cps)) if sockets and cps and sockets.isdigit() and cps.isdigit() else None
    mhz = L.get("CPU MHz") or None
    maxmhz = L.get("CPU max MHz")
    caches = {k: v for k, v in L.items() if re.match(r"L[123]d? cache|L[123]i? cache", k)}
    out = [
        fact("Vendor", L.get("Vendor ID"), src), fact("Model", model, src),
        fact("Architecture", L.get("Architecture") or platform.machine(), "verified"),
        fact("Sockets", sockets, src, "as presented to the guest" if virt else ""),
        fact("Physical cores", phys, src if not virt else "hypervisor", "guest vCPU topology, not host silicon" if virt else ""),
        fact("Logical threads", logical, src), fact("Threads per core", tpc, src),
        fact("Nominal frequency", nominal, "inferred", "parsed from model-name string"),
        fact("Current frequency", f"{float(mhz):.0f} MHz" if mhz else None, src,
             "hypervisor-reported; may not reflect host DVFS" if virt else ""),
        fact("Max frequency", f"{float(maxmhz):.0f} MHz" if maxmhz else None, src),
    ]
    if container:
        out.append(fact("Container", container, "verified",
                        "CPU model and topology are the host's; this container may use only part of it"))
    lim = cgroup_limits()
    out.append(fact("CPUs usable here", str(usable_cpus()) + (f" (cgroup quota {lim['cpu_quota_cpus']} CPUs)" if lim.get("cpu_quota_cpus") else ""),
                    "verified", "scheduler affinity mask of the agent process"))
    for k, v in caches.items():
        out.append(fact(k, v, src))
    out.append(fact("Instruction capabilities", ", ".join(f for f in NOTABLE_FLAGS if f in flags) or None, src,
                    "selected flags from CPUID"))
    return {"title": "CPU", "facts": out, "raw": {"logical": int(logical) if logical and logical.isdigit() else os.cpu_count(),
                                                   "model": model, "flags_count": len(flags)}}


def memory_section(virt, priv=None, container=None):
    mi = {}
    for line in (_read("/proc/meminfo") or "").splitlines():
        k, v = line.split(":", 1)
        mi[k] = int(v.split()[0])
    src = "hypervisor" if virt else "verified"
    total = mi.get("MemTotal")
    facts = [fact("Installed (visible) RAM", f"{total / 1048576:.1f} GiB" if total else None, src,
                  "memory presented to the guest" if virt else ""),
             fact("Swap", f"{mi.get('SwapTotal', 0) / 1048576:.1f} GiB", "verified")]
    nodes = sorted(glob.glob("/sys/devices/system/node/node[0-9]*"))
    facts.append(fact("NUMA nodes", str(len(nodes)) if nodes else None, src))
    for n in nodes:
        t = _read(n + "/meminfo")
        m = re.search(r"MemTotal:\s+(\d+) kB", t or "")
        if m:
            facts.append(fact(f"{os.path.basename(n)} memory", f"{int(m.group(1)) / 1048576:.1f} GiB", src))
    lsmem = _run(["lsmem", "--summary=only", "-b"])
    mb = re.search(r"Memory block size:\s+(\d+)", lsmem)
    if mb:
        facts.append(fact("Hotplug block size", f"{int(mb.group(1)) // 1048576} MiB", src))
    lim = cgroup_limits()
    if lim.get("memory_max_bytes"):
        facts.append(fact("cgroup memory limit", f"{lim['memory_max_bytes'] / 1073741824:.1f} GiB", "verified",
                          "applies to this container/service"))
    dimms = (priv or {}).get("dimms")
    raw = {"total_kib": total, "dimms": None}
    if virt and not container:
        facts.append(fact("DIMM slots / speed / type", None, "unavailable", "DIMM topology is not visible from inside a virtual machine"))
    elif dimms is None:
        facts.append(fact("DIMM slots / speed / type", None, "unavailable",
                          "needs the privileged inventory helper (dmidecode as root); not collected yet" if not container
                          else "DMI tables are not readable inside a container"))
    else:
        populated = [d for d in dimms if d.get("size_mb")]
        speeds = sorted({d.get("configured_speed") or d.get("speed") for d in populated if (d.get("configured_speed") or d.get("speed"))})
        types = sorted({d.get("type") for d in populated if d.get("type")})
        facts.append(fact("DIMM slots populated", f"{len(populated)} of {len(dimms)}", "verified", "dmidecode type 17"))
        facts.append(fact("DIMM type / configured speed", " / ".join(filter(None, [", ".join(types), ", ".join(speeds)])) or None, "verified"))
        facts.append(fact("DIMM sizes", ", ".join(sorted({f"{d['size_mb'] // 1024} GiB" for d in populated})) or None, "verified"))
        raw["dimms"] = populated
        raw["dimm_slots"] = len(dimms)
    return {"title": "Memory", "facts": facts, "raw": raw}


def system_section(virt, priv=None, container=None):
    osr = {}
    for line in (_read("/etc/os-release") or "").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            osr[k] = v.strip('"')
    dmi = lambda f: _read(f"/sys/class/dmi/id/{f}")
    facts = [fact("Hostname", platform.node(), "verified"), fact("Operating system", osr.get("PRETTY_NAME"), "verified"),
             fact("Kernel", platform.release(), "verified"),
             fact("Virtualisation", virt or "none (bare metal)", "verified", "systemd-detect-virt"),
             fact("Hypervisor vendor", lscpu_map().get("Hypervisor vendor"), "hypervisor"),
             fact("Platform vendor (DMI)", dmi("sys_vendor"), "hypervisor" if virt else "verified"),
             fact("Platform product (DMI)", dmi("product_name"), "hypervisor" if virt else "verified"),
             fact("BIOS", " ".join(x for x in (dmi("bios_vendor"), dmi("bios_version")) if x) or None,
                  "hypervisor" if virt else "verified")]
    micro = None
    for line in (_read("/proc/cpuinfo") or "").splitlines():
        if line.startswith("microcode"):
            micro = line.split(":", 1)[1].strip()
            break
    facts.append(fact("CPU microcode", micro, "hypervisor" if virt else "verified"))
    gov = _read("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor")
    facts.append(fact("CPU frequency governor", gov, "verified", "read only; BenchLab never changes it"))
    if priv and priv.get("bios"):
        b = priv["bios"]
        facts.append(fact("BIOS (dmidecode)", " ".join(x for x in (b.get("vendor"), b.get("version"), b.get("release_date")) if x) or None,
                          "hypervisor" if virt else "verified"))
    if priv and priv.get("system", {}).get("serial_present") is not None:
        facts.append(fact("System serial number", "recorded locally only" if priv["system"]["serial_present"] else None, "verified",
                          "serial numbers are never sent to the central server"))
    if virt:
        pn = (dmi("product_name") or "")
        guess = "Proxmox VE / QEMU-KVM guest" if "standard pc" in pn.lower() or "qemu" in pn.lower() else None
        facts.append(fact("Probable hypervisor stack", guess, "inferred", "from DMI strings and CPUID leaf"))
    return {"title": "System", "facts": facts, "raw": {"virt": virt, "container": container, "os": osr.get("PRETTY_NAME"),
                                                        "kernel": platform.release(), "microcode": micro, "governor": gov,
                                                        "bios": (priv or {}).get("bios") or {"vendor": dmi("bios_vendor"), "version": dmi("bios_version")},
                                                        "product": dmi("product_name"), "vendor": dmi("sys_vendor")}}


def storage_section(virt, scratch_dirs=None):
    facts, devs = [], []
    try:
        data = json.loads(_run(["lsblk", "-J", "-b", "-o", "NAME,SIZE,TYPE,ROTA,MODEL,FSTYPE,MOUNTPOINT"]) or "{}")
    except ValueError:
        data = {}
    for d in data.get("blockdevices", []):
        if d.get("type") in ("loop", "rom"):
            continue
        rota = d.get("rota")
        kind = "rotational" if rota in (True, "1", 1) else "non-rotational (SSD/virtual)"
        parts = [c.get("mountpoint") for c in d.get("children", []) if c.get("mountpoint")]
        facts.append(fact(f"/dev/{d['name']}", f"{int(d['size']) / 1e9:.0f} GB, {kind}" + (f", mounts: {', '.join(parts)}" if parts else ""),
                          "hypervisor" if virt else "verified", f"model: {d['model']}" if d.get("model") else ""))
        devs.append({"name": d["name"], "size": int(d["size"]), "rota": kind, "model": d.get("model")})
    # -B1: sizes in bytes. Plain -P reports 1024-byte blocks, which were previously divided as if they were bytes
    # (every filesystem read 1024x too small, e.g. a 345 GB root as "0 GB").
    for line in _run(["df", "-PT", "-B1", "-x", "tmpfs", "-x", "devtmpfs", "-x", "squashfs", "-x", "overlay"]).splitlines()[1:]:
        p = line.split()
        if len(p) >= 7:
            facts.append(fact(f"Filesystem {p[6]}", f"{p[1]}, {int(p[2]) / 1e9:.0f} GB total, {int(p[4]) / 1e9:.0f} GB free", "verified"))
    scratch = []
    for name, path in (scratch_dirs or {}).items():
        try:
            import shutil
            u = shutil.disk_usage(path)
            fs = _run(["stat", "-f", "-c", "%T", path]).strip()
            scratch.append({"name": name, "path": path, "free_bytes": u.free, "total_bytes": u.total, "fs": fs})
            facts.append(fact(f"Scratch '{name}'", f"{path} ({fs}), {u.free / 1e9:.0f} GB free of {u.total / 1e9:.0f} GB", "verified",
                              "benchmark files are created and removed here only"))
        except OSError as e:
            scratch.append({"name": name, "path": path, "error": str(e)})
            facts.append(fact(f"Scratch '{name}'", None, "unavailable", f"{path}: {e.strerror}"))
    return {"title": "Storage", "facts": facts, "raw": {"devices": devs, "scratch": scratch}}


def telemetry_section(virt, power_file=None):
    facts = []
    temps = []
    for f in glob.glob("/sys/class/hwmon/hwmon*/temp*_input"):
        v = _read(f)
        if v and v.lstrip("-").isdigit():
            temps.append(f"{int(v) / 1000:.0f} C")
    for f in glob.glob("/sys/class/thermal/thermal_zone*/temp"):
        v = _read(f)
        if v and v.lstrip("-").isdigit():
            temps.append(f"{int(v) / 1000:.0f} C")
    facts.append(fact("Temperature sensors", ", ".join(temps) if temps else None, "verified",
                      "no sensors exposed to this guest" if virt else "no hwmon/thermal sensors found"))
    rapl = glob.glob("/sys/class/powercap/*rapl*/energy_uj")
    readable = [r for r in rapl if os.access(r, os.R_OK)]
    facts.append(fact("RAPL power counters", f"{len(readable)} domain(s) readable" if readable else None, "verified",
                      "RAPL is not exposed to guests" if virt else "powercap not readable"))
    sampler = None
    if power_file:
        try:
            sampler = json.loads(Path(power_file).read_text())
        except (OSError, ValueError):
            sampler = None
    if sampler and time.time() - sampler.get("ts", 0) < 30:
        facts.append(fact("Power draw (RAPL sampler)", f"{sampler.get('watts', 0):.0f} W package+DRAM", "verified",
                          "CPU energy counters only: excludes PSU losses, fans, disks and other components"))
    else:
        facts.append(fact("Power draw", None, "unavailable",
                          "no energy counters readable; use iDRAC/Redfish or enter a wall-meter reading per run"))
    return {"title": "Power & temperature", "facts": facts,
            "raw": {"has_power": bool(readable) or bool(sampler), "has_temp": bool(temps), "rapl_sampler": bool(sampler)}}


def with_gpu(inv, bin_dir, gpu_enabled=False):
    """Append the GPU section. It goes last: fingerprint() reads the earlier sections by position, and the GPU is
    deliberately not part of the configuration fingerprint (the driver is recorded with every GPU result instead)."""
    from . import gpu
    info = gpu.detect(bin_dir, gpu_enabled)
    inv["sections"].append(gpu.section(info, inv.get("virtualised") and not inv.get("container")))
    inv["summary"].update(gpu.summary(info))
    return inv


def collect(priv_file=None, scratch_dirs=None, power_file=None, bin_dir=None, gpu_enabled=False):
    """Full inventory. priv_file: JSON written by the root-only privileged inventory helper (DMI/DIMMs). bin_dir: the
    agent's native helpers. gpu_enabled: the local policy allows the gpu category; only then is the GPU helper run to
    list compute devices (display adapters are always identified, from the operating system's own tables)."""
    if sys.platform == "darwin":
        from . import darwin
        return with_gpu(darwin.collect(scratch_dirs), bin_dir, gpu_enabled)
    virt = detect_virt()
    container = detect_container()
    priv = None
    if priv_file:
        try:
            priv = json.loads(Path(priv_file).read_text())
        except (OSError, ValueError):
            priv = None
    secs = [system_section(virt, priv, container), cpu_section(virt, container), memory_section(virt, priv, container),
            storage_section(virt, scratch_dirs), telemetry_section(virt, power_file)]
    facts = host_facts()
    cpu_raw = secs[1]["raw"]
    L = lscpu_map()
    sockets, cps = L.get("Socket(s)"), L.get("Core(s) per socket")
    phys = int(sockets) * int(cps) if sockets and cps and sockets.isdigit() and cps.isdigit() else None
    summary = {"cpu": cpu_raw["model"], "threads": cpu_raw["logical"], "usable_cpus": facts["usable_cpus"],
               "physical_cores": phys if not virt or container else None, "vcpu_topology": phys if virt and not container else None,
               "sockets": int(sockets) if sockets and sockets.isdigit() else None,
               "ram_kib": secs[2]["raw"]["total_kib"], "numa_nodes": len(facts["numa"]) or None,
               "virt": virt or "bare metal", "container": container, "os": secs[0]["raw"]["os"], "kernel": secs[0]["raw"]["kernel"],
               "llc_bytes_total": facts["llc_bytes_total"]}
    return with_gpu({"collected_at": time.time(), "virtualised": bool(virt), "container": container, "sections": secs,
                     "summary": summary, "facts": facts, "fingerprint": fingerprint(secs, summary)}, bin_dir, gpu_enabled)


def fingerprint(secs, summary):
    """Configuration identity used for change history. Deliberately excludes volatile values (free space, load)."""
    sysraw, memraw = secs[0]["raw"], secs[2]["raw"]
    dimms = memraw.get("dimms")
    return {"cpu": summary.get("cpu"), "threads": summary.get("threads"), "sockets": summary.get("sockets"),
            "physical_cores": summary.get("physical_cores"), "vcpu_topology": summary.get("vcpu_topology"),
            "ram_gib": round((summary.get("ram_kib") or 0) / 1048576, 1), "numa_nodes": summary.get("numa_nodes"),
            "kernel": sysraw.get("kernel"), "os": sysraw.get("os"), "microcode": sysraw.get("microcode"),
            "bios": " ".join(x for x in ((sysraw.get("bios") or {}).get("vendor"), (sysraw.get("bios") or {}).get("version")) if x) or None,
            "governor": sysraw.get("governor"), "virt": summary.get("virt"),
            "dimms": None if dimms is None else sorted(f"{d.get('locator')}:{d.get('size_mb')}MB:{d.get('type')}:{d.get('configured_speed') or d.get('speed')}" for d in dimms),
            "disks": sorted(f"{d['name']}:{d['size'] // 10**9}GB:{d.get('model') or ''}" for d in secs[3]["raw"]["devices"])}


def load_sample():
    """Current host load for the pre-run gate and the run record. Linux: the load averages."""
    return {"loadavg": list(os.getloadavg())}


if os.name == "nt":       # Windows agent: same public functions, Win32 implementations (benchcore/winplat.py)
    from .winplat import collect, host_facts, load_sample, usable_cpus  # noqa: E402,F401,F811
