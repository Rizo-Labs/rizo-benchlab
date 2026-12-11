"""GPU benchmarks (2.7.0): the native compute helper (gpubench, OpenCL), GPU identification, the catalogue and dispatch
rules, and browser-measured rendering results.

No GPU is needed: the helper is run against tests/fixtures/fakecl.c, a stand-in OpenCL runtime that executes the fixed
kernels on the CPU and can present software, unified-memory, discrete, faulty and uncompilable devices.
"""
import json
import os
import platform
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from benchcore import benchmarks as b
from benchcore import gpu
from benchcore.runner import ALLOWED_TOOLS, NATIVE_TOOLS, Skipped, ToolError
from benchlab import scheduler
from tests.conftest import FakeAgent, fake_inventory, issue_token

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "benchcore" / "native" / "gpubench.c"
MINGW = shutil.which("x86_64-w64-mingw32-gcc-posix") or shutil.which("x86_64-w64-mingw32-gcc")
linux = pytest.mark.skipif(platform.system() != "Linux" or not shutil.which("gcc"), reason="needs Linux + gcc")
WARN = ["-O2", "-Wall", "-Wextra", "-Werror"]
GPU_TESTS = ["gpu.compute", "gpu.memory", "gpu.sustained"]


@pytest.fixture(scope="module")
def helper(tmp_path_factory):
    d = tmp_path_factory.mktemp("gpubench")
    subprocess.run(["gcc", *WARN, "-o", str(d / "gpubench"), str(SRC), "-lm", "-ldl"], check=True)
    subprocess.run(["gcc", *WARN, "-shared", "-fPIC", "-o", str(d / "libOpenCL.so.1"), str(ROOT / "tests" / "fixtures" / "fakecl.c")], check=True)
    return d


def _run(helper, devices, *args):
    env = {"FAKECL_DEVICES": devices, "LD_LIBRARY_PATH": str(helper), "PATH": "/usr/bin:/bin"}
    p = subprocess.run([str(helper / "gpubench"), *map(str, args)], capture_output=True, text=True, env=env, timeout=120)
    return p.returncode, (json.loads(p.stdout.strip().splitlines()[-1]) if p.stdout.strip() else None), p.stderr


class _Ctx:
    """Runs the real helper against the fake runtime, like the agent's Ctx.exec."""

    def __init__(self, helper, devices, cfg, policy=None):
        self.helper, self.devices, self.cfg, self.notes, self.calls = helper, devices, cfg, [], []
        self.policy, self.host = policy or {"max_mem_mb": 4096, "min_free_mem_mb": 64}, {"platform": "linux"}

    def exec(self, argv, timeout, merge_stderr=False, prefix=None):
        self.calls.append(argv)
        rc, r, err = _run(self.helper, self.devices, *argv[1:])
        if rc:
            raise ToolError(f"gpubench exited {rc}: {err or json.dumps(r)}")
        return json.dumps(r), err

    def status(self, msg):
        pass

    def note(self, msg):
        self.notes.append(msg)


# ------------------------------------------------------------------ the helper
@linux
def test_helper_lists_devices_and_marks_software_ones(helper):
    rc, r, _ = _run(helper, "cpu,llvmpipe,unified,discrete", "list")
    d = r["devices"]
    assert rc == 0 and r["status"] == "ok" and [x["index"] for x in d] == [0, 1, 2, 3]
    assert [x["software"] for x in d] == [True, True, False, False]
    assert d[0]["software_reason"] == "OpenCL CPU device" and d[1]["software_reason"] == "llvmpipe" and d[1]["type"] == "gpu"
    assert d[2]["unified_memory"] and not d[3]["unified_memory"] and d[3]["memory_bytes"] == 1 << 30
    assert d[2]["name"] == 'Fake "Integrated" GPU', "names are JSON-escaped, not truncated"
    assert d[3]["driver"] == "1.2.3" and d[3]["platform"] == "FakeCL" and d[3]["device_version"] == "OpenCL 3.0 Fake"


@linux
@pytest.mark.parametrize("devices,want,index,why", [
    ("cpu,unified,discrete", -1, 2, "automatic: first GPU with its own memory"),
    ("llvmpipe,unified", -1, 1, "automatic: first GPU (shares host memory)"),
    ("unified,discrete", 0, 0, "selected by index"),
    ("discrete,cpu", 1, 1, "selected by index"),          # a software device runs only when chosen, and says so
])
def test_device_selection_is_explicit_and_never_picks_software_by_itself(helper, devices, want, index, why):
    rc, r, _ = _run(helper, devices, "compute", 1, want)
    assert rc == 0 and r["status"] == "ok" and r["device"]["index"] == index and r["selection"] == why
    assert r["verified"] is True and r["int_ops"]["median"] > 0 and r["fp_flops"]["median"] > 0
    assert r["devices_seen"] == len(devices.split(","))


