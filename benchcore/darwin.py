"""Unprivileged Apple Silicon inventory and local resource observations."""
import ctypes
import functools
import os
import platform
import plistlib
import re
import shutil
import struct
import sys
import time
from pathlib import Path

from .inventory import _run, fact, fingerprint


def sysctl_bytes(name):
    libc = ctypes.CDLL(None)
    data = ctypes.create_string_buffer(256)
    size = ctypes.c_size_t(len(data))
    if libc.sysctlbyname(name.encode(), data, ctypes.byref(size), None, 0) != 0:
        return None
    return data.raw[:size.value]


def _number(name):
    value = sysctl_bytes(name)
    return int.from_bytes(value, sys.byteorder) if value else None


def _string(name):
    value = sysctl_bytes(name)
    return value.rstrip(b"\x00").decode(errors="replace") if value else None


def native_arm64():
    return sys.platform == "darwin" and platform.machine() == "arm64" and _number("sysctl.proc_translated") != 1


def arm64_executable(path):
    """Inspect a thin or universal Mach-O binary without requiring Xcode on the target."""
    arm64 = 0x0100000c
    try:
        with open(path, "rb") as binary:
            head = binary.read(8)
            if len(head) != 8:
                return False
            if head[:4] == b"\xcf\xfa\xed\xfe":
                return struct.unpack_from("<I", head, 4)[0] == arm64
            if head[:4] in (b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"):
                stride = 20 if head[3] == 0xbe else 32
                count = struct.unpack_from(">I", head, 4)[0]
                for _ in range(min(count, 32)):
                    entry = binary.read(stride)
                    if len(entry) == stride and struct.unpack_from(">I", entry)[0] == arm64:
                        return True
    except OSError:
        pass
    return False


@functools.lru_cache(maxsize=1)
def topology():
    levels = []
    virtual = _number("kern.hv_vmm_present") == 1
    for n in range(min(_number("hw.nperflevels") or 0, 8)):
        key = f"hw.perflevel{n}"
        count = _number(f"{key}.physicalcpu")
        if not count:
            continue
        caches = {}
        for label, name in (("L1d", "l1dcache"), ("L1i", "l1icache"), ("L2", "l2cache")):
            size = _number(f"{key}.{name}size")
            sharing = 1 if label.startswith("L1") else _number(f"{key}.cpusperl2")
            if size and sharing:
                instances = (count + sharing - 1) // sharing
                caches[label] = {"size_bytes": size, "instances": instances, "total_bytes": size * instances}
        levels.append({"name": _string(f"{key}.name") or f"Level {n}", "physical_cores": count, "caches": caches})
    # L3 and the SoC system-level cache are not reliably reported. Do not count a shared cache twice.
    caches = {}
    for label in ("L1d", "L1i", "L2"):
        items = [level["caches"][label] for level in levels if label in level["caches"]]
        if items:
            caches[label] = {k: sum(i[k] for i in items) for k in ("instances", "total_bytes")}
    logical = _number("hw.logicalcpu") or os.cpu_count() or 1
    total = _number("hw.memsize")
    return {"platform": "macos", "arch": platform.machine(), "logical_cpus": logical, "usable_cpus": logical,
            "physical_cores": _number("hw.physicalcpu"), "cpu_model": _string("machdep.cpu.brand_string"),
            "model_identifier": _string("hw.model"), "numa": [], "cgroup": {}, "virt": "apple-vm" if virtual else None,
            "container": None, "core_types": levels, "caches": {k: v["total_bytes"] for k, v in caches.items()},
            "cache_detail": caches, "llc_bytes_total": (caches.get("L2") or {}).get("total_bytes"),
            "page_bytes": os.sysconf("SC_PAGE_SIZE"), "mem_total_kib": total // 1024 if total else None}


def memory_available_kib():
    """Estimate from the kernel's pressure query. This is distinct from the Linux MemAvailable metric."""
    total = topology().get("mem_total_kib")
    match = re.search(r"System-wide memory free percentage:\s+(\d+)%", _run(["/usr/bin/memory_pressure", "-Q"], timeout=3))
    if total and match and 0 <= int(match[1]) <= 100:
        return total * int(match[1]) // 100
    return None


def host_facts():
    return dict(topology(), mem_available_kib=memory_available_kib(),
                memory_pressure_level=_number("kern.memorystatus_vm_pressure_level"), loadavg=list(os.getloadavg()))


@functools.lru_cache(maxsize=1)
def machine_id():
    # Read the hardware UUID from a single class, then discard the registry output. The caller only sends a hash.
    out = _run(["/usr/sbin/ioreg", "-rd1", "-c", "IOPlatformExpertDevice"])
    m = re.search(r'"IOPlatformUUID"\s*=\s*"([0-9A-Fa-f-]{36})"', out)
    return m[1].lower() if m else None


def storage_facts(path):
    """Match the scratch directory's device to a mounted local filesystem, including APFS firmlinks."""
    dev = Path(path).stat().st_dev
    for line in _run(["/sbin/mount"]).splitlines():
        match = re.fullmatch(r"(.+) on (.+) \(([^,()]+)(?:, (.*))?\)", line)
        if not match:
            continue
        device, mount, fs, flags = match.groups()
        try:
            same = Path(mount).stat().st_dev == dev
        except OSError:
            continue
        if same:
            return {"device": device, "mount": mount, "fs": fs,
                    "local": device.startswith("/dev/disk") and "local" in (flags or "").split(", ")}
    return {}


def collect(scratch_dirs=None):
    facts = host_facts()
    src = "hypervisor" if facts["virt"] else "verified"
    version, kernel = platform.mac_ver()[0], platform.release()
    os_label = f"macOS {version}" if version else "macOS"
    model, total = facts["cpu_model"], facts["mem_total_kib"]
    physical, logical = facts["physical_cores"], facts["logical_cpus"]
    system = {"title": "System", "facts": [
        fact("Model identifier", facts["model_identifier"], src), fact("Operating system", os_label, "verified"),
        fact("OS build", _run(["/usr/bin/sw_vers", "-buildVersion"]).strip(), "verified"),
        fact("Kernel", kernel, "verified"), fact("Execution", "Native ARM64" if native_arm64() else None, "verified"),
    ], "raw": {"os": os_label, "kernel": kernel, "product": facts["model_identifier"], "virt": facts["virt"]}}
    cpu_facts = [fact("Vendor", "Apple", src), fact("Model", model, src), fact("Architecture", facts["arch"], "verified"),
                 fact("Physical cores", physical, src), fact("Logical threads", logical, src)]
    cpu_facts.extend(fact(f"{level['name']} cores", level["physical_cores"], src) for level in facts["core_types"])
    for name, size in facts["caches"].items():
        cpu_facts.append(fact(f"{name} total", f"{size / 1048576:g} MiB", src, "sysctl performance levels"))
    cpu_facts.append(fact("Benchmark thread placement", "macOS scheduler managed", "verified"))
    cpu = {"title": "CPU", "facts": cpu_facts,
           "raw": {"model": model, "logical": logical, "performance_levels": facts["core_types"]}}
    memory = {"title": "Memory", "facts": [
        fact("Unified memory" if not facts["virt"] else "Guest memory", f"{total / 1048576:g} GiB" if total else None, src),
        fact("Base VM page size", f"{facts['page_bytes'] // 1024} KiB", "verified"),
        fact("SoC system-level cache", None, "unavailable", "size is not exposed by the public CPU cache interface"),
    ], "raw": {"total_kib": total, "dimms": None, "unified": not bool(facts["virt"])}}
    storage = {"title": "Storage", "facts": [], "raw": {"devices": [], "scratch": []}}
    for name, path in (scratch_dirs or {}).items():
        try:
            usage = shutil.disk_usage(path)
            fs = storage_facts(path)
            storage["raw"]["scratch"].append(dict(fs, name=name, path=path, free_bytes=usage.free, total_bytes=usage.total))
            storage["facts"].append(fact(f"Scratch '{name}'", f"{fs.get('fs', 'unknown')}, {usage.free / 1e9:.1f} GB free", "verified"))
        except OSError as e:
            storage["facts"].append(fact(f"Scratch '{name}'", None, "unavailable", e.strerror))
    # diskutil may be unavailable to a background/non-interactive service. The scratch filesystem facts still apply.
    try:
        disk = plistlib.loads(_run(["/usr/sbin/diskutil", "info", "-plist", "/"], timeout=3).encode())
        if disk.get("DeviceIdentifier") and isinstance(disk.get("TotalSize"), int):
            storage["raw"]["devices"].append({"name": disk["DeviceIdentifier"], "size": disk["TotalSize"],
                                               "model": disk.get("MediaName")})
    except (plistlib.InvalidFileException, ValueError):
        pass
    telemetry = {"title": "Power & temperature", "facts": [fact("Whole-system power", None, "unavailable",
                 "enter a wall-meter reading per run")], "raw": {"has_temp": False, "has_power": False, "rapl_sampler": False}}
    sections = [system, cpu, memory, storage, telemetry]
    summary = {"platform": "macos", "architecture": facts["arch"], "cpu": model, "threads": logical,
               "physical_cores": physical, "usable_cpus": logical, "sockets": 1 if not facts["virt"] else None,
               "ram_kib": total, "unified_memory": not bool(facts["virt"]), "page_bytes": facts["page_bytes"],
               "numa_nodes": None, "virt": facts["virt"] or "bare metal", "os": os_label, "kernel": kernel,
               "model_identifier": facts["model_identifier"], "llc_bytes_total": facts["llc_bytes_total"]}
    for level in facts["core_types"]:
        name = level["name"].lower()
        if name in ("performance", "efficiency"):
            summary[f"{name}_cores"] = level["physical_cores"]
    return {"collected_at": time.time(), "virtualised": bool(facts["virt"]), "container": None,
            "sections": sections, "summary": summary, "facts": facts, "fingerprint": fingerprint(sections, summary)}
