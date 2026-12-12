"""Browser end-to-end tests (Playwright/Chromium) of the distributed platform with genuine benchmarks.

One server process (tests/e2e_server.py) serves the UI over loopback HTTP and the agent API over TLS signed by a test
CA. A real agent process is enrolled through the UI's Add Host command and executes real sysbench/fio/memlat/membw
jobs. The server is SIGKILLed mid-benchmark to prove the agent and the leases survive a central restart. On top of
the flows the suite checks UI contracts: no console errors, no horizontal overflow from 4K to mobile, reduced motion,
keyboard-operable dialogs. Linux only; needs a real (non-tmpfs) disk, see CONTRIBUTING.md.
"""
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import expect, sync_playwright  # noqa: E402

from tests.conftest import TEST_ROOT, procs_with_cwd_under  # noqa: E402
from tests.test_agent_integration import native_bin, pki  # noqa: E402,F401  (module-scoped fixtures)

pytestmark = [pytest.mark.e2e, pytest.mark.slow,
              pytest.mark.skipif(not sys.platform.startswith("linux") or not shutil.which("sysbench"), reason="needs Linux + sysbench")]
ROOT = Path(__file__).resolve().parent.parent
ART = ROOT / "tests" / "artifacts"
PW = "e2e-test-passphrase-123"
ROUTES = ["gpu", "dashboard", "hosts", "runner", "results", "compare", "cpu", "memory", "storage", "purchase", "hardware", "settings"]
VIEWPORTS = {"4k": (3840, 2160), "1440p": (2560, 1440), "1080p": (1920, 1080), "tablet": (768, 1024), "mobile": (390, 844)}
CONSOLE = []          # (kind, text, url) for every console error / page error
OUTAGE = []           # (first, last) CONSOLE index ranges recorded while the server was deliberately down


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Stack:
    """Server process + one real agent with its own etc/state/scratch, all under one task-owned directory."""

    def __init__(self, pki_dir, bin_dir):
        self.data = TEST_ROOT / ("e2e-" + uuid.uuid4().hex[:8])
        self.data.mkdir(parents=True)
        self.port, self.tls = _free_port(), _free_port()
        self.url, self.agent_url = f"http://127.0.0.1:{self.port}", f"https://127.0.0.1:{self.tls}"
        self.env = {**os.environ, "PYTHONPATH": str(ROOT), "BENCHLAB_DATA": str(self.data), "BENCHLAB_PUBLIC_URL": self.agent_url,
                    "BENCHLAB_AGENT_CA_FILE": str(pki_dir / "ca.pem"), "BENCHLAB_LEASE_S": "15", "BENCHLAB_AGENT_GRACE_S": "20",
                    "BENCHLAB_OFFLINE_AFTER_S": "45", "E2E_PORT": str(self.port), "E2E_TLS_PORT": str(self.tls),
                    "E2E_KEY": str(pki_dir / "srv.key"), "E2E_CERT": str(pki_dir / "srv.pem")}
        pf = self.data / "pw.txt"
        pf.write_text(PW)
        subprocess.run([sys.executable, "-m", "benchlab.cli", "create-admin", "--username", "admin", "--password-file", str(pf)],
                       env=self.env, cwd=ROOT, check=True, capture_output=True)
        pf.unlink()
        # The agent runs from this checkout, so the bundle is only a manifest that lets enrolment tokens be issued.
        b = self.data / "agent-bundle"
        b.mkdir()
        (b / "rizobench-agent-2.0.0-e2e.tar.gz").write_bytes(b"e2e")
        (b / "manifest.json").write_text(json.dumps({"version": "2.0.0", "file": "rizobench-agent-2.0.0-e2e.tar.gz", "sha256": "0" * 64}))
        self.proc, self.agent = None, None
        self.etc, self.state, self.priv, self.scratch = (self.data / x for x in ("agent-etc", "agent-state", "agent-priv", "scratch"))
        for d in (self.etc, self.state, self.priv, self.scratch):
            d.mkdir()
        from rizobench_agent.policy import render_default
        pol = render_default("vm", str(self.scratch))
        for k, v in (("max_load_per_cpu", "50"), ("min_free_mem_pct", "1"), ("min_free_mem_mb", "256"), ("min_free_scratch_gb", "2")):
            pol = "\n".join(f"{k} = {v}" if line.startswith(f"{k} =") else line for line in pol.splitlines())
        (self.etc / "policy.conf").write_text(pol + "\n")
        shutil.copy(pki_dir / "ca.pem", self.etc / "ca.pem")
        self.agent_env = {**os.environ, "RIZOBENCH_ETC": str(self.etc), "RIZOBENCH_STATE": str(self.state), "RIZOBENCH_PRIV": str(self.priv),
                          "RIZOBENCH_BIN": str(bin_dir), "PYTHONPATH": str(ROOT)}

    def start(self):
        self.proc = subprocess.Popen([sys.executable, str(ROOT / "tests" / "e2e_server.py")], env=self.env, cwd=ROOT,
                                     stdout=open(self.data / "server.log", "a"), stderr=subprocess.STDOUT, start_new_session=True)
        end = time.time() + 20
        while time.time() < end:
            try:
                socket.create_connection(("127.0.0.1", self.port), 0.3).close()
                socket.create_connection(("127.0.0.1", self.tls), 0.3).close()
                return
            except OSError:
                time.sleep(0.2)
        raise RuntimeError("server did not start: " + (self.data / "server.log").read_text()[-2000:])

    def stop(self, sig=signal.SIGTERM):
        if self.proc and self.proc.poll() is None:
            os.killpg(self.proc.pid, sig)
            self.proc.wait(30)

    def enroll(self, token, state=None):
        tf = self.data / "token"
        tf.write_text(token)
        env = {**self.agent_env, "RIZOBENCH_STATE": str(state)} if state else self.agent_env
        r = subprocess.run([sys.executable, "-m", "rizobench_agent", "enroll", "--server", self.agent_url, "--ca", str(self.etc / "ca.pem"),
                            "--token-file", str(tf)], env=env, cwd=ROOT, capture_output=True, text=True, timeout=120)
        tf.unlink(missing_ok=True)
        return r

    def start_agent(self):
        self.agent = subprocess.Popen([sys.executable, "-m", "rizobench_agent", "run"], env=self.agent_env, cwd=ROOT,
                                      stdout=open(self.data / "agent.log", "a"), stderr=subprocess.STDOUT, start_new_session=True)

    def stop_agent(self):
        if self.agent and self.agent.poll() is None:
            os.killpg(self.agent.pid, signal.SIGTERM)
            self.agent.wait(30)