@linux
@pytest.mark.parametrize("devices,args,reason", [
    ("", ("compute", 1, -1), "lists no device"),
    ("cpu,llvmpipe", ("compute", 1, -1), "no hardware GPU"),
    ("discrete", ("memory", 1, 5, 0), "index does not exist"),
])
def test_a_machine_that_cannot_run_the_test_is_a_result_not_a_failure(helper, devices, args, reason):
    rc, r, _ = _run(helper, devices, *args)
    assert rc == 0 and r["status"] == "unavailable" and reason in r["reason"]


@linux
def test_no_opencl_runtime_is_reported_cleanly(helper, tmp_path):
    exe = tmp_path / "gpubench"
    shutil.copy(helper / "gpubench", exe)
    # an empty library path and a loader that cannot find libOpenCL: the helper must still start and answer
    p = subprocess.run([str(exe), "compute", "1", "-1"], capture_output=True, text=True,
                       env={"LD_LIBRARY_PATH": str(tmp_path), "PATH": "/usr/bin:/bin", "OCL_ICD_VENDORS": str(tmp_path)})
    r = json.loads(p.stdout.strip().splitlines()[-1])
    assert p.returncode == 0 and r["status"] == "unavailable"


@linux
def test_wrong_results_and_compiler_failures_fail_the_test(helper):
    rc, r, _ = _run(helper, "wrong", "compute", 1, -1)
    assert rc == 1 and r["status"] == "error" and "wrong results" in r["reason"]
    rc, r, _ = _run(helper, "wrong", "memory", 1, -1, 16)
    assert rc == 1 and "wrong data" in r["reason"]
    rc, r, _ = _run(helper, "badcopy", "memory", 1, -1, 16)
    assert rc == 1 and r["status"] == "error" and "wrong data" in r["reason"]
    rc, r, _ = _run(helper, "nobuild", "compute", 1, -1)
    assert rc == 1 and r["cl_error"] == -11 and "fake compiler" in r["reason"]


@linux
@pytest.mark.parametrize("args", [(), ("compute",), ("compute", 0, -1), ("compute", 61, -1), ("compute", 1, 32), ("compute", 1, -2),
                                  ("memory", 1, -1), ("memory", 1, -1, 5000), ("sustained", 4, -1), ("sustained", 301, -1),
                                  ("list", 1), ("run", "sh", "-c"), ("compute", 1, -1, "extra")])
def test_helper_is_not_a_command_interpreter(helper, args):
    rc, r, err = _run(helper, "discrete", *args) if args else (subprocess.run([str(helper / "gpubench"), "x"]).returncode, None, "")
    assert rc == 2 and r is None


@linux
@pytest.mark.skipif(not MINGW, reason="needs gcc-mingw-w64-x86-64-posix")
def test_helper_cross_compiles_for_windows_and_needs_only_system_dlls(tmp_path):
    exe = tmp_path / "gpubench.exe"
    subprocess.run([MINGW, *WARN, "-march=x86-64-v2", "-static", "-o", str(exe), str(SRC), "-lm"], check=True)
    assert exe.read_bytes()[:2] == b"MZ"
    objdump = shutil.which("x86_64-w64-mingw32-objdump")
    if objdump:
        out = subprocess.run([objdump, "-p", str(exe)], capture_output=True, text=True, check=True).stdout
        dlls = {l.split(":")[1].strip().upper() for l in out.splitlines() if "DLL Name" in l}
        assert dlls <= {"KERNEL32.DLL", "MSVCRT.DLL"}, "OpenCL.dll is loaded at run time, never imported: " + str(dlls)
    assert "LOAD_LIBRARY_SEARCH_SYSTEM32" in SRC.read_text(), "OpenCL.dll is taken from System32 only"


@linux
def test_linux_helper_is_dynamic_and_starts_on_every_supported_glibc(helper):
    out = subprocess.run(["objdump", "-T", str(helper / "gpubench")], capture_output=True, text=True, check=True).stdout
    versions = sorted({tuple(map(int, v.split("_")[1].split("."))) for v in __import__("re").findall(r"GLIBC_[0-9.]+", out)})
    assert versions[-1] <= (2, 34), f"needs glibc {versions[-1]}: Debian 12 and Ubuntu 22.04 would refuse to start it"
    needed = subprocess.run(["objdump", "-p", str(helper / "gpubench")], capture_output=True, text=True).stdout
    assert "libOpenCL" not in needed, "the OpenCL runtime is optional: it is opened at run time"


def test_bundles_build_and_ship_gpubench():
    lx = (ROOT / "scripts" / "build-agent-bundle.sh").read_text()
    assert '-o "$S/bin/gpubench"' in lx and '-o "$WS/bin/gpubench.exe"' in lx and "GLIBC_2.34" in lx
    assert '-o "$W/stage/bin/gpubench"' in (ROOT / "scripts" / "build-agent-macos-bundle.sh").read_text()
    assert '"$REL.tmp/bin/gpubench"' in (ROOT / "agent" / "install.sh").read_text()
    assert "gpubench" in ALLOWED_TOOLS and "gpubench" in NATIVE_TOOLS


