"""GPU identification for the inventory: which display adapters the machine has, which driver each uses, and which
devices the native compute helper (gpubench, OpenCL) can reach from this process.

Read only. Nothing is installed, loaded or configured. Two views are kept apart because they answer different questions:

* adapters: what the operating system enumerates (PCI/DRM on Linux, the display class in the Windows registry,
  system_profiler on macOS). An adapter is classed as a hardware GPU, a virtual display adapter (QEMU, virtio, Hyper-V,
  VMware) or a server management controller (Matrox, ASPEED); only the first can be benchmarked.
* compute devices: what `gpubench list` reports from this process, i.e. after the service sandbox and the installed
  OpenCL runtimes. The position in that list is the device index a run selects with `gpu_device`.
"""
import glob
import json
import os
import re
import subprocess
import sys
from pathlib import Path

VENDORS = {0x8086: "Intel", 0x10de: "NVIDIA", 0x1002: "AMD", 0x1022: "AMD", 0x106b: "Apple", 0x102b: "Matrox", 0x1a03: "ASPEED",
           0x1234: "QEMU", 0x1af4: "virtio", 0x1b36: "QXL", 0x15ad: "VMware", 0x1414: "Microsoft Hyper-V", 0x80ee: "VirtualBox"}
VIRTUAL_VENDORS = {0x1234, 0x1af4, 0x1b36, 0x15ad, 0x1414, 0x80ee}
BMC_VENDORS = {0x102b, 0x1a03}
VIRTUAL_DRIVERS = {"bochs", "bochs-drm", "virtio-pci", "virtio_gpu", "qxl", "vmwgfx", "simpledrm", "cirrus", "hyperv_drm", "vboxvideo"}
# Renderer and device names that mean the work runs on the CPU. Shared with the browser benchmark's server-side check.
SOFTWARE_RENDERERS = ("llvmpipe", "softpipe", "swiftshader", "swrast", "software", "basic render", "pocl", "lavapipe", "warp")
KIND_LABEL = {"gpu": "hardware GPU", "virtual": "virtual display adapter (no hardware acceleration)",
              "bmc": "server management display controller (no 3D acceleration)"}


def is_software_renderer(*names):
    text = " ".join(n for n in names if isinstance(n, str)).lower()
    return next((s for s in SOFTWARE_RENDERERS if s in text), None)


def classify(vendor_id, driver=""):
    if vendor_id in VIRTUAL_VENDORS or (driver or "").lower() in VIRTUAL_DRIVERS:
        return "virtual"
    if vendor_id in BMC_VENDORS:
        return "bmc"
    return "gpu"


def _read(path):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return None


def _run(argv, timeout=10, env=None):
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
                              env=env or {"LC_ALL": "C", "PATH": "/usr/sbin:/usr/bin:/sbin:/bin"}).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _hex(text):
    try:
        return int(text, 16)
    except (TypeError, ValueError):
        return None


def parse_lspci_mm(text):
    """{slot: (vendor name, device name)} from `lspci -mm`: fields are quoted, the first two are slot and class."""
    out = {}
    for line in text.splitlines():
        parts = re.findall(r'"([^"]*)"', line)
        slot = line.split(" ", 1)[0]
        if len(parts) >= 3 and slot:
            out[slot] = (parts[1], parts[2])
    return out


def linux_adapters(sys_root="/sys", lspci_text=None):
    names = parse_lspci_mm(_run(["lspci", "-mm"]) if lspci_text is None else lspci_text)
    out = []
    for card in sorted(glob.glob(f"{sys_root}/class/drm/card[0-9]*"), key=lambda p: int(re.sub(r"\D", "", os.path.basename(p)) or 0)):
        if not re.fullmatch(r"card\d+", os.path.basename(card)):
            continue                                        # connectors (card0-HDMI-A-1) are not adapters
        dev = os.path.realpath(card + "/device")
        vid, did = _hex(_read(dev + "/vendor")), _hex(_read(dev + "/device"))
        try:
            driver = os.path.basename(os.readlink(dev + "/driver"))
        except OSError:
            driver = None
        slot = os.path.basename(dev)
        lv, ln = names.get(slot) or names.get(slot.split(":", 1)[-1]) or (None, None)
        vendor = VENDORS.get(vid) or lv or (f"vendor {vid:04x}" if vid is not None else None)
        name = ln or (f"{vendor} device {did:04x}" if did is not None else driver or "display adapter")
        if vendor and ln and not ln.lower().startswith(vendor.lower()):
            name = f"{vendor} {ln}"
        version = _read(f"{sys_root}/module/{driver}/version") if driver else None
        nodes = [os.path.basename(n) for n in glob.glob(dev + "/drm/renderD*")]
        node = f"/dev/dri/{nodes[0]}" if nodes else None
        out.append({"name": name, "vendor": vendor, "vendor_id": vid, "device_id": did, "driver": driver,
                    "driver_version": version or (f"in-kernel ({os.uname().release})" if driver else None),
                    "kind": classify(vid, driver), "memory_bytes": int(v) if (v := _read(dev + "/mem_info_vram_total")) and v.isdigit() else None,
                    "slot": slot if vid is not None else None, "render_node": node,
                    "render_access": bool(node and os.access(node, os.R_OK | os.W_OK))})
    return out