@pytest.fixture(scope="module")
def stack(pki, native_bin):  # noqa: F811
    s = Stack(pki, native_bin)
    s.start()
    yield s
    s.stop_agent()
    s.stop()
    shutil.rmtree(s.data, ignore_errors=True)


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


def _watch_console(pg):
    pg.on("console", lambda m: m.type == "error" and CONSOLE.append(("console", m.text, (m.location or {}).get("url", ""))))
    pg.on("pageerror", lambda e: CONSOLE.append(("pageerror", str(e), "")))


@pytest.fixture(scope="module")
def page(browser):
    ctx = browser.new_context(viewport={"width": 1600, "height": 1000})
    pg = ctx.new_page()
    pg.set_default_timeout(20000)
    _watch_console(pg)
    yield pg
    ctx.close()


def login(page, url):
    page.goto(url)
    page.fill("#u", "admin")
    page.fill("#p", PW)
    page.click("#signin")
    expect(page.locator("#acct")).to_have_attribute("aria-label", "Account menu for admin")


def api(page, path):
    return page.evaluate("async p => (await fetch(p, {cache: 'no-store'})).json()", path)


def wait_status(page, rid, wanted, timeout=180):
    end, st = time.time() + timeout, None
    while time.time() < end:
        st = api(page, f"/api/runs/{rid}")["status"]
        if st in wanted:
            return st
        time.sleep(0.5)
    raise AssertionError(f"run {rid} never reached {wanted}; last={st}")