# ------------------------------------------------------------------ catalogue tests on the real helper
@linux
def test_gpu_tests_on_the_real_helper(helper):
    ctx = _Ctx(helper, "cpu,unified", {"duration": 1, "gpu_device": -1})
    r = b.t_gpu_compute(ctx)
    m = {x["key"]: x for x in r["metrics"]}
    assert set(m) == {"gpu_int_ops", "gpu_fp_flops", "gpu_int_cv", "gpu_fp_cv"} and m["gpu_int_ops"]["value"] > 1e6
    assert m["gpu_fp_cv"]["hib"] is False and m["gpu_fp_cv"]["unit"] == "%"
    p = r["params"]
    assert p["device"] == 'Fake "Integrated" GPU' and p["device_index"] == 1 and p["api"] == "OpenCL" and p["driver"] == "1.2.3"
    assert p["software"] is False and p["unified_memory"] is True and p["devices_seen"] == 2
    assert any("shares host memory" in n for n in ctx.notes)
    assert ctx.calls[0] == ["gpubench", "compute", "1", "-1"]
    mem = b.t_gpu_memory(_Ctx(helper, "discrete", {"duration": 1, "gpu_device": 0}, {"max_mem_mb": 96, "min_free_mem_mb": 1}))
    mm = {x["key"]: x["value"] for x in mem["metrics"]}
    assert set(mm) == {"gpu_triad_mbs", "gpu_copy_mbs", "gpu_h2d_mbs", "gpu_d2h_mbs"} and all(v > 10 for v in mm.values())
    assert mem["params"]["array_bytes"] == 16 << 20, "all five arrays fit within the 96 MiB budget"


@linux
def test_gpu_memory_respects_device_limits_and_low_budget(helper):
    rc, r, _ = _run(helper, "discrete", "memory", 1, -1, 256)
    assert rc == 0 and r["array_bytes"] == 128 << 20
    rc, r, _ = _run(helper, "tiny", "memory", 1, -1, 16)
    assert rc == 0 and r["status"] == "unavailable" and "device memory limits" in r["reason"]
    with pytest.raises(Skipped, match="memory budget"):
        b.t_gpu_memory(_Ctx(helper, "unified", {"duration": 1}, {"max_mem_mb": 79, "min_free_mem_mb": 1}))


@linux
def test_software_device_runs_only_by_index_and_is_labelled(helper):
    with pytest.raises(Skipped, match="no hardware GPU"):
        b.t_gpu_compute(_Ctx(helper, "cpu", {"duration": 1, "gpu_device": -1}))
    ctx = _Ctx(helper, "cpu", {"duration": 1, "gpu_device": 0})
    r = b.t_gpu_compute(ctx)
    assert r["params"]["software"] is True and any("measures the CPU" in n for n in ctx.notes)


@linux
def test_failures_and_small_budgets_do_not_produce_numbers(helper):
    with pytest.raises(ToolError):
        b.t_gpu_compute(_Ctx(helper, "wrong", {"duration": 1, "gpu_device": -1}))
    with pytest.raises(Skipped, match="memory budget"):
        b.t_gpu_memory(_Ctx(helper, "discrete", {"duration": 1}, {"max_mem_mb": 32, "min_free_mem_mb": 1}))


def test_sustained_summary_and_bounds(monkeypatch):
    pts = [{"x": i + 1, "flops": 100.0} for i in range(10)] + [{"x": i + 11, "flops": 80.0} for i in range(10)]
    s = b.sustained_summary(pts)
    assert s["start"] == 100 and s["end"] == 80 and s["ratio_pct"] == 80 and s["lowest_pct"] == 80
    assert [b.sustained_seconds({"duration": d}) for d in (1, 5, 15, 60)] == [30, 30, 90, 300]

    class C:
        cfg, notes = {"duration": 5, "gpu_device": -1}, []
        note = notes.append

        def exec(self, argv, timeout):
            assert argv == ["gpubench", "sustained", "30", "-1"]
            pts_ = [{"t": float(i + 1), "flops": 100.0 if i < 15 else 70.0} for i in range(31)]   # the 31st window overshoots
            return json.dumps({"gpubench": 1, "mode": "sustained", "status": "ok", "verified": True, "api": "OpenCL", "window_s": 1,
                               "dispatches": 200, "points": pts_, "selection": "x", "device": {"index": 0, "name": "G"}}), ""
    r = b.t_gpu_sustained(C())
    assert len(r["series"]["sustained"]["points"]) == 30 and r["params"]["seconds"] == 30
    m = {x["key"]: x["value"] for x in r["metrics"]}
    assert m["gpu_sustained_ratio"] == 70 and any("thermal" in n for n in C.notes)


@pytest.mark.parametrize("out", ["", "not json", '{"gpubench":2,"mode":"compute","status":"ok"}',
                                 '{"gpubench":1,"mode":"memory","status":"ok","verified":true,"device":{}}',
                                 '{"gpubench":1,"mode":"compute","status":"ok","verified":false,"device":{}}',
                                 '{"gpubench":1,"mode":"compute","status":"error","reason":"x"}', '[1]'])
def test_parse_gpubench_refuses_anything_else(out):
    with pytest.raises(ToolError):
        b.parse_gpubench(out, "compute")


