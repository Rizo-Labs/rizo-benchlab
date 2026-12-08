"""Root-only helpers, deliberately separate from benchmark execution.

privileged-inventory: runs dmidecode (fixed arguments) and writes a parsed, non-identifying summary that the
unprivileged agent can read. Serial numbers are reduced to "present" and never leave the machine.
power-sampler: reads RAPL energy counters (root-only since the PLATYPUS mitigations) once a second and publishes
cumulative energy for the agent to difference around each test.
"""
import json
import os
import re
import subprocess
import time
from pathlib import Path


def _dmidecode(t):
    try:
        return subprocess.run(["dmidecode", "-t", str(t)], capture_output=True, text=True, timeout=20,
                              env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"}).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _blocks(out, handle_type):
    blocks, cur = [], None
    for line in out.splitlines():
        if line.startswith("Handle ") and f"DMI type {handle_type}," in line:
            cur = {}
            blocks.append(cur)
        elif cur is not None and line.startswith("\t") and ":" in line and not line.startswith("\t\t"):
            k, v = line.strip().split(":", 1)
            cur[k.strip()] = v.strip()
        elif line and not line.startswith("\t"):
            cur = None if not line.startswith("Handle ") else cur
    return blocks


def parse_memory_devices(out):
    dimms = []
    for b in _blocks(out, 17):
        size = b.get("Size", "")
        m = re.match(r"(\d+)\s*(MB|GB|TB)", size)
        mb = int(m.group(1)) * {"MB": 1, "GB": 1024, "TB": 1048576}[m.group(2)] if m else 0
        dimms.append({"locator": b.get("Locator"), "bank": b.get("Bank Locator"), "size_mb": mb,
                      "type": b.get("Type") if b.get("Type") not in ("Unknown", "Other") else None,
                      "speed": b.get("Speed") if mb else None, "configured_speed": b.get("Configured Memory Speed") if mb else None,
                      "rank": b.get("Rank"), "manufacturer": b.get("Manufacturer") if mb else None,
                      "part_number": (b.get("Part Number") or "").strip() or None if mb else None,
                      "form_factor": b.get("Form Factor")})
    return dimms


def parse_bios(out):
    b = (_blocks(out, 0) or [{}])[0]
    return {"vendor": b.get("Vendor"), "version": b.get("Version"), "release_date": b.get("Release Date")}


def parse_processors(out):
    procs = []
    for b in _blocks(out, 4):
        if "Populated" in b.get("Status", "") or b.get("Core Count"):
            procs.append({"socket": b.get("Socket Designation"), "version": b.get("Version"), "cores": b.get("Core Count"),
                          "threads": b.get("Thread Count"), "max_speed": b.get("Max Speed"), "current_speed": b.get("Current Speed"),
                          "populated": "Populated" in b.get("Status", "")})
    return procs


def collect():
    if os.geteuid() != 0:
        raise SystemExit("privileged-inventory must run as root (rizobench-inventory.service)")
    mem = _dmidecode(17)
    sys_ = (_blocks(_dmidecode(1), 1) or [{}])[0]
    return {"collected_at": time.time(),
            "dimms": parse_memory_devices(mem) if mem else None,
            "bios": parse_bios(_dmidecode(0)),
            "processors": parse_processors(_dmidecode(4)),
            "system": {"manufacturer": sys_.get("Manufacturer"), "product": sys_.get("Product Name"),
                       "serial_present": bool(sys_.get("Serial Number")) and sys_.get("Serial Number") not in ("Not Specified", "0")}}


def _rapl_domains():
    doms = []
    for d in sorted(Path("/sys/class/powercap").glob("intel-rapl:*")):
        name = (d / "name").read_text().strip() if (d / "name").exists() else d.name
        # top-level packages plus their DRAM sub-zones; core/uncore sub-zones are inside the package figure
        if d.name.count(":") == 1 or name == "dram":
            rng = int((d / "max_energy_range_uj").read_text()) if (d / "max_energy_range_uj").exists() else 2 ** 32
            doms.append((d, name, rng))
    return doms


def power_sampler(out_file, interval=1.0):
    if os.geteuid() != 0:
        raise SystemExit("power-sampler must run as root (rizobench-power.service)")
    doms = _rapl_domains()
    if not doms:
        raise SystemExit("no RAPL energy counters on this machine; disable rizobench-power.service")
    last = {d: int((d / "energy_uj").read_text()) for d, _, _ in doms}
    total, t_prev = 0, time.time()
    while True:
        time.sleep(interval)
        now = time.time()
        step = 0
        for d, name, rng in doms:
            v = int((d / "energy_uj").read_text())
            delta = v - last[d] if v >= last[d] else v + rng - last[d]   # counter wrap
            last[d] = v
            step += delta
        total += step
        data = {"ts": now, "energy_uj": total, "watts": step / 1e6 / (now - t_prev),
                "domains": [n for _, n, _ in doms]}
        t_prev = now
        tmp = Path(out_file).with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        os.chmod(tmp, 0o644)
        os.replace(tmp, out_file)