def queue_run(page, url, profile, label, tests, **ov):
    """Compose a run through the runner UI as a user would (the only host is preselected) and start it."""
    page.goto(url + "/#/runner")
    page.reload()
    page.locator(f"[data-p='{profile}']").click()
    expect(page.locator("#targets input[type=checkbox]:checked")).to_have_count(1)
    page.fill("#run-label", label)
    for cb in page.locator("#tests input[type=checkbox]:not([data-all])").all():
        cb.set_checked(cb.get_attribute("value") in tests)
    adv = page.locator("#params details.adv")
    if {"storage_mb", "mem_mb"} & set(ov) and adv.get_attribute("open") is None:
        adv.locator("summary").click()
    for k, v in ov.items():
        page.fill(f"[data-param='{k}'] input[type=number]", str(v))
    if ov.get("max_threads", 0) >= (os.cpu_count() or 1):
        page.locator("#confirm-sat").check()   # every logical CPU (two on hosted CI runners): confirm, as a user would
    expect(page.locator("#start")).to_be_enabled()
    before = {r["id"] for r in api(page, "/api/runs?limit=50")}
    page.click("#start")
    expect(page.locator("#live-slot .live-panel")).to_be_visible()
    end = time.time() + 10
    while time.time() < end:
        new = [r["id"] for r in api(page, "/api/runs?limit=50") if r["id"] not in before]
        if new:
            return new[0]
        time.sleep(0.2)
    raise AssertionError("run was not created")


def overflow(page):
    return page.evaluate("Math.max(document.documentElement.scrollWidth, document.body.scrollWidth) - window.innerWidth")


def settle(page):
    page.wait_for_function("() => document.querySelector('#main .page-root') && !document.querySelector('#main .skeleton')", timeout=15000)


# ---------------------------------------------------------------------------------------------------------------- flows
def test_01_login_flow(page, stack):
    ART.mkdir(exist_ok=True)
    page.goto(stack.url)
    expect(page.locator("#loginform")).to_be_visible()
    page.fill("#u", "admin")
    page.fill("#p", "wrong-password-xx")
    page.click("#signin")
    expect(page.locator("#loginerr")).to_contain_text("Incorrect username or password.")
    login(page, stack.url)
    expect(page).to_have_title("Overview · BenchLab")


def test_02_add_host_through_ui_and_enrol_real_agent(page, stack):
    page.goto(stack.url + "/#/hosts")
    expect(page.locator("#main h1")).to_have_text("Hosts")
    expect(page.get_by_text("No hosts yet")).to_be_visible()
    page.click("#add")
    dlg = page.locator("dialog.dialog")
    expect(dlg).to_be_visible()
    dlg.locator("[name=name]").fill("e2e-guest")
    dlg.locator("[data-create]").click()
    cmd = dlg.locator("pre.code").first.inner_text()
    assert "BEGIN CERTIFICATE" in cmd and "--token-file" in cmd and "--proto =https" in cmd
    for bad in ("-k ", "--insecure"):
        assert bad not in cmd
    page.screenshot(path=str(ART / "02-add-host.png"))
    page.keyboard.press("Escape")
    expect(dlg).to_have_count(0)
    token = re.search(r"printf %s ([A-Za-z0-9_\-]+) >", cmd).group(1)
    r = stack.enroll(token)
    assert r.returncode == 0, r.stderr
    stack.start_agent()
    page.reload()
    expect(page.locator(".hosts-table tbody tr").filter(has_text="e2e-guest")).to_contain_text("Online", timeout=30000)
    other = stack.data / "other-state"
    other.mkdir()
    r = stack.enroll(token, state=other)           # single use
    assert r.returncode == 4, (r.returncode, r.stderr)


def test_03_host_detail_and_inventory_are_real(page, stack):
    hid = api(page, "/api/hosts")[0]["id"]
    page.goto(f"{stack.url}/#/hosts/{hid}")
    expect(page.locator("#main h1")).to_have_text("e2e-guest")
    model = next((ln.split(":", 1)[1].strip() for ln in open("/proc/cpuinfo") if ln.startswith("model name")), None)
    if model:
        expect(page.locator(".host-detail").get_by_text(model).first).to_be_visible()
    expect(page.get_by_text("Effective limits")).to_be_visible()
    page.locator("[data-edit]").click()
    expect(page.locator("dialog.dialog")).to_be_visible()
    page.keyboard.press("Escape")
    expect(page.locator("dialog.dialog")).to_have_count(0)
    page.goto(f"{stack.url}/#/hardware/{hid}")
    expect(page.locator(".hw-kv .prov").first).to_be_visible()
    page.screenshot(path=str(ART / "03-hardware.png"), full_page=True)