# ------------------------------------------------------------------ catalogue and limits
def test_catalogue_keeps_compute_and_rendering_apart_and_browser_tests_off_agents():
    assert [t for t in b.TESTS if b.TESTS[t]["category"] == "gpu"] == GPU_TESTS
    assert all(b.TESTS[t]["tool"] == "gpubench" and b.TESTS[t]["advertised"] and b.TESTS[t]["since"] == "2.7.0" for t in GPU_TESTS)
    web = [t for t, v in b.TESTS.items() if v.get("browser")]
    assert web == list(b.BROWSER_TESTS) and all(b.TESTS[t]["category"] == "browser" and b.TESTS[t]["fn"] is None for t in web)
    for plat in b.PLATFORMS:                      # every platform's agent can run compute; none can be sent a browser test
        ids = b.platform_test_ids(plat)
        assert set(GPU_TESTS) <= set(ids) and not set(web) & set(ids)
    assert not set(web) & set(b.agent_tests()) and set(GPU_TESTS) <= set(b.agent_tests())
    with pytest.raises(ValueError, match="runs in a browser"):
        b.validate_config({"tests": ["web.render.pacing"]}, ncpu_limit=4)
    for name, (cfg, _) in b.BUILTIN_PROFILES.items():
        assert not set(web) & set(cfg["tests"]), name
        assert (name == "gpu-compute") == bool(set(GPU_TESTS) & set(cfg["tests"])), f"{name}: GPU tests are opt-in"
    assert b.CATALOGUE_VERSION == 6


def test_gpu_device_is_a_bounded_key_older_agents_are_never_sent():
    cfg = b.validate_config({"tests": ["gpu.compute"], "gpu_device": 2}, ncpu_limit=4)
    assert cfg["gpu_device"] == 2 and b.validate_config({"tests": ["cpu.native"]}, ncpu_limit=4)["gpu_device"] == -1
    for bad in (-2, 32, 1.5, True, "0"):
        with pytest.raises(ValueError, match="gpu_device"):
            b.validate_config({"tests": ["gpu.compute"], "gpu_device": bad}, ncpu_limit=4)
    assert "gpu_device" in b.agent_limits((2, 7, 0)) and "gpu_device" not in b.agent_limits((2, 6, 1))
    assert "sto_jobs" in b.agent_limits((2, 6, 1))
    h = {"agent_version": "2.6.1"}
    assert "gpu_device" not in scheduler.agent_config(cfg, h) and scheduler.agent_config(cfg, {"agent_version": "2.7.0"})["gpu_device"] == 2
    assert b.host_tests("windows", [])[1]["gpu.compute"] == "not offered by this host's agent version"
    assert b.host_tests("linux", None)[1]["gpu.compute"] == "needs agent 2.7.0 or later"
    assert b.host_tests("linux", None)[1]["cpu.native"] == "needs agent 2.6.0 or later"
    assert "web.render.pacing" not in b.host_tests("linux", None)[1], "browser tests are not 'unavailable' on a host: they are not agent tests"


def test_agent_advertises_gpu_tests_only_with_the_helper(tmp_path, monkeypatch):
    monkeypatch.setattr(b, "PLATFORM", "linux")
    for n in NATIVE_TOOLS - {"gpubench", "macbench"}:
        (tmp_path / n).write_text("#!/bin/sh\n")
        (tmp_path / n).chmod(0o755)
    assert not set(GPU_TESTS) & set(b.advertised_tests(tmp_path))
    (tmp_path / "gpubench").write_text("#!/bin/sh\n")
    (tmp_path / "gpubench").chmod(0o755)
    assert set(GPU_TESTS) <= set(b.advertised_tests(tmp_path))


def test_policy_default_never_enables_gpu_and_the_installer_flag_does():
    from rizobench_agent.policy import CLASSES, render_default
    for k in CLASSES:
        assert "gpu" not in [l for l in render_default(k).splitlines() if l.startswith("allowed_categories")][0]
        line = [l for l in render_default(k, gpu=True).splitlines() if l.startswith("allowed_categories")][0]
        assert line.endswith(",gpu")
    sh = (ROOT / "agent" / "install.sh").read_text()
    assert "--gpu) GPU=yes" in sh and "PrivateDevices=no" in sh and "DevicePolicy=closed" in sh and "--no-gpu" in sh
    unit = (ROOT / "agent" / "systemd" / "rizobench-agent.service").read_text()
    assert "PrivateDevices=yes" in unit, "without --gpu the agent sees no devices at all"


