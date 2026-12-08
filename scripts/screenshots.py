#!/usr/bin/env python3
"""Regenerate the documentation screenshots from a demo database (scripts/demo-data.py).

    python scripts/demo-data.py /tmp/bl-demo --password demo-password
    python scripts/screenshots.py /tmp/bl-demo demo-password docs/screenshots

Starts a server on loopback with that data, keeps the demo hosts' heartbeats fresh while it works (the demo has no
real agents), and captures each page with Playwright's Chromium. Needs requirements-dev.txt and
`python -m playwright install chromium`.
"""
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parent.parent


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def main():
    data, pw, out = Path(sys.argv[1]).resolve(), sys.argv[2], Path(sys.argv[3]).resolve()
    out.mkdir(parents=True, exist_ok=True)
    db = data / "benchlab.db"
    port = free_port()
    env = dict(os.environ, BENCHLAB_DATA=str(data), BENCHLAB_PORT=str(port), BENCHLAB_HOST="127.0.0.1",
               BENCHLAB_PUBLIC_URL="https://benchlab.example.internal")
    srv = subprocess.Popen([sys.executable, "-m", "benchlab.cli", "serve"], cwd=ROOT, env=env)
    stop = threading.Event()

    def heartbeat():            # keep every demo host except the deliberately offline one "online"
        while not stop.wait(5):
            con = sqlite3.connect(db)
            con.execute("UPDATE hosts SET last_seen=?, agent_state='idle' WHERE last_seen > ?", (time.time(), time.time() - 86400))
            con.commit()
            con.close()

    threading.Thread(target=heartbeat, daemon=True).start()
    url = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                urllib.request.urlopen(url + "/healthz", timeout=1)
                break
            except OSError:
                time.sleep(0.2)
        con = sqlite3.connect(db)
        q = lambda sql: con.execute(sql).fetchall()
        latest = dict(q("SELECT h.name, MAX(r.id) FROM runs r JOIN hosts h ON h.id=r.host_id GROUP BY h.name"))
        hid = dict(q("SELECT name, id FROM hosts"))
        con.close()
        shots = [
            ("dashboard", "/#/dashboard", None),
            ("hosts", "/#/hosts", None),
            ("host-detail", f"/#/hosts/{hid['rack1-epyc9354']}", None),
            ("result", f"/#/results/{latest['rack1-epyc9354']}", None),
            ("memory", f"/#/memory/{latest['rack1-xeon6230']}", None),
            ("compare", f"/#/compare/{latest['rack1-epyc9354']},{latest['rack1-xeon6230']},{latest['lab-ws01']}", None),
            ("procurement", "/#/purchase", None),
            ("runner", "/#/runner",                 # a host selected, so the run plan shows a real estimate
             lambda pg: pg.check(f'.host-pick input[value="{hid["lab-ws01"]}"]')),
        ]
        with sync_playwright() as p:
            b = p.chromium.launch()
            for scheme in ("dark",):            # the UI has a single dark theme
                ctx = b.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=2, color_scheme=scheme)
                page = ctx.new_page()
                page.set_default_timeout(20000)
                page.goto(url)
                page.fill("#u", "demo")
                page.fill("#p", pw)
                page.click("#signin")
                expect(page.locator("#acct")).to_be_visible()
                for name, path, action in shots:
                    page.goto(url + path)
                    page.wait_for_selector(".page-root > *")
                    if action:
                        time.sleep(1)
                        action(page)
                    time.sleep(2.5)                       # the UI polls continuously: let data, charts and transitions settle
                    page.screenshot(path=str(out / f"{name}.png"))
                    print("wrote", out / f"{name}.png")
                ctx.close()
            b.close()
    finally:
        stop.set()
        srv.terminate()
        srv.wait(10)


if __name__ == "__main__":
    main()
