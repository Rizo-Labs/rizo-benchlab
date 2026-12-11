"""Windows platform layer for the agent: host facts, inventory, load and memory, using only the standard library
(ctypes, winreg) plus one fixed-argument PowerShell query for slow inventory items.

The table parsers (parse_glpi, parse_smbios) are pure functions over the raw Win32 buffers so they are tested on Linux
against buffers captured read-only from a real machine (tests/fixtures/windows/). Everything that calls Win32 is only
reached when os.name == "nt".

Provenance follows inventory.py: verified | hypervisor | inferred | unavailable. Serial numbers and UUIDs from SMBIOS
are never returned (only whether a system serial is present), matching the Linux privileged helper.
"""
import json
import os
import platform
import shutil
import struct
import subprocess
import time

from .inventory import fact, fingerprint

# ------------------------------------------------------------------ GetLogicalProcessorInformationEx
REL_CORE, REL_NUMA, REL_CACHE, REL_PACKAGE, REL_GROUP = 0, 1, 2, 3, 4
CACHE_TYPES = {0: "", 1: "i", 2: "d", 3: "t"}       # unified, instruction, data, trace


def _cpus(mask, group):
    return [group * 64 + b for b in range(64) if mask >> b & 1]


def parse_glpi(buf):
    """SYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX records (RelationAll) -> topology dict.

    cores: list of logical-CPU lists (SMT siblings per core), packages: count, numa: [{id, cpus}], caches: per level
    ("L1d", "L1i", "L2", "L3") {size_bytes, instances, total_bytes, cpus_per_instance}. Unlike a WSL2/KVM guest, the
    root OS sees one cache record per physical instance, so instances are real (EPYC 7F52: 16 L3 instances)."""
    cores, numa, packages, caches, groups = [], [], 0, {}, 0
    off = 0
    while off + 8 <= len(buf):
        rel, size = struct.unpack_from("<II", buf, off)
        if size < 8 or off + size > len(buf):
            raise ValueError(f"corrupt GLPI record at {off}")
        if rel in (REL_CORE, REL_PACKAGE):
            gcount = struct.unpack_from("<H", buf, off + 30)[0]
            cpus = []
            for i in range(gcount):
                mask, grp = struct.unpack_from("<QH", buf, off + 32 + 16 * i)
                cpus += _cpus(mask, grp)
            if rel == REL_CORE:
                cores.append(sorted(cpus))
            else:
                packages += 1
        elif rel == REL_NUMA:
            node = struct.unpack_from("<I", buf, off + 8)[0]
            gcount = struct.unpack_from("<H", buf, off + 30)[0] or 1
            cpus = []
            for i in range(gcount):
                mask, grp = struct.unpack_from("<QH", buf, off + 32 + 16 * i)
                cpus += _cpus(mask, grp)
            numa.append({"id": node, "cpus": sorted(cpus)})
        elif rel == REL_CACHE:
            level, _assoc, _line, csize, ctype = struct.unpack_from("<BBHII", buf, off + 8)
            gcount = struct.unpack_from("<H", buf, off + 38)[0] or 1
            cpus = []
            for i in range(gcount):
                mask, grp = struct.unpack_from("<QH", buf, off + 40 + 16 * i)
                cpus += _cpus(mask, grp)
            if CACHE_TYPES.get(ctype) != "t":
                key = f"L{level}{CACHE_TYPES.get(ctype, '')}" if level == 1 else f"L{level}"
                c = caches.setdefault(key, {"size_bytes": csize, "instances": 0, "total_bytes": 0, "cpus_per_instance": len(cpus)})
                c["instances"] += 1
                c["total_bytes"] += csize
        elif rel == REL_GROUP:
            groups = struct.unpack_from("<H", buf, off + 10)[0]      # ActiveGroupCount
        off += size
    cores.sort()
    return {"logical": sum(len(c) for c in cores), "cores": cores, "physical_cores": len(cores), "packages": packages,
            "numa": sorted(numa, key=lambda n: n["id"]), "caches": caches, "groups": groups or 1,
            "smt": any(len(c) > 1 for c in cores)}