# ------------------------------------------------------------------ identification
def _fake_sys(root, cards):
    for i, (vid, did, driver, slot, render) in enumerate(cards):
        dev = root / "devices" / slot
        (dev / "drm").mkdir(parents=True)
        (dev / "vendor").write_text(vid + "\n")
        (dev / "device").write_text(did + "\n")
        (root / "drivers" / driver).mkdir(parents=True, exist_ok=True)
        (dev / "driver").symlink_to(root / "drivers" / driver)
        if render:
            (dev / "drm" / f"renderD{128 + i}").mkdir()
        (root / "class" / "drm").mkdir(parents=True, exist_ok=True)
        (root / "class" / "drm" / f"card{i}").mkdir()
        (root / "class" / "drm" / f"card{i}" / "device").symlink_to(dev)
        (root / "class" / "drm" / f"card{i}-HDMI-A-1").mkdir()       # a connector, not an adapter
    (root / "module" / "nvidia").mkdir(parents=True)
    (root / "module" / "nvidia" / "version").write_text("595.99.02\n")


@linux
def test_linux_adapters_tell_gpus_from_virtual_and_management_adapters(tmp_path):
    _fake_sys(tmp_path, [("0x1234", "0x1111", "bochs-drm", "0000:00:01.0", False), ("0x10de", "0x1eb0", "nvidia", "0000:01:00.0", True),
                         ("0x8086", "0x56a5", "i915", "0000:da:00.0", True), ("0x102b", "0x0536", "mgag200", "0000:03:00.0", False)])
    lspci = ('00:01.0 "VGA compatible controller" "" "Device 1111" -r02 "Red Hat, Inc." "Device 1100"\n'
             '0000:01:00.0 "VGA compatible controller" "NVIDIA Corporation" "TU104GL [Quadro RTX 5000]" -ra1 "Dell" "Device 12d0"\n'
             'da:00.0 "VGA compatible controller" "Intel Corporation" "DG2 [Arc A380]" -r05 "" ""\n')
    a = gpu.linux_adapters(str(tmp_path), lspci)
    assert [x["kind"] for x in a] == ["virtual", "gpu", "gpu", "bmc"]
    assert a[1]["name"] == "NVIDIA TU104GL [Quadro RTX 5000]" and a[1]["driver"] == "nvidia" and a[1]["driver_version"] == "595.99.02"
    assert a[2]["name"] == "Intel DG2 [Arc A380]" and a[2]["driver_version"].startswith("in-kernel (") and a[2]["vendor_id"] == 0x8086
    assert a[2]["render_node"] == "/dev/dri/renderD130" and a[0]["render_node"] is None
    assert a[3]["name"] == "Matrox device 0536", "no lspci name: the PCI ids are shown, nothing is guessed"
    sec = gpu.section({"adapters": a, "compute": {"status": "unavailable", "reason": "no OpenCL runtime is installed on this machine", "devices": []}})
    facts = {f["label"]: f for f in sec["facts"]}
    assert facts["Hardware GPUs"]["value"] == "2" and "virtual display adapter" in facts["Adapter 0"]["note"]
    assert facts["Compute devices (OpenCL)"]["source"] == "unavailable" and "--gpu" in facts["Compute devices (OpenCL)"]["note"]
    assert gpu.summary(sec["raw"]) == {"gpus": [a[1]["name"], a[2]["name"]], "gpu_compute": [],
                                       "gpu_compute_reason": "no OpenCL runtime is installed on this machine"}


def test_macos_and_windows_adapters_parse_what_the_system_reports():
    prof = json.dumps({"SPDisplaysDataType": [{"_name": "Apple M4", "sppci_model": "Apple M4", "spdisplays_vendor": "sppci_vendor_Apple (0x106b)",
                                               "sppci_cores": "10", "spdisplays_mtlgpufamilysupport": "spdisplays_metal4", "sppci_bus": "spdisplays_builtin"}]})
    m = gpu.macos_adapters(prof)
    assert m == [{"name": "Apple M4", "vendor": "Apple", "vendor_id": 0x106b, "device_id": None, "driver": "macOS graphics driver (metal4)",
                  "driver_version": None, "kind": "gpu", "memory_bytes": None, "cores": 10, "bus": "builtin"}]
    assert gpu.macos_adapters("not json") == [] and gpu.macos_adapters("{}") == []
    w = gpu.windows_adapter({"DriverDesc": "Intel(R) Iris(R) Xe Graphics", "DriverVersion": "31.0.101.5186", "ProviderName": "Intel Corporation",
                             "MatchingDeviceId": r"PCI\VEN_8086&DEV_9A49", "HardwareInformation.qwMemorySize": 1 << 30, "DriverDate": "1-2-2026"})
    assert w["vendor"] == "Intel" and w["vendor_id"] == 0x8086 and w["device_id"] == 0x9a49 and w["kind"] == "gpu"
    assert w["driver_version"] == "31.0.101.5186" and w["memory_bytes"] == 1 << 30
    assert gpu.windows_adapter({"DriverDesc": "Microsoft Basic Render Driver"})["kind"] == "virtual"
    assert gpu.windows_adapter({"DriverDesc": "Microsoft Remote Display Adapter"})["kind"] == "virtual"
    assert gpu.windows_adapter({"DriverDesc": "Matrox G200eW3", "MatchingDeviceId": r"pci\ven_102b&dev_0536"})["kind"] == "bmc"
    assert gpu.windows_adapter({"InfPath": "x"}) is None