def macos_adapters(profiler_json=None):
    text = _run(["/usr/sbin/system_profiler", "SPDisplaysDataType", "-json"], timeout=15) if profiler_json is None else profiler_json
    try:
        items = json.loads(text or "{}").get("SPDisplaysDataType") or []
    except ValueError:
        items = []
    out = []
    for it in items:
        name = it.get("sppci_model") or it.get("_name")
        if not name:
            continue
        vendor = re.sub(r"^sppci_vendor_|\s*\(0x[0-9a-fA-F]+\)$", "", it.get("spdisplays_vendor") or "") or None
        vid = _hex((re.search(r"0x([0-9a-fA-F]+)", it.get("spdisplays_vendor") or "") or [None, None])[1])
        if vendor and vendor.lower() == "apple":
            vid = 0x106b
        metal = (it.get("spdisplays_mtlgpufamilysupport") or "").replace("spdisplays_", "") or None
        cores = it.get("sppci_cores")
        out.append({"name": name, "vendor": vendor, "vendor_id": vid, "device_id": _hex(it.get("spdisplays_device-id")),
                    "driver": "macOS graphics driver" + (f" ({metal})" if metal else ""), "driver_version": None,
                    "kind": classify(vid), "memory_bytes": None, "cores": int(cores) if str(cores or "").isdigit() else None,
                    "bus": (it.get("sppci_bus") or "").replace("spdisplays_", "") or None})
    return out


WIN_DISPLAY_CLASS = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"


def windows_adapter(values):
    """One adapter record from the values of a display-class registry key, or None for a key that is not an adapter."""
    name = values.get("DriverDesc")
    if not isinstance(name, str) or not name:
        return None
    ids = str(values.get("MatchingDeviceId") or "")
    vid = _hex((re.search(r"ven_([0-9a-f]{4})", ids, re.I) or [None, None])[1])
    did = _hex((re.search(r"dev_([0-9a-f]{4})", ids, re.I) or [None, None])[1])
    mem = values.get("HardwareInformation.qwMemorySize")
    if not isinstance(mem, int):
        raw = values.get("HardwareInformation.MemorySize")
        mem = raw if isinstance(raw, int) else int.from_bytes(raw[:8], "little") if isinstance(raw, (bytes, bytearray)) and raw else None
    kind = "virtual" if is_software_renderer(name) or "remote display" in name.lower() else classify(vid)
    return {"name": name, "vendor": VENDORS.get(vid) or values.get("ProviderName"), "vendor_id": vid, "device_id": did,
            "driver": values.get("ProviderName"), "driver_version": values.get("DriverVersion"),
            "driver_date": values.get("DriverDate"), "kind": kind, "memory_bytes": mem or None}


def windows_adapters():
    import winreg
    out = []
    try:
        root = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, WIN_DISPLAY_CLASS)
    except OSError:
        return out
    with root:
        for i in range(64):
            try:
                sub = winreg.EnumKey(root, i)
            except OSError:
                break
            if not re.fullmatch(r"\d{4}", sub):
                continue
            try:
                with winreg.OpenKey(root, sub) as k:
                    values = {}
                    for j in range(256):
                        try:
                            n, v, _ = winreg.EnumValue(k, j)
                        except OSError:
                            break
                        values[n] = v
            except OSError:
                continue
            a = windows_adapter(values)
            if a:
                out.append(a)
    return out


def adapters():
    try:
        if os.name == "nt":
            return windows_adapters()
        if sys.platform == "darwin":
            return macos_adapters()
        return linux_adapters()
    except Exception:              # identification must never stop an inventory
        return []


NOT_ENABLED = "GPU tests are not enabled in this host's policy (allowed_categories), so no OpenCL runtime was loaded"