def test_04_run_real_benchmarks_on_the_agent(page, stack):
    rid = queue_run(page, stack.url, "quick", "e2e-first", ["cpu.int_single", "cpu.int_multi", "cpu.native", "mem.latency", "sto.seq"], duration=2, storage_mb=128, mem_mb=64)
    assert wait_status(page, rid, {"done", "partial", "failed"}) == "done", api(page, f"/api/runs/{rid}")
    expect(page.locator("#live-slot .live-panel.complete.s-done")).to_be_visible(timeout=15000)
    page.goto(f"{stack.url}/#/results/{rid}")
    expect(page.locator("#detail")).to_contain_text("Events/s (1 thread)")
    expect(page.locator(f"#list tr[data-id='{rid}']")).to_contain_text("e2e-guest")
    r = api(page, f"/api/runs/{rid}")
    assert r["has_snapshot"] and r["env"].get("agent_version")
    assert all(t["status"] == "done" for t in r["tests"])
    nat = next(t for t in r["tests"] if t["test_id"] == "cpu.native")          # the real agent ran the native kernels
    assert {m["key"] for m in nat["metrics"]} >= {"int_single", "int_multi", "fp_single", "fp_multi"}
    assert nat["params"]["placement"].startswith("pinned") and r["env"]["tool_versions"]["cpubench"].startswith("benchlab-native cpubench")
    workers = nat["series"]["workers"]["points"]                                # per-worker rates, CPU and node (2.6.1)
    blk = page.locator("#detail details.test-block").filter(has=page.locator("summary", has_text="cpu.native"))
    blk.locator("summary").first.click()
    blk.locator("details.workers summary").click()
    expect(blk.locator("details.workers tbody tr")).to_have_count(len(workers))
    assert list(stack.scratch.iterdir()) == [], "storage scratch files must be removed"
    page.screenshot(path=str(ART / "04-results.png"), full_page=True)


def test_04b_worker_count_follows_hosts_chosen_after_the_page_opens(page, stack):
    """With two runnable hosts nothing is preselected; choosing one must not keep the 1 worker fitted to no hosts."""
    page.goto(stack.url + "/#/runner")
    page.reload()
    single = int(page.locator("[data-param='max_threads'] input[type=number]").input_value())
    real = api(page, "/api/hosts")[0]

    def with_ghost(route):
        hosts = route.fetch().json()
        ghost = {**real, "id": real["id"] + 1000, "uid": "ghost", "display_name": "e2e-ghost", "state": "offline"}
        route.fulfill(json=hosts + [ghost])

    page.route("**/api/hosts", with_ghost)
    try:
        page.reload()
        expect(page.locator("#targets input[type=checkbox]")).to_have_count(2)
        expect(page.locator("#targets input[type=checkbox]:checked")).to_have_count(0)
        page.locator(f"#targets input[type=checkbox][value='{real['id']}']").check()
        expect(page.locator("[data-param='max_threads'] input[type=number]")).to_have_value(str(single))
    finally:
        page.unroute("**/api/hosts")
    if (real.get("limits") or {}).get("max_workers", 1) > 2:
        assert single > 1, "the single-host default should use more than one worker on a multi-CPU host"


def test_04c_gpu_device_inputs_cover_the_catalogue_range(page, stack):
    """Adapters above index 7 are selectable. The server still checks the host inventory."""
    page.goto(stack.url + "/#/runner/profile:gpu-compute")
    page.reload()
    low, high = api(page, "/api/benchmarks")["limits"]["gpu_device"]
    for kind in ("range", "number"):
        field = page.locator(f"[data-param='gpu_device'] input[type={kind}]")
        expect(field).to_have_attribute("min", str(low))
        expect(field).to_have_attribute("max", str(high))
    number = page.locator("[data-param='gpu_device'] input[type=number]")
    number.fill(str(high))
    expect(page.locator("#pr-gpu_device")).to_have_value(str(high))