@pytest.mark.parametrize("name,soft", [("ANGLE (Google, Vulkan 1.3.0 (SwiftShader Device (Subzero)), SwiftShader driver)", "swiftshader"),
                                       ("llvmpipe (LLVM 19.1.7, 256 bits)", "llvmpipe"), ("Microsoft Basic Render Driver", "basic render"),
                                       ("ANGLE (Intel, Mesa Intel(R) UHD Graphics 605 (GLK 3), OpenGL 4.6)", None),
                                       ("ANGLE (Apple, ANGLE Metal Renderer: Apple M4, Unspecified Version)", None),
                                       ("ANGLE (NVIDIA, NVIDIA Quadro RTX 5000 Direct3D11 vs_5_0 ps_5_0, D3D11)", None)])
def test_software_renderers_are_recognised_by_name(name, soft):
    assert gpu.is_software_renderer(name) == soft


@linux
def test_inventory_gains_a_gpu_section_without_changing_the_fingerprint(helper, monkeypatch):
    from benchcore import inventory
    monkeypatch.setenv("FAKECL_DEVICES", "discrete")
    monkeypatch.setenv("LD_LIBRARY_PATH", str(helper))
    monkeypatch.setattr(gpu, "_run", lambda argv, timeout=10, env=None: subprocess.run(argv, capture_output=True, text=True).stdout)
    ran = []
    real = gpu._run
    monkeypatch.setattr(gpu, "_run", lambda argv, timeout=10, env=None: (ran.append(argv[0]), real(argv, timeout, env))[1])
    off = inventory.collect(bin_dir=helper)                  # policy without the gpu category: the helper is never started
    assert not any("gpubench" in a for a in ran), "an agent not asked to touch the GPU must not load an OpenCL runtime"
    assert off["summary"]["gpu_compute"] == [] and off["summary"]["gpu_compute_reason"] == gpu.NOT_ENABLED
    assert [s["title"] for s in off["sections"]][-1] == "GPU", "adapters are still identified"
    monkeypatch.setattr(gpu, "_run", lambda argv, timeout=10, env=None: subprocess.run(argv, capture_output=True, text=True).stdout)
    inv = inventory.collect(bin_dir=helper, gpu_enabled=True)
    assert [s["title"] for s in inv["sections"]][-1] == "GPU" and len(inv["sections"]) == 6
    assert inv["summary"]["gpu_compute"] == ["Fake Discrete GPU"] and "gpus" in inv["summary"]
    assert not any("gpu" in k for k in inv["fingerprint"]), "a driver update must not read as a hardware change"
    none = inventory.collect(gpu_enabled=True)
    assert none["summary"]["gpu_compute"] == [] and "not part of this agent" in none["summary"]["gpu_compute_reason"]
    for f in ("rizobench_agent/__main__.py", "rizobench_agent/executor.py"):          # every agent call site passes the policy's answer
        src = (ROOT / f).read_text()
        assert src.count("inventory.collect(") == src.count('gpu_enabled="gpu" in')


# ------------------------------------------------------------------ server: dispatch
def _gpu_inventory(devices):
    inv = fake_inventory(8, "gpuhost")
    info = {"adapters": [], "compute": {"status": "ok", "reason": "" if devices else "the OpenCL runtime lists no device",
                                        "devices": [{"index": i, "name": n, "type": "gpu", "software": False} for i, n in enumerate(devices)]}}
    inv["sections"].append({"title": "GPU", "facts": [], "raw": info})
    inv["summary"].update(gpu.summary(info))
    return inv


def _enroll_gpu(c, devices, categories=("cpu", "memory", "storage", "gpu"), version="2.7.0", name="gpuhost"):
    tok, _ = issue_token(c, name=name, classification="standalone")
    pol = {"classification": "standalone", "production": False, "max_workers": 8, "allow_saturation": True, "allowed_categories": list(categories),
           "max_storage_mb": 2048, "max_mem_mb": 4096, "max_job_seconds": 3600, "scratch": {"default": "/var/lib/x"},
           "tests": b.platform_test_ids("linux")}
    e = c.post("/api/agent/v1/enroll", json={"token": tok, "agent_version": version, "protocol": 1, "hostname": name,
                                             "inventory": _gpu_inventory(devices), "policy": pol, "machine_hash": "m" + name})
    assert e.status_code == 200, e.text
    j = e.json()
    a = FakeAgent(c, j["agent_id"], j["secret"], j["host_id"])
    assert a.poll(agent_version=version, policy=pol).status_code == 200
    return a


