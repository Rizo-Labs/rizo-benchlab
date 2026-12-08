"""Optional, read-only iDRAC/BMC Redfish power sampling during runs.

Nothing here is enabled unless an administrator creates SECRETS_DIR/redfish.json (mode 0600, outside Git):

    {"rack1-server": {"url": "https://bmc-rack1.example.net", "username": "readonly", "password_file": "/etc/rizobench/secrets/rack1.pw",
              "ca_file": "/etc/rizobench/bmc-ca.pem",
              "path": "/redfish/v1/Chassis/System.Embedded.1/Power"}}

and sets a host's redfish_key (Hosts > edit) to one of those keys. A guest inherits its parent's key; its reading is then
whole-chassis power shared with every other workload on that machine and is labelled so. Only HTTP GET is ever issued.
TLS is always verified (ca_file or the system store).
"""
import base64
import json
import logging
import os
import ssl
import threading
import time
import urllib.request

from . import config, db

log = logging.getLogger("benchlab.power")
INTERVAL_S = 10


def load_endpoints():
    p = config.SECRETS_DIR / "redfish.json"
    try:
        st = os.stat(p)
    except FileNotFoundError:
        return {}
    if st.st_mode & 0o077:
        log.warning("ignoring %s: permissions must be 0600", p)
        return {}
    try:
        data = json.loads(p.read_text())
    except (OSError, ValueError) as e:
        log.warning("ignoring %s: %s", p, e)
        return {}
    return {k: v for k, v in data.items() if isinstance(v, dict) and str(v.get("url", "")).startswith("https://")}


def parse_power(doc):
    """Extract instantaneous watts from a Redfish Power (legacy) or PowerSubsystem/EnvironmentMetrics document."""
    try:
        pc = doc.get("PowerControl") or []
        if pc and pc[0].get("PowerConsumedWatts") is not None:
            return float(pc[0]["PowerConsumedWatts"])
        pw = doc.get("PowerWatts") or {}
        if pw.get("Reading") is not None:
            return float(pw["Reading"])
    except (TypeError, ValueError, AttributeError, IndexError):
        return None
    return None


def fetch_watts(ep, opener=None):
    pw = ""
    if ep.get("password_file"):
        with open(ep["password_file"]) as f:
            pw = f.read().strip()
    req = urllib.request.Request(ep["url"].rstrip("/") + ep.get("path", "/redfish/v1/Chassis/System.Embedded.1/Power"), method="GET")
    if ep.get("username"):
        req.add_header("Authorization", "Basic " + base64.b64encode(f"{ep['username']}:{pw}".encode()).decode())
    req.add_header("Accept", "application/json")
    if opener is None:
        ctx = ssl.create_default_context(cafile=ep.get("ca_file") or None)
        opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx))
    with opener.open(req, timeout=8) as r:
        return parse_power(json.loads(r.read(1048576)))


def redfish_key_for(host):
    if host.get("redfish_key"):
        return host["redfish_key"], False
    if host.get("parent_id"):
        p = db.one("SELECT redfish_key FROM hosts WHERE id=?", (host["parent_id"],))
        if p and p["redfish_key"]:
            return p["redfish_key"], True
    return None, False


def record_sample(run_id, watts, shared, now=None):
    """Fold one reading into runs.power['redfish'] (running mean and peak). Single UPDATE in a transaction."""
    now = now or time.time()
    with db.tx() as c:
        r = c.execute("SELECT power, status FROM runs WHERE id=?", (run_id,)).fetchone()
        if not r or r["status"] != "running":
            return
        p = db.jl(r["power"], {}) or {}
        rf = p.get("redfish") or {"n": 0, "avg_w": 0.0, "max_w": 0.0, "min_w": None, "first": now}
        n = rf["n"] + 1
        rf.update(n=n, avg_w=round(rf["avg_w"] + (watts - rf["avg_w"]) / n, 1), max_w=max(rf["max_w"], watts),
                  min_w=watts if rf["min_w"] is None else min(rf["min_w"], watts), last=now,
                  kind="measured", basis="BMC Redfish PowerConsumedWatts (whole system, PSU input)"
                  + ("; shared chassis: includes other guests' load" if shared else ""), shared=shared)
        p["redfish"] = rf
        c.execute("UPDATE runs SET power=? WHERE id=?", (json.dumps(p), run_id))


def sample_once(endpoints=None, fetch=fetch_watts):
    endpoints = load_endpoints() if endpoints is None else endpoints
    if not endpoints:
        return 0
    n = 0
    cache = {}
    for r in db.query("SELECT r.id, h.redfish_key, h.parent_id FROM runs r JOIN hosts h ON h.id=r.host_id WHERE r.status='running'"):
        key, shared = redfish_key_for(r)
        if not key or key not in endpoints:
            continue
        if key not in cache:
            try:
                cache[key] = fetch(endpoints[key])
            except Exception as e:   # never let a BMC problem affect scheduling
                log.info("redfish %s: %s", key, type(e).__name__)
                cache[key] = None
        if cache[key] is not None and 0 < cache[key] < 50000:
            record_sample(r["id"], cache[key], shared)
            n += 1
    return n


class Collector:
    """Same lifecycle as scheduler.Reaper: restartable (tests enter the app lifespan repeatedly)."""

    def __init__(self, interval=INTERVAL_S):
        self.interval = interval
        self._stop = threading.Event()
        self._t = None

    def start(self):
        self._stop.clear()
        self._t = threading.Thread(target=self._loop, name="redfish-collector", daemon=True)
        self._t.start()

    def stop(self):
        self._stop.set()
        if self._t:
            self._t.join(timeout=10)

    def _loop(self):
        while not self._stop.wait(self.interval):
            try:
                sample_once()
            except Exception:
                log.exception("redfish sampling failed")


collector = Collector()