def compute_devices(bin_dir, enabled=True):
    """What the native helper can reach from this process: {"status": ok|unavailable, "reason", "devices": [...]}.
    enabled=False (the host's policy does not allow the gpu category): the helper is not run at all, so an agent that
    was never asked to touch the GPU never loads a vendor's OpenCL runtime."""
    if not enabled:
        return {"status": "unavailable", "reason": NOT_ENABLED, "devices": []}
    if not bin_dir:
        return {"status": "unavailable", "reason": "the native GPU helper is not part of this agent", "devices": []}
    exe = Path(bin_dir) / ("gpubench.exe" if os.name == "nt" else "gpubench")
    if not exe.is_file():
        return {"status": "unavailable", "reason": "the native GPU helper is not part of this agent", "devices": []}
    env = None
    if os.name == "nt":
        root = os.environ.get("SystemRoot", r"C:\Windows")
        env = {"SystemRoot": root, "PATH": root + r"\System32"}
    try:
        r = json.loads((_run([str(exe), "list"], timeout=30, env=env).strip().splitlines() or ["{}"])[-1])
    except ValueError:
        r = {}
    if r.get("gpubench") != 1 or not isinstance(r.get("devices"), list):
        return {"status": "unavailable", "reason": "the native GPU helper did not run on this machine", "devices": []}
    devs = [d for d in r["devices"] if isinstance(d, dict)][:32]
    return {"status": r.get("status") or "ok", "reason": r.get("reason") or "", "api": "OpenCL", "devices": devs}


def _mem(n):
    return f"{n / 1073741824:.1f} GiB" if n else None


def section(info, virt=None):
    """The inventory section. `info` is detect()'s result."""
    from .inventory import fact
    ads, comp = info["adapters"], info["compute"]
    hw = [a for a in ads if a["kind"] == "gpu"]
    src = "hypervisor" if virt else "verified"
    facts = [fact("Hardware GPUs", str(len(hw)) if ads else None, src,
                  "" if ads else "no display adapter is exposed to this system")]
    for i, a in enumerate(ads):
        ids = f"{a['vendor_id']:04x}:{a['device_id']:04x}" if a.get("vendor_id") is not None and a.get("device_id") is not None else ""
        drv = " ".join(str(x) for x in (a.get("driver"), a.get("driver_version")) if x)
        note = "; ".join(x for x in (KIND_LABEL[a["kind"]], f"PCI {ids}" if ids else "", f"slot {a['slot']}" if a.get("slot") else "",
                                     f"{a['cores']} GPU cores" if a.get("cores") else "", _mem(a.get("memory_bytes")) or "",
                                     # only a problem when no compute device was found: NVIDIA's OpenCL does not use the node
                                     (a["render_node"] + ("" if a.get("render_access") or comp["devices"] else " (the agent may not open it)"))
                                     if a.get("render_node") else "") if x)
        facts.append(fact(f"Adapter {i}", a["name"] + (f" · driver {drv}" if drv else ""), src, note))
    for d in comp["devices"]:
        label = f"{d.get('name')} · {d.get('platform')} · driver {d.get('driver')}"
        note = "; ".join(x for x in (f"{d.get('type')} device", d.get("device_version") or "", _mem(d.get("memory_bytes")) or "",
                                     "shares host memory" if d.get("unified_memory") else "",
                                     f"SOFTWARE ({d.get('software_reason')}): never selected automatically" if d.get("software") else "") if x)
        facts.append(fact(f"Compute device {d.get('index')} (OpenCL)", label, "verified", note))
    if not comp["devices"]:
        why = comp.get("reason") or "the OpenCL runtime lists no device"
        blocked = [a for a in hw if a.get("render_node") and not a.get("render_access")]
        if blocked and why != NOT_ENABLED:
            why += "; the agent may not open " + blocked[0]["render_node"] + " (on Linux, install or upgrade the agent with --gpu)"
        facts.append(fact("Compute devices (OpenCL)", None, "unavailable", why))
    return {"title": "GPU", "facts": facts, "raw": info}


def detect(bin_dir=None, enabled=True):
    """Adapters are read from the operating system's own tables every time. Compute devices are probed only when the
    host's policy allows GPU tests."""
    return {"adapters": adapters(), "compute": compute_devices(bin_dir, enabled)}


def summary(info):
    """Compact form for the host summary: hardware GPU names and whether native compute tests can run."""
    usable = [d for d in info["compute"]["devices"] if not d.get("software") and d.get("type") == "gpu"]
    return {"gpus": [a["name"] for a in info["adapters"] if a["kind"] == "gpu"],
            "gpu_compute": [d.get("name") for d in usable],
            "gpu_compute_reason": "" if usable else (info["compute"].get("reason") or "OpenCL lists no hardware GPU device")}