def test_gpu_tests_are_dispatched_only_where_policy_and_hardware_allow(authed, bundle):
    ok = _enroll_gpu(authed, ["Quadro RTX 5000", "Arc A380"])
    lim = authed.get(f"/api/hosts/{ok.host_id}").json()["limits"]
    assert "gpu" in lim["categories"] and not set(GPU_TESTS) & set(lim["unavailable"])
    r = authed.post("/api/runs", json={"profile": "gpu-compute", "host_ids": [ok.host_id], "overrides": {"gpu_device": 1}})
    assert r.status_code == 200, r.text
    job = ok.poll(agent_version="2.7.0").json()["job"]
    assert job["config"]["tests"] == GPU_TESTS and job["config"]["gpu_device"] == 1
    bad = authed.post("/api/runs", json={"profile": "gpu-compute", "host_ids": [ok.host_id], "overrides": {"gpu_device": 2}})
    assert bad.status_code == 422 and "GPU device 2 is not in this host's compute device list" in bad.text and "1: Arc A380" in bad.text
    stray = authed.post("/api/runs", json={"profile": "quick", "host_ids": [ok.host_id], "overrides": {"gpu_device": 0}})
    assert stray.status_code == 422 and "no GPU test" in stray.text

    closed = _enroll_gpu(authed, ["Quadro RTX 5000"], categories=("cpu", "memory", "storage"), name="closed")
    lim = authed.get(f"/api/hosts/{closed.host_id}").json()["limits"]
    assert lim["unavailable"]["gpu.compute"] == "gpu tests are disabled by the agent's local policy"
    r = authed.post("/api/runs", json={"profile": "gpu-compute", "host_ids": [closed.host_id]})
    assert r.status_code == 422 and "gpu tests are disabled on this host" in r.text

    nogpu = _enroll_gpu(authed, [], name="nogpu")
    lim = authed.get(f"/api/hosts/{nogpu.host_id}").json()["limits"]
    assert lim["unavailable"]["gpu.memory"] == "no GPU compute device on this host: the OpenCL runtime lists no device"
    r = authed.post("/api/runs", json={"profile": "gpu-compute", "host_ids": [nogpu.host_id]})
    assert r.status_code == 422 and "no GPU compute device" in r.text and "upgrade the agent" not in r.text

    old = _enroll_gpu(authed, ["Quadro RTX 5000"], version="2.6.1", name="old")   # reports what it runs; 2.6.1 has no gpu tests
    assert old.poll(agent_version="2.6.1", policy={"allowed_categories": ["cpu", "memory", "storage", "gpu"], "max_workers": 8,
                                                  "tests": ["cpu.native"]}).status_code == 200
    assert authed.get(f"/api/hosts/{old.host_id}").json()["limits"]["unavailable"]["gpu.compute"] == "not offered by this host's agent version"


def test_catalogue_api_separates_agent_and_browser_tests(authed):
    cat = authed.get("/api/benchmarks").json()
    assert {t["category"] for t in cat["tests"]} == {"cpu", "memory", "storage", "gpu"} and not any(t["browser"] for t in cat["tests"])
    assert [t["id"] for t in cat["browser_tests"]] == list(b.BROWSER_TESTS) and cat["limits"]["gpu_device"] == [-1, 31]
    assert "gpu-compute" in {p["name"] for p in authed.get("/api/profiles").json()}
    r = authed.put("/api/profiles", json={"name": "sneaky", "config": {"tests": ["web.render.pacing"]}})
    assert r.status_code == 422


# ------------------------------------------------------------------ server: browser-measured results
def _browser_body(**over):
    env = {"user_agent": "Mozilla/5.0 Chrome/158", "browser": "Chrome 158", "os": "Linux", "secure_context": True,
           "screen": {"width": 1920, "height": 1080, "dpr": 1},
           "webgl": {"available": True, "version": "WebGL 2.0", "vendor": "Google Inc. (Intel)",
                     "renderer": "ANGLE (Intel, Mesa Intel(R) UHD Graphics 605 (GLK 3), OpenGL 4.6)", "max_texture": 16384},
           "webgpu": {"available": False, "reason": "this browser has no WebGPU"}, "software_rendering": False}
    now = time.time()
    tests = [{"test_id": "web.render.pacing", "status": "done", "started": now - 20, "finished": now - 5,
              "metrics": [{"key": "refresh_hz", "label": "Display refresh rate (detected)", "value": 60.0, "unit": "Hz"},
                          {"key": "frame_p95_ms", "label": "Frame interval, 95th percentile", "value": 16.9, "unit": "ms", "hib": False}],
              "series": {"ladder": {"x": "quads", "points": [{"x": 1000, "fps": 60}]}}, "params": {"canvas": "1280x720"}, "notes": []},
             {"test_id": "web.gpu.compute", "status": "skipped", "error": "WebGPU is not available in this browser"}]
    return {"device_name": "Wyse 5070 panel", "duration": 5, "power_preference": "default", "env": env, "tests": tests} | over