def test_04b_run_page_discloses_tests_a_host_will_skip(page, stack):
    """A profile with tests the host cannot run lists them, with the reason, instead of dropping them silently."""
    page.goto(stack.url + "/#/runner")
    page.reload()
    page.locator("[data-p='macos-bounded']").click()
    note = page.locator("#tests .skip-notice")
    expect(note).to_be_visible()
    expect(note).to_contain_text("e2e-guest")
    expect(note).to_contain_text("Native cryptography")
    expect(note).to_contain_text("not available on linux")
    expect(page.locator("#tests-count")).to_contain_text("not runnable here")
    crypto = page.locator("#tests input[value='mac.crypto.native']")      # visible and untickable, not hidden in the config
    expect(crypto).to_be_checked()
    crypto.click()                      # unticking removes the row, so check the outcome, not the box
    expect(page.locator("#tests input[value='mac.crypto.native']")).to_have_count(0)
    expect(note).not_to_contain_text("Native cryptography")
    page.locator("[data-drop-nowhere]").click()
    expect(page.locator("#tests .skip-notice")).to_have_count(0)
    expect(page.locator("#review .rv-hosts")).to_contain_text("test")


def test_05_second_run_compare_and_export(page, stack):
    rid = queue_run(page, stack.url, "quick", "e2e-second", ["cpu.int_single", "cpu.int_multi", "mem.latency", "sto.seq"], duration=2, storage_mb=128, mem_mb=64)
    wait_status(page, rid, {"done"})
    ids = sorted(r["id"] for r in api(page, "/api/runs?limit=50") if r["status"] == "done")[:2]
    page.goto(f"{stack.url}/#/compare/{ids[0]},{ids[1]}")
    expect(page.locator("#main h1")).to_have_text("Compare runs")
    expect(page.locator("#ov")).to_contain_text("Integer, single thread")      # concise overview first
    page.locator("#cmp-detail > summary").click()                            # existing detailed comparison, expanded
    expect(page.locator("#cmp-table")).to_be_visible()
    expect(page.locator("#cmp-table")).to_contain_text("Events/s (1 thread)")
    expect(page.locator(".compat")).to_contain_text("Like-for-like")
    rows = page.evaluate("async u => (await fetch(u)).text()", f"/api/export?ids={ids[0]},{ids[1]}&format=csv").splitlines()
    assert len(rows) > 3 and "run_id" in rows[0]
    page.screenshot(path=str(ART / "05-compare.png"), full_page=True)


def test_05b_native_cpu_scaling_renders(page, stack):
    """A real cpu.native_scaling run renders on the result detail and the CPU page's native view (console checked in 13)."""
    rid = queue_run(page, stack.url, "cpu-only", "e2e-native-scaling", ["cpu.native_scaling"], duration=1)
    assert wait_status(page, rid, {"done", "partial", "failed"}) == "done", api(page, f"/api/runs/{rid}")
    pts = next(t for t in api(page, f"/api/runs/{rid}")["tests"] if t["test_id"] == "cpu.native_scaling")["series"]["scaling"]["points"]
    assert pts[0]["x"] == 1 and all(p["ops"] > 0 for p in pts)
    page.goto(f"{stack.url}/#/results/{rid}")
    expect(page.locator("#detail")).to_contain_text("Peak integer ops/s")
    page.goto(f"{stack.url}/#/cpu/native")
    expect(page.locator("#main")).to_contain_text("native xorshift64 integer kernel")
    expect(page.locator("#main")).to_contain_text("ops/s")
    page.screenshot(path=str(ART / "05b-cpu-native.png"), full_page=True)