# ------------------------------------------------------------------ SMBIOS (GetSystemFirmwareTable 'RSMB')
MEM_TYPES = {0x12: "DDR", 0x13: "DDR2", 0x18: "DDR3", 0x1A: "DDR4", 0x1B: "LPDDR", 0x1C: "LPDDR2", 0x1D: "LPDDR3",
             0x1E: "LPDDR4", 0x20: "HBM", 0x21: "HBM2", 0x22: "DDR5", 0x23: "LPDDR5"}
FORM_FACTORS = {0x09: "DIMM", 0x0D: "SODIMM", 0x0F: "FB-DIMM", 0x10: "Die"}
SERIAL_FIELDS = {1: (0x07,), 2: (0x07,), 3: (0x07, 0x08), 4: (0x20, 0x21), 17: (0x18, 0x19)}   # string offsets never exported


def smbios_structures(raw):
    """Yield (type, formatted_bytes, strings) from a RawSMBIOSData buffer (8-byte header, then the table)."""
    if len(raw) < 8:
        return
    length = struct.unpack_from("<I", raw, 4)[0]
    data = raw[8:8 + length]
    off = 0
    while off + 4 <= len(data):
        stype, slen = data[off], data[off + 1]
        if slen < 4 or off + slen > len(data):
            break
        fmt = data[off:off + slen]
        end = data.find(b"\0\0", off + slen)
        if end < 0:
            break
        strs = [s.decode("latin-1").strip() for s in data[off + slen:end].split(b"\0")] if end > off + slen else []
        yield stype, fmt, strs
        off = end + 2
        if stype == 127:
            break


def _s(fmt, strs, at):
    if at >= len(fmt) or fmt[at] == 0 or fmt[at] > len(strs):
        return None
    v = strs[fmt[at] - 1]
    return v if v and v not in ("Not Specified", "Unknown", "To Be Filled By O.E.M.", "Default string") else None


def _w(fmt, at):
    return struct.unpack_from("<H", fmt, at)[0] if at + 2 <= len(fmt) else None


def _d(fmt, at):
    return struct.unpack_from("<I", fmt, at)[0] if at + 4 <= len(fmt) else None


def parse_smbios(raw):
    """-> {"bios", "system", "board", "processors", "dimms"} in the same shape as rizobench_agent.privileged on Linux
    (dmidecode), without serial numbers or UUIDs."""
    out = {"bios": {}, "system": {}, "board": {}, "processors": [], "dimms": [], "smbios_version": None}
    if len(raw) >= 4:
        out["smbios_version"] = f"{raw[1]}.{raw[2]}"
    for t, f, s in smbios_structures(raw):
        if t == 0:
            out["bios"] = {"vendor": _s(f, s, 0x04), "version": _s(f, s, 0x05), "release_date": _s(f, s, 0x08)}
        elif t == 1:
            serial = _s(f, s, 0x07)
            out["system"] = {"manufacturer": _s(f, s, 0x04), "product": _s(f, s, 0x05),
                             "serial_present": bool(serial) and serial not in ("0", "System Serial Number")}
        elif t == 2:
            out["board"] = {"manufacturer": _s(f, s, 0x04), "product": _s(f, s, 0x05), "version": _s(f, s, 0x06)}
        elif t == 4:
            status = f[0x18] if len(f) > 0x18 else 0
            cores = f[0x23] if len(f) > 0x23 else None
            if cores == 0xFF and _w(f, 0x2A):
                cores = _w(f, 0x2A)
            threads = f[0x25] if len(f) > 0x25 else None
            if threads == 0xFF and _w(f, 0x2E):
                threads = _w(f, 0x2E)
            if status & 0x40 or cores:
                out["processors"].append({"socket": _s(f, s, 0x04), "version": _s(f, s, 0x10), "cores": cores, "threads": threads,
                                          "max_speed": f"{_w(f, 0x14)} MHz" if _w(f, 0x14) else None,
                                          "current_speed": f"{_w(f, 0x16)} MHz" if _w(f, 0x16) else None,
                                          "populated": bool(status & 0x40)})
        elif t == 17:
            size = _w(f, 0x0C)
            if size in (None, 0xFFFF):
                mb = 0
            elif size == 0x7FFF:
                mb = (_d(f, 0x1C) or 0) & 0x7FFFFFFF
            elif size & 0x8000:
                mb = (size & 0x7FFF) // 1024
            else:
                mb = size
            speed = _w(f, 0x15)
            if speed == 0xFFFF:
                speed = _d(f, 0x54)
            cspeed = _w(f, 0x20)
            if cspeed == 0xFFFF:
                cspeed = _d(f, 0x58)
            rank = (f[0x1B] & 0x0F) if len(f) > 0x1B else 0
            out["dimms"].append({
                "locator": _s(f, s, 0x10), "bank": _s(f, s, 0x11), "size_mb": mb,
                "type": MEM_TYPES.get(f[0x12]) if len(f) > 0x12 else None,
                "speed": f"{speed} MT/s" if mb and speed else None,
                "configured_speed": f"{cspeed} MT/s" if mb and cspeed else None,
                "rank": str(rank) if mb and rank else None,
                "manufacturer": _s(f, s, 0x17) if mb else None,
                "part_number": _s(f, s, 0x1A) if mb else None,
                "form_factor": FORM_FACTORS.get(f[0x0E]) if len(f) > 0x0E else None})
    return out