def test_browser_results_become_a_run_on_a_browser_only_device(authed):
    r = authed.post("/api/browser-runs", json=_browser_body(label="kiosk"))
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["status"] == "done" and j["host_created"] and j["software_rendering"] is False
    run = authed.get(f"/api/runs/{j['id']}").json()
    assert run["source"] == "browser" and run["profile"] == "browser" and run["host"] == "Wyse 5070 panel" and run["label"] == "kiosk"
    assert run["config"] == {"tests": ["web.render.pacing", "web.gpu.compute"], "duration": 5, "power_preference": "default"}
    by = {t["test_id"]: t for t in run["tests"]}
    assert by["web.render.pacing"]["category"] == "browser" and by["web.render.pacing"]["title"].startswith("Frame pacing")
    assert by["web.render.pacing"]["tool_version"] == b.WEBBENCH_VERSION and by["web.render.pacing"]["workload_v"] == 1
    assert by["web.gpu.compute"]["status"] == "skipped" and "WebGPU" in by["web.gpu.compute"]["error"]
    assert run["env"]["browser"]["webgl"]["renderer"].endswith("OpenGL 4.6)") and run["env"]["reported_by"] == "tester"
    assert run["env"]["tool_versions"] == {"browser": b.WEBBENCH_VERSION}
    h = authed.get(f"/api/hosts/{j['host_id']}").json()
    assert h["kind"] == "browser" and h["state"] == "browser"
    q = authed.post("/api/runs", json={"profile": "quick", "host_ids": [j["host_id"]]})
    assert q.status_code == 422 and "cannot run benchmarks" in q.text, "a browser-only device can never be sent a job"
    again = authed.post("/api/browser-runs", json=_browser_body()).json()
    assert again["host_id"] == j["host_id"] and not again["host_created"], "the same name is the same device"
    assert authed.get("/api/compare", params={"ids": f"{j['id']},{again['id']}"}).status_code == 200


def test_software_rendering_is_decided_by_the_server_and_written_on_the_result(authed):
    body = _browser_body()
    body["env"]["webgl"]["renderer"] = "ANGLE (Google, Vulkan 1.3.0 (SwiftShader Device (Subzero) (0x0000C0DE)), SwiftShader driver)"
    body["env"]["software_rendering"] = False                         # what the page claims is not what is stored
    j = authed.post("/api/browser-runs", json=body).json()
    assert j["software_rendering"] is True
    run = authed.get(f"/api/runs/{j['id']}").json()
    assert run["env"]["browser"]["software_rendering"] is True and run["env"]["browser"]["software_reason"] == "swiftshader"
    assert run["tests"][0]["notes"][0].startswith("Software rendering (swiftshader)")


def test_browser_results_can_belong_to_an_enrolled_host(authed, bundle):
    a = _enroll_gpu(authed, ["Arc A380"])
    j = authed.post("/api/browser-runs", json=_browser_body(host_id=a.host_id, device_name=None)).json()
    assert j["host_id"] == a.host_id and not j["host_created"]
    taken = authed.post("/api/browser-runs", json=_browser_body(device_name="gpuhost"))
    assert taken.status_code == 409 and "choose it from the list" in taken.text
    assert authed.post("/api/browser-runs", json=_browser_body(host_id=99999, device_name=None)).status_code == 404


@pytest.mark.parametrize("change,code", [
    ({"tests": [{"test_id": "cpu.native", "status": "done", "metrics": []}]}, 422),          # agent tests cannot be posted here
    ({"tests": [{"test_id": "web.canvas2d", "status": "done", "metrics": [{"key": "x", "value": float("1e16")}]}]}, 422),
    ({"tests": [{"test_id": "web.canvas2d", "status": "running"}]}, 422),
    ({"tests": [{"test_id": "web.canvas2d", "status": "skipped"}] * 2}, 422),
    ({"tests": []}, 422), ({"duration": 0}, 422), ({"power_preference": "turbo"}, 422),
    ({"device_name": "x"}, 422), ({"device_name": "<script>"}, 422),
    ({"tests": [{"test_id": "web.canvas2d", "status": "done", "metrics": [{"key": "c2d_redraws_s", "value": 1.0}],
                 "series": {"s": {"points": ["y" * 300000]}}}]}, 413),
])
def test_browser_results_are_validated_like_agent_results(authed, change, code):
    r = authed.post("/api/browser-runs", json=_browser_body(**change))
    assert r.status_code == code, r.text
    assert authed.get("/api/runs").json() == []


def test_browser_results_need_a_signed_in_user(client):
    assert client.post("/api/browser-runs", json=_browser_body()).status_code == 401


def test_compute_and_rendering_never_share_a_metric_or_a_headline():
    js = (ROOT / "static" / "js" / "lib" / "metrics.js").read_text()
    web = (ROOT / "static" / "js" / "lib" / "webbench.js").read_text()
    import re
    native = set(re.findall(r'metric\("(gpu_[a-z0-9_]+)"', (ROOT / "benchcore" / "benchmarks.py").read_text()))
    browser = set(re.findall(r'metric\("([a-z0-9_]+)"', web))
    assert native and browser and not native & browser
    assert all(k.startswith("gpu_") for k in native) and not any(k.startswith("gpu_") for k in browser)
    assert "score" not in web.lower().replace("underscore", "") and "gpu_score" not in js
    assert b.WEBBENCH_VERSION in web, "the page and the server agree on the workload version"
    assert sorted(re.findall(r'\{id: "(web\.[a-z0-9.]+)"', web)) == sorted(b.BROWSER_TESTS)
    for s in gpu.SOFTWARE_RENDERERS:
        assert f'"{s}"' in web, "the page warns about the same software renderers the server rejects as hardware"