def test_05c_gpu_page_measures_this_browser_and_flags_software_rendering(page, stack):
    """The GPU page runs the browser tests for real in this (headless, software-rendered) Chromium, stores them as a
    run on a browser-only device, and says plainly that the result is software rendering, not a GPU."""
    hid = api(page, "/api/hosts")[0]["id"]
    page.goto(f"{stack.url}/#/hardware/{hid}")
    expect(page.locator(".hw-sec h3", has_text="GPU")).to_be_visible()          # the real agent's GPU inventory section
    page.goto(f"{stack.url}/#/gpu")
    expect(page.locator("#gpu-env dl")).to_be_visible()
    env = page.evaluate("import('/static/js/lib/webbench.js').then(m => m.detect())")
    assert env["webgl"]["available"], env
    software = env["software_rendering"]
    if software:
        expect(page.locator("#gpu-env .callout.warn")).to_contain_text("drawing in software")
    expect(page.get_by_text("never combined into one score")).to_be_visible()
    page.fill("#gpu-form input[name=device]", "kiosk panel (e2e)")
    page.select_option("#gpu-form select[name=duration]", "3")
    page.click("#gpu-form button[type=submit]")
    expect(page.locator("#gpu-result table")).to_be_visible(timeout=300000)
    expect(page.locator("#gpu-result")).to_contain_text("Saved as run #")
    runs = [r for r in api(page, "/api/runs?limit=50") if r["source"] == "browser"]
    assert len(runs) == 1 and runs[0]["host"] == "kiosk panel (e2e)" and runs[0]["status"] in ("done", "partial"), runs
    r = api(page, f"/api/runs/{runs[0]['id']}")
    by = {t["test_id"]: t for t in r["tests"]}
    assert set(by) == {"web.render.pacing", "web.render.throughput", "web.canvas2d", "web.transfer", "web.gpu.compute", "web.gpu.memory"}
    for tid in ("web.render.pacing", "web.render.throughput", "web.canvas2d", "web.transfer"):
        assert by[tid]["status"] == "done" and all(m["value"] >= 0 for m in by[tid]["metrics"]), by[tid]
    assert all(t["status"] in ("done", "skipped") for t in r["tests"]), [(t["test_id"], t["status"], t["error"]) for t in r["tests"]]
    fill = next(m["value"] for m in by["web.render.throughput"]["metrics"] if m["key"] == "fill_mpx_s")
    assert fill > 1, "a genuine measurement, Mpixel/s"
    assert r["env"]["browser"]["software_rendering"] == software
    if software:
        assert by["web.render.throughput"]["notes"][0].startswith("Software rendering")
        expect(page.locator("#gpu-devices")).to_contain_text("software rendering")
    expect(page.locator("#gpu-devices")).to_contain_text("kiosk panel (e2e)")
    page.screenshot(path=str(ART / "05c-gpu.png"), full_page=True)
    page.goto(f"{stack.url}/#/results/{r['id']}")
    expect(page.locator("#detail")).to_contain_text("Browser rendering")
    expect(page.locator("#detail")).to_contain_text("Frame interval, 95th percentile")
    browser_host = next(h for h in api(page, "/api/hosts") if h["kind"] == "browser")
    assert browser_host["state"] == "browser"
    q = page.request.post(f"{stack.url}/api/runs", data={"profile": "quick", "host_ids": [browser_host["id"]]},
                          headers={"X-Requested-With": "benchlab"})          # not from the page: a refusal is not a console error
    assert q.status == 422 and "cannot run benchmarks" in q.text(), "a browser-only device is never sent a job"


def test_06_dram_bandwidth_and_memory_page(page, stack):
    rid = queue_run(page, stack.url, "memory-only", "e2e-dram", ["mem.stream", "mem.latency"], duration=2, mem_mb=128)
    wait_status(page, rid, {"done"}, 240)
    r = api(page, f"/api/runs/{rid}")
    stream = next(t for t in r["tests"] if t["test_id"] == "mem.stream")
    triad = next(m["value"] for m in stream["metrics"] if m["key"] == "triad_mbs")
    assert triad > 100, triad                     # genuine measurement, MB/s
    page.goto(f"{stack.url}/#/memory/{rid}")
    expect(page.locator("#dram-box table").first).to_contain_text("Triad")
    expect(page.locator("#lat-box canvas")).to_be_visible()
    page.screenshot(path=str(ART / "06-memory.png"), full_page=True)


def test_07_cancel_running_job_from_ui(page, stack):
    rid = queue_run(page, stack.url, "cpu-only", "e2e-cancel", ["cpu.scaling"], duration=30, max_threads=2)
    wait_status(page, rid, {"running"}, 60)
    time.sleep(2)
    assert procs_with_cwd_under(stack.scratch), "expected a live benchmark process on the agent"
    page.locator("#live-slot [data-cancel]").click()
    page.locator("dialog [data-yes]").click()
    wait_status(page, rid, {"cancelled"}, 30)
    time.sleep(1)
    assert procs_with_cwd_under(stack.scratch) == []
    assert list(stack.scratch.iterdir()) == []