def redact_smbios(raw):
    """Copy of a RawSMBIOSData buffer with serial numbers, asset tags and the system UUID blanked (for test fixtures).
    Vendors repeat serials in other fields (Supermicro: system SKU/family, board asset tag, chassis version/SKU), so any
    string whose value equals a serial or asset tag is blanked wherever it appears."""
    secrets = set()
    for t, f, strs in smbios_structures(raw):
        for at in SERIAL_FIELDS.get(t, ()):
            if at < len(f) and 0 < f[at] <= len(strs) and len(strs[f[at] - 1]) > 2:
                secrets.add(strs[f[at] - 1].encode("latin-1"))
    b = bytearray(raw)
    length = struct.unpack_from("<I", b, 4)[0]
    base, off = 8, 0
    data_end = 8 + length
    while base + off + 4 <= data_end:
        p = base + off
        stype, slen = b[p], b[p + 1]
        if slen < 4:
            break
        if stype == 1 and slen >= 0x18:
            b[p + 0x08:p + 0x18] = bytes(16)                     # UUID
        strings_at = p + slen
        end = b.find(b"\0\0", strings_at)
        strs, q = [], strings_at
        while q < end + 1:
            z = b.find(b"\0", q)
            strs.append((q, z))
            q = z + 1
        for at in SERIAL_FIELDS.get(stype, ()):
            if at < slen and 0 < b[p + at] <= len(strs):
                s0, s1 = strs[b[p + at] - 1]
                b[s0:s1] = b"X" * (s1 - s0)
        for s0, s1 in strs:
            if bytes(b[s0:s1]).strip() in secrets:
                b[s0:s1] = b"X" * (s1 - s0)
        off = end + 2 - base
        if stype == 127:
            break
    return bytes(b)


# ------------------------------------------------------------------ live Win32 (os.name == "nt" only)
def _k32():
    import ctypes
    return ctypes.WinDLL("kernel32", use_last_error=True)


def glpi_raw():
    import ctypes
    k = _k32()
    n = ctypes.c_uint32(0)
    k.GetLogicalProcessorInformationEx(0xFFFF, None, ctypes.byref(n))
    buf = ctypes.create_string_buffer(n.value)
    if not k.GetLogicalProcessorInformationEx(0xFFFF, buf, ctypes.byref(n)):
        raise OSError(ctypes.get_last_error(), "GetLogicalProcessorInformationEx failed")
    return buf.raw[:n.value]


def rsmb_raw():
    import ctypes
    k = _k32()
    sig = 0x52534D42                                   # 'RSMB'
    n = k.GetSystemFirmwareTable(sig, 0, None, 0)
    if not n:
        return b""
    buf = ctypes.create_string_buffer(n)
    got = k.GetSystemFirmwareTable(sig, 0, buf, n)
    return buf.raw[:got]