def test_08_server_crash_mid_benchmark_agent_finishes_run(page, stack):
    rid = queue_run(page, stack.url, "cpu-only", "e2e-server-crash", ["cpu.scaling"], duration=6, max_threads=2)
    wait_status(page, rid, {"running"}, 60)
    time.sleep(1.5)
    first = len(CONSOLE)
    stack.stop(signal.SIGKILL)                     # hard crash of the central server
    time.sleep(1)
    assert procs_with_cwd_under(stack.scratch), "the agent keeps benchmarking through a short server outage"
    stack.start()                                  # restart: leases are extended, nothing is re-run
    page.goto(stack.url)
    expect(page.locator("#acct")).to_have_attribute("aria-label", "Account menu for admin")   # DB-backed session survived
    OUTAGE.append((first, len(CONSOLE)))
    assert wait_status(page, rid, {"done", "interrupted", "failed"}, 120) == "done"
    assert sum(1 for r in api(page, "/api/runs?limit=50") if r["label"] == "e2e-server-crash") == 1


def test_08b_rerun_and_wall_meter_entry_from_results(page, stack):
    rid = next(r["id"] for r in api(page, "/api/runs?limit=50") if r["label"] == "e2e-first")
    page.goto(f"{stack.url}/#/results/{rid}")
    expect(page.locator("#detail")).to_contain_text("Power")
    expect(page.locator("#detail")).to_contain_text("unavailable")
    page.locator("#detail summary").filter(has_text="wall-meter reading").click()
    f = page.locator(f"[data-power-form='{rid}']")
    f.locator("[name=load_w]").fill("212")
    f.locator("[name=idle_w]").fill("118")
    f.locator("button[type=submit]").click()
    expect(page.locator("#detail")).to_contain_text("Wall meter", timeout=10000)
    assert api(page, f"/api/runs/{rid}")["power"]["wall"]["load_w"] == 212
    before = len(api(page, "/api/runs?limit=50"))
    page.locator("#detail [data-rerun]").click()
    end = time.time() + 10
    while time.time() < end and len(api(page, "/api/runs?limit=50")) == before:
        time.sleep(0.2)
    new = api(page, "/api/runs?limit=50")[0]
    assert len(api(page, "/api/runs?limit=50")) == before + 1 and new["host_id"] == api(page, f"/api/runs/{rid}")["host_id"]
    wait_status(page, new["id"], {"done"})


def test_09_procurement_power_basis(page, stack):
    page.goto(stack.url + "/#/purchase")
    page.click("#add")
    f = page.locator("#cf")
    f.locator("[name=name]").fill("Untested R740")
    f.locator("[name=price_gbp]").fill("650")
    f.locator("[name=watts]").fill("180")
    expect(page.locator("#cf-prev")).to_contain_text("£")
    page.locator("dialog [data-ok]").click()
    row = page.locator("tbody tr").filter(has_text="Untested R740")
    expect(row).to_contain_text("no benchmark data")
    expect(row).to_contain_text("estimate")
    page.click("#add")
    f.locator("[name=name]").fill("Linked, no power")
    f.locator("[name=price_gbp]").fill("500")
    f.locator("[name=run_id]").select_option(index=1)
    page.locator("dialog [data-ok]").click()
    expect(page.locator("tbody tr").filter(has_text="Linked, no power")).to_contain_text("unavailable")
    page.click("#add")
    f.locator("[name=name]").fill("Linked to metered run")
    f.locator("[name=price_gbp]").fill("400")
    first = min(r["id"] for r in api(page, "/api/runs?limit=50") if r["label"] == "e2e-first")   # the re-run shares the label
    f.locator("[name=run_id]").select_option(value=str(first))
    page.locator("dialog [data-ok]").click()
    row = page.locator("tbody tr").filter(has_text="Linked to metered run")
    expect(row).to_contain_text("measured")
    expect(row).to_contain_text("212 W")


def test_10_settings_agents_and_layout_at_every_viewport(page, stack):
    page.goto(stack.url + "/#/settings/hosts")
    expect(page.get_by_text("Agent bundle")).to_be_visible()
    expect(page.get_by_text("token.create").first).to_be_visible()
    hid = api(page, "/api/hosts")[0]["id"]
    bad = []
    for vp, (w, h) in VIEWPORTS.items():
        page.set_viewport_size({"width": w, "height": h})
        for route in ROUTES + [f"hosts/{hid}"]:
            page.goto(f"{stack.url}/#/{route}")
            settle(page)
            page.wait_for_timeout(150)
            if (o := overflow(page)) > 1:
                bad.append(f"{vp}/{route}: {o}px")
        page.goto(f"{stack.url}/#/dashboard")
        page.wait_for_timeout(300)
        page.screenshot(path=str(ART / f"10-overview-{vp}.png"))
    page.set_viewport_size({"width": 1600, "height": 1000})
    assert not bad, "horizontal overflow: " + ", ".join(bad)


def test_11_reduced_motion(browser, stack):
    ctx = browser.new_context(viewport={"width": 1440, "height": 900}, reduced_motion="reduce")
    pg = ctx.new_page()
    pg.set_default_timeout(20000)
    _watch_console(pg)
    login(pg, stack.url)
    longest = """() => { const sec = v => Math.max(...v.split(',').map(x => x.trim().endsWith('ms') ? parseFloat(x) / 1000 : parseFloat(x) || 0));
        let a = 0, t = 0; for (const e of document.querySelectorAll('*')) { const s = getComputedStyle(e); a = Math.max(a, sec(s.animationDuration)); t = Math.max(t, sec(s.transitionDuration)); }
        return {a, t}; }"""
    for route in ("dashboard", "hosts", "runner", "results", "purchase"):
        pg.goto(f"{stack.url}/#/{route}")
        pg.wait_for_timeout(300)
        d = pg.evaluate(longest)
        assert d["a"] <= 0.001 and d["t"] <= 0.001, f"{route}: motion not collapsed {d}"
    pg.goto(f"{stack.url}/#/hosts")
    pg.click("#add")
    expect(pg.locator("dialog.dialog")).to_be_visible()
    pg.keyboard.press("Escape")
    assert pg.locator("dialog.dialog").count() == 0
    ctx.close()


def test_12_revoke_from_ui_stops_agent(page, stack):
    hid = api(page, "/api/hosts")[0]["id"]
    page.goto(f"{stack.url}/#/hosts/{hid}")
    page.locator("[data-act=revoke]").click()
    page.locator("dialog [data-yes]").click()
    expect(page.locator("#main")).to_contain_text("Revoked", timeout=10000)
    stack.agent.wait(90)
    assert stack.agent.returncode == 3, "a revoked agent exits with code 3 (not restarted by systemd)"
    assert len(api(page, "/api/runs?limit=50")) >= 5, "history is kept"


def test_12b_page_left_open_across_a_deploy_reloads(page, stack):
    """A tab opened before a deploy keeps the old scripts (single-page app). When the server's UI fingerprint changes the
    page says so, and the next navigation reloads it, so nobody keeps composing runs with a stale Run page."""
    page.goto(stack.url + "/#/results")
    expect(page.locator("#main h1")).to_be_visible()
    page.evaluate("window.__beforeDeploy = true")

    def deployed(route):
        resp = route.fetch()
        body = resp.json()
        body["ui"] = "redeployed"
        route.fulfill(response=resp, json=body)
    page.route("**/api/activity", deployed)
    try:
        expect(page.locator(".toast", has_text="BenchLab has been updated")).to_be_visible(timeout=20000)
        page.evaluate("location.hash = '#/runner'")
        page.wait_for_function("window.__beforeDeploy === undefined", timeout=15000)   # a real reload, not a re-render
        expect(page.locator("#main h1")).to_be_visible()
        assert page.evaluate("location.hash") == "#/runner"
    finally:
        page.unroute("**/api/activity")


def test_13_no_console_errors(page, stack):
    """Every console error across the module except the expected ones: 401s from the auth probe and the deliberate
    wrong-password attempt, and connection failures during the deliberate server outage in test_08."""
    def expected(i, kind, text, url):
        if kind == "console" and "401" in text and url.rstrip("/").endswith(("/api/auth/me", "/api/auth/login")):
            return True
        return kind == "console" and ("ERR_CONNECTION_REFUSED" in text or "Failed to load resource" in text) and any(a <= i < b for a, b in OUTAGE)
    unexpected = [(k, t, u) for i, (k, t, u) in enumerate(CONSOLE) if not expected(i, k, t, u)]
    assert not unexpected, unexpected