def memory_status():
    import ctypes

    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_uint32), ("dwMemoryLoad", ctypes.c_uint32), ("ullTotalPhys", ctypes.c_uint64),
                    ("ullAvailPhys", ctypes.c_uint64), ("ullTotalPageFile", ctypes.c_uint64), ("ullAvailPageFile", ctypes.c_uint64),
                    ("ullTotalVirtual", ctypes.c_uint64), ("ullAvailVirtual", ctypes.c_uint64), ("ullAvailExtendedVirtual", ctypes.c_uint64)]
    m = MEMORYSTATUSEX()
    m.dwLength = ctypes.sizeof(m)
    if not _k32().GlobalMemoryStatusEx(ctypes.byref(m)):
        return {}
    return {"total_kib": m.ullTotalPhys // 1024, "available_kib": m.ullAvailPhys // 1024,
            "commit_total_kib": m.ullTotalPageFile // 1024}


def _system_times():
    import ctypes
    idle, kern, user = (ctypes.c_uint64(), ctypes.c_uint64(), ctypes.c_uint64())
    _k32().GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user))
    return idle.value, kern.value, user.value      # kernel time includes idle time


def cpu_busy_pct(interval=1.0):
    """Whole-machine CPU busy percentage over `interval` seconds (Windows has no load average)."""
    i0, k0, u0 = _system_times()
    time.sleep(interval)
    i1, k1, u1 = _system_times()
    total = (k1 - k0) + (u1 - u0)
    return round(100.0 * (total - (i1 - i0)) / total, 1) if total > 0 else 0.0


def machine_guid():
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography", 0,
                            winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as k:
            return winreg.QueryValueEx(k, "MachineGuid")[0]
    except OSError:
        return None


def os_info():
    import winreg
    d = {}
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion") as k:
            for name in ("ProductName", "DisplayVersion", "CurrentBuild", "UBR", "EditionID", "InstallationType"):
                try:
                    d[name] = winreg.QueryValueEx(k, name)[0]
                except OSError:
                    pass
    except OSError:
        pass
    build = int(d.get("CurrentBuild") or 0)
    name = d.get("ProductName") or "Windows"
    if build >= 22000 and name.startswith("Windows 10"):     # the registry still says "Windows 10" on Windows 11
        name = "Windows 11" + name[len("Windows 10"):]
    pretty = f"{name} {d.get('DisplayVersion', '')}".strip() + (f" (build {build}.{d.get('UBR', 0)})" if build else "")
    return {"pretty": pretty, "build": build, "kernel": f"NT {platform.version()}", "installation": d.get("InstallationType")}


PS_QUERY = r"""$ErrorActionPreference='SilentlyContinue'
$cs = Get-CimInstance Win32_ComputerSystem
$dg = Get-CimInstance -ClassName Win32_DeviceGuard -Namespace root\Microsoft\Windows\DeviceGuard
$mp = Get-MpComputerStatus
$disks = @(Get-PhysicalDisk | ForEach-Object { @{name=$_.FriendlyName; size=[int64]$_.Size; media="$($_.MediaType)"; bus="$($_.BusType)"} })
$vols = @(Get-Volume | Where-Object DriveLetter | ForEach-Object { @{letter="$($_.DriveLetter)"; fs="$($_.FileSystem)"; size=[int64]$_.Size; free=[int64]$_.SizeRemaining; type="$($_.DriveType)"} })
$plan = (powercfg /getactivescheme) -replace '^.*\((.*)\).*$','$1'
@{hypervisor_present=[bool]$cs.HypervisorPresent; model="$($cs.Model)"; manufacturer="$($cs.Manufacturer)";
  vbs_status=[int]$dg.VirtualizationBasedSecurityStatus; defender_rtp=[bool]$mp.RealTimeProtectionEnabled;
  power_plan="$plan"; disks=$disks; volumes=$vols} | ConvertTo-Json -Depth 4 -Compress"""


def ps_inventory():
    """Slow, fixed inventory items through PowerShell (fixed script, no user input). {} if PowerShell fails."""
    root = os.environ.get("SystemRoot", r"C:\Windows")
    exe = os.path.join(root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    try:
        r = subprocess.run([exe, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", PS_QUERY], capture_output=True,
                           text=True, timeout=60, creationflags=0x08000000)          # CREATE_NO_WINDOW
        return json.loads(r.stdout.strip() or "{}")
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}


VM_VENDORS = ("qemu", "vmware", "virtualbox", "xen", "kvm", "bochs", "parallels")


def classify_virt(system, ps):
    """None (bare metal), "root partition" (Windows running on Hyper-V as the host: WSL2, VBS, Hyper-V role; the
    topology Windows sees is the physical one) or a guest name (topology not trusted)."""
    vendor = f"{(system or {}).get('manufacturer') or ''} {(system or {}).get('product') or ''} {ps.get('model') or ''}".lower()
    if "virtual machine" in vendor and "microsoft" in vendor:
        return "hyper-v guest"
    for v in VM_VENDORS:
        if v in vendor:
            return f"{v} guest"
    return "root partition" if ps.get("hypervisor_present") else None


TRUSTED_VIRT = (None, "", "bare metal", "root partition")


# ------------------------------------------------------------------ facts and inventory in the Linux shapes
_cache = {"topo": None, "smbios": None}


def topology():
    if _cache["topo"] is None:
        _cache["topo"] = parse_glpi(glpi_raw())
    return _cache["topo"]


def smbios():
    if _cache["smbios"] is None:
        try:
            _cache["smbios"] = parse_smbios(rsmb_raw())
        except (OSError, ValueError, struct.error):
            _cache["smbios"] = {"bios": {}, "system": {}, "board": {}, "processors": [], "dimms": []}
    return _cache["smbios"]


def _cpu_model():
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
            return winreg.QueryValueEx(k, "ProcessorNameString")[0].strip()
    except OSError:
        return platform.processor() or None


def usable_cpus():
    import ctypes
    proc, sysm = ctypes.c_size_t(), ctypes.c_size_t()
    if _k32().GetProcessAffinityMask(_k32().GetCurrentProcess(), ctypes.byref(proc), ctypes.byref(sysm)):
        return bin(proc.value).count("1")
    return os.cpu_count() or 1


def host_facts(ps=None):
    t, sm, mem = topology(), smbios(), memory_status()
    caches = {k: v["total_bytes"] for k, v in t["caches"].items()}
    llc = next((caches[l] for l in ("L4", "L3", "L2") if l in caches), None)
    virt = classify_virt(sm.get("system"), ps if ps is not None else {"hypervisor_present": _hv_cached()})
    return {"logical_cpus": t["logical"] or os.cpu_count() or 1, "usable_cpus": usable_cpus(), "numa": t["numa"],
            "caches": caches, "llc_bytes_total": llc,
            "cache_detail": {k: {kk: v[kk] for kk in ("size_bytes", "instances", "total_bytes")} for k, v in t["caches"].items()},
            "cpu_model": _cpu_model(), "physical_cores": t["physical_cores"], "mem_total_kib": mem.get("total_kib"),
            "mem_available_kib": mem.get("available_kib"), "virt": virt, "container": None, "cgroup": {},
            "platform": "windows", "processor_groups": t["groups"]}


def load_sample(interval=1.0):
    """Windows has no load average: report CPU busy % over a short window instead (policy gate: max_cpu_busy_pct)."""
    return {"loadavg": None, "cpu_busy_pct": cpu_busy_pct(interval)}


_hv = {"v": None, "at": 0}


def _hv_cached():
    """Hypervisor-present flag, refreshed at most hourly (it only changes across reboots)."""
    if _hv["v"] is None or time.time() - _hv["at"] > 3600:
        _hv["v"], _hv["at"] = bool(ps_inventory().get("hypervisor_present")), time.time()
    return _hv["v"]


def collect(priv_file=None, scratch_dirs=None, power_file=None, bin_dir=None, gpu_enabled=False):
    """Full inventory in the same structure as inventory.collect on Linux. No privileged helper is needed: SMBIOS is
    readable by the service account through GetSystemFirmwareTable."""
    ps = ps_inventory()
    _hv["v"], _hv["at"] = bool(ps.get("hypervisor_present")), time.time()
    t, sm, osi, mem = topology(), smbios(), os_info(), memory_status()
    facts_ = host_facts(ps)
    virt = facts_["virt"]
    src = "hypervisor" if virt and virt != "root partition" else "verified"
    sys_facts = [fact("Hostname", platform.node(), "verified"), fact("Operating system", osi["pretty"], "verified"),
                 fact("Kernel", osi["kernel"], "verified"),
                 fact("Virtualisation", {None: "none (bare metal)", "root partition":
                                         "Hyper-V root partition (WSL2/VBS/Hyper-V active; topology is physical)"}.get(virt, virt),
                      "verified", "SMBIOS system vendor and Win32_ComputerSystem.HypervisorPresent"),
                 fact("Virtualization-based security", {0: "off", 1: "configured, not running", 2: "running"}.get(ps.get("vbs_status")),
                      "verified"),
                 fact("Platform vendor (SMBIOS)", sm["system"].get("manufacturer"), src),
                 fact("Platform product (SMBIOS)", sm["system"].get("product"), src),
                 fact("Board", " ".join(x for x in (sm["board"].get("manufacturer"), sm["board"].get("product")) if x) or None, src),
                 fact("BIOS", " ".join(x for x in (sm["bios"].get("vendor"), sm["bios"].get("version"), sm["bios"].get("release_date")) if x) or None, src),
                 fact("Power plan", ps.get("power_plan"), "verified", "read only; BenchLab never changes it"),
                 fact("Real-time antivirus", None if "defender_rtp" not in ps else ("on" if ps["defender_rtp"] else "off"), "verified",
                      "Microsoft Defender real-time protection can scan benchmark scratch files")]
    if sm["system"].get("serial_present") is not None:
        sys_facts.append(fact("System serial number", "recorded locally only" if sm["system"]["serial_present"] else None, "verified",
                              "serial numbers are never sent to the central server"))
    system = {"title": "System", "facts": sys_facts,
              "raw": {"virt": virt, "container": None, "os": osi["pretty"], "kernel": osi["kernel"], "microcode": None,
                      "governor": ps.get("power_plan"), "bios": sm["bios"], "product": sm["system"].get("product"),
                      "vendor": sm["system"].get("manufacturer"), "platform": "windows", "defender_rtp": ps.get("defender_rtp"),
                      "vbs_status": ps.get("vbs_status")}}
    model = facts_["cpu_model"]
    cpu_facts = [fact("Model", model, "verified"), fact("Sockets", str(t["packages"]) if t["packages"] else None, "verified"),
                 fact("Physical cores", str(t["physical_cores"]), "verified", "GetLogicalProcessorInformationEx"),
                 fact("Logical CPUs", str(t["logical"]), "verified"), fact("SMT", "on" if t["smt"] else "off", "verified"),
                 fact("CPUs usable here", str(facts_["usable_cpus"]), "verified", "process affinity mask of the agent"),
                 fact("Processor groups", str(t["groups"]), "verified")]
    for k in ("L1d", "L1i", "L2", "L3"):
        c = t["caches"].get(k)
        if c:
            cpu_facts.append(fact(k, f"{c['total_bytes'] // 1024} KiB ({c['instances']} instance{'s' if c['instances'] != 1 else ''} of "
                                     f"{c['size_bytes'] // 1024} KiB, {c['cpus_per_instance']} logical CPU(s) each)", "verified"))
    if sm["processors"]:
        p0 = sm["processors"][0]
        cpu_facts.append(fact("Max / current speed (SMBIOS)", " / ".join(x for x in (p0.get("max_speed"), p0.get("current_speed")) if x) or None, "verified"))
    cpu = {"title": "CPU", "facts": cpu_facts, "raw": {"logical": t["logical"], "model": model, "flags_count": 0}}
    dimms = sm["dimms"]
    populated = [d for d in dimms if d.get("size_mb")]
    mem_facts = [fact("Installed (visible) RAM", f"{(mem.get('total_kib') or 0) / 1048576:.1f} GiB" if mem.get("total_kib") else None, "verified"),
                 fact("NUMA nodes", str(len(t["numa"])) if t["numa"] else None, "verified")]
    raw_mem = {"total_kib": mem.get("total_kib"), "dimms": None}
    if virt and virt != "root partition":
        mem_facts.append(fact("DIMM slots / speed / type", None, "unavailable", "DIMM topology is not visible from inside a virtual machine"))
    elif dimms:
        speeds = sorted({d.get("configured_speed") or d.get("speed") for d in populated if (d.get("configured_speed") or d.get("speed"))})
        types = sorted({d.get("type") for d in populated if d.get("type")})
        parts = sorted({d.get("part_number") for d in populated if d.get("part_number")})
        mem_facts += [fact("DIMM slots populated", f"{len(populated)} of {len(dimms)}", "verified", "SMBIOS type 17"),
                      fact("DIMM type / configured speed", " / ".join(filter(None, [", ".join(types), ", ".join(speeds)])) or None, "verified"),
                      fact("DIMM sizes", ", ".join(sorted({f"{d['size_mb'] // 1024} GiB" for d in populated})) or None, "verified"),
                      fact("DIMM part numbers", ", ".join(parts) or None, "verified"),
                      fact("Rated speed", ", ".join(sorted({d['speed'] for d in populated if d.get('speed')})) or None, "verified")]
        raw_mem["dimms"] = populated
        raw_mem["dimm_slots"] = len(dimms)
    else:
        mem_facts.append(fact("DIMM slots / speed / type", None, "unavailable", "SMBIOS table not readable"))
    memory = {"title": "Memory", "facts": mem_facts, "raw": raw_mem}
    st_facts, devs = [], []
    for d in ps.get("disks") or []:
        st_facts.append(fact(d.get("name") or "disk", f"{(d.get('size') or 0) / 1e9:.0f} GB, {d.get('media') or 'unknown'} ({d.get('bus') or '?'})", src))
        devs.append({"name": d.get("name") or "disk", "size": int(d.get("size") or 0), "rota": d.get("media"), "model": d.get("name")})
    for v in ps.get("volumes") or []:
        st_facts.append(fact(f"Volume {v.get('letter')}:", f"{v.get('fs')}, {(v.get('size') or 0) / 1e9:.0f} GB total, "
                                                       f"{(v.get('free') or 0) / 1e9:.0f} GB free", "verified"))
    scratch = []
    for name, path in (scratch_dirs or {}).items():
        try:
            u = shutil.disk_usage(path)
            fs = volume_fs(path)
            scratch.append({"name": name, "path": path, "free_bytes": u.free, "total_bytes": u.total, "fs": fs})
            st_facts.append(fact(f"Scratch '{name}'", f"{path} ({fs}), {u.free / 1e9:.0f} GB free of {u.total / 1e9:.0f} GB", "verified",
                                 "benchmark files are created and removed here only"))
        except OSError as e:
            scratch.append({"name": name, "path": path, "error": str(e)})
            st_facts.append(fact(f"Scratch '{name}'", None, "unavailable", f"{path}: {e.strerror}"))
    storage = {"title": "Storage", "facts": st_facts, "raw": {"devices": devs, "scratch": scratch}}
    telemetry = {"title": "Power & temperature",
                 "facts": [fact("CPU package power", None, "unavailable", "Windows exposes no RAPL counters without a kernel driver"),
                           fact("Temperatures", None, "unavailable", "not exposed through a stable user-mode API")],
                 "raw": {"has_power": False, "has_temp": False, "rapl_sampler": False}}
    secs = [system, cpu, memory, storage, telemetry]
    summary = {"cpu": model, "threads": t["logical"], "usable_cpus": facts_["usable_cpus"],
               "physical_cores": t["physical_cores"] if virt in TRUSTED_VIRT else None,
               "vcpu_topology": None if virt in TRUSTED_VIRT else t["physical_cores"],
               "sockets": t["packages"] or None, "ram_kib": mem.get("total_kib"), "numa_nodes": len(t["numa"]) or None,
               "virt": virt or "bare metal", "container": None, "os": osi["pretty"], "kernel": osi["kernel"],
               "llc_bytes_total": facts_["llc_bytes_total"], "platform": "windows"}
    from .inventory import with_gpu
    return with_gpu({"collected_at": time.time(), "virtualised": bool(virt) and virt != "root partition", "container": None,
                     "sections": secs, "summary": summary, "facts": facts_, "fingerprint": fingerprint(secs, summary)}, bin_dir, gpu_enabled)


# ------------------------------------------------------------------ volumes (scratch guard)
DRIVE_TYPES = {0: "unknown", 1: "no root", 2: "removable", 3: "fixed", 4: "remote", 5: "cdrom", 6: "ramdisk"}


def volume_root(path):
    drive, _ = os.path.splitdrive(os.path.abspath(path))
    return drive + "\\"


def drive_type(path):
    return DRIVE_TYPES.get(_k32().GetDriveTypeW(volume_root(path)), "unknown")


def volume_fs(path):
    import ctypes
    name = ctypes.create_unicode_buffer(64)
    if _k32().GetVolumeInformationW(volume_root(path), None, 0, None, None, None, name, 64):
        return name.value
    return "unknown"
