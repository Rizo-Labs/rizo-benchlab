# GPU benchmarks

BenchLab measures GPUs in two separate ways and keeps them separate.

| | Native compute | Browser rendering |
|---|---|---|
| What runs | Fixed OpenCL kernels on the GPU | Fixed WebGL2, Canvas 2D and WebGPU workloads |
| Where | The agent, through the `gpubench` helper | The **GPU** page, in the browser of the device being judged |
| Test ids | `gpu.compute`, `gpu.memory`, `gpu.sustained` | `web.render.*`, `web.canvas2d`, `web.transfer`, `web.gpu.*` |
| Needs | Agent 2.7.0, an OpenCL runtime, the `gpu` policy category | A browser with WebGL2. No agent. |
| Answers | How much arithmetic and memory traffic the GPU sustains | How well this device draws a dashboard |

**There is no GPU score.** Compute and rendering use different hardware paths and different software stacks. A
device that is fast at one can be slow at the other, and a single number would hide that. The two families never
share a metric key and no view adds them together.

## Native compute

### What is measured

One C source, `benchcore/native/gpubench.c`, built for Linux, Windows and macOS. It loads OpenCL at run time, so it
builds without an SDK and starts on a machine that has no OpenCL at all.

| Test | Kernels | Figures |
|---|---|---|
| `gpu.compute` | xorshift32 integer rounds; four FP32 multiply-add chains (`x = x*a + b`) | ops/s, FLOP/s (two per step), variation between dispatches |
| `gpu.memory` | triad `a = b + s*c` and buffer copy in device memory; write and read of one array from host memory | MB/s for each |
| `gpu.sustained` | the FP32 kernel, continuously | FLOP/s per window, end ÷ start, lowest window ÷ start |

- **Work size.** Compute and sustained dispatches cover 2^20 work items. Calibration targets about 150 ms
  per dispatch. Drivers, concurrent workloads and power management can affect the actual duration.
- **Warm-up.** Two dispatches are discarded, so shader compilation and lazy allocation are not timed.
- **Timing.** Every dispatch ends with `clFinish` and is timed on the host's monotonic clock. On macOS the clock
  that stops during sleep is used.
- **Figures.** The median over dispatches. The best value and the variation (standard deviation ÷ mean) are recorded
  with it.
- **Correctness.** The integer kernel is checked exactly against the host for 16 work items. The FP32 chains converge
  to a known value, which is checked. Triad and device copy are spot-checked at four offsets each. The host transfer is checked byte for byte. A device
  that returns anything else fails the test. It does not get a number.
- **Memory.** Arrays are up to 128 MiB each, limited by the device's largest allocation, by an eighth of its memory
  and by the host's benchmark memory budget. The minimum budget is 80 MiB for three device arrays and two host arrays,
  including on GPUs with unified memory. Triad counts 12 bytes moved per element and copy counts 8, the STREAM
  convention used by the DRAM tests. Transfers use pageable host memory.
- **Sustained.** Six times the sample duration, never less than 30 s or more than 5 minutes. *Start* is the median of
  the first fifth of the windows and *end* the median of the last fifth. A result below 90 % carries a note.
  Temperatures are not recorded.

### Devices

`gpubench list` lists up to 32 devices in enumeration order across up to eight OpenCL platforms (16 devices per platform). That position is the device
index. The host's Hardware page shows the same list.

- A device is marked **software** when it is an OpenCL CPU device or its name contains a known software renderer
  (llvmpipe, pocl, SwiftShader and others).
- With `gpu_device = -1` (the default) the helper takes the first GPU that is not software, and prefers one with its
  own memory over one that shares host memory.
- A software device is never chosen automatically. It can be selected by index on hosts that also report a hardware GPU.
  The result labels it as software. A software-only host is unavailable for native GPU jobs.
- On a machine with several GPUs, set `gpu_device` on the Run page. The server refuses an index that is not in the
  host's list. Enumeration order can change after driver, runtime or hardware changes, and is resolved again for each
  test. Check the actual device recorded on every result before comparing results, especially on multi-GPU machines.
- Every result records the device name, vendor, driver version, OpenCL platform and device version, whether the
  memory is shared with the host, and how the device was chosen.

Mesa's OpenCL (rusticl) lists a GPU only when `RUSTICL_ENABLE` names its driver. The helper sets that variable for
its own process when it is unset. Nothing on the host is changed.

### When a test cannot run

A machine that cannot run a GPU test produces a *skipped* test with the reason, never a failure and never an
invented value:

- no OpenCL runtime is installed;
- the runtime lists no hardware GPU;
- the selected device index does not exist;
- the benchmark memory budget is too small for the transfer buffers.

The server refuses a missing device index or a host without a reported hardware GPU before dispatch.
If a device disappears later or the memory budget is insufficient at execution, the agent skips the test.
A kernel build error or a failed data check fails the test.

### Enabling GPU tests on a host

GPU tests are off everywhere until an administrator of that host turns them on. BenchLab never installs a driver or
a runtime and never changes GPU configuration. Until the policy allows the `gpu` category the agent does not run the
GPU helper at all, so it never loads an OpenCL runtime; it only lists the display adapters the operating system
already knows about.

1. **Policy.** Add `gpu` to `allowed_categories` in the host's `policy.conf` and restart the agent.
2. **Linux only: device access.** The agent's systemd unit hides every device. Install or upgrade the agent with
   `--gpu`. That writes a drop-in which shows the agent the DRM and NVIDIA character devices only and adds the
   `render` and `video` groups. `--upgrade --no-gpu` removes it. Load the GPU driver before installation.
   The installer reads the currently registered device classes. If a driver was missing, rerun
   `--upgrade --gpu` after loading it. An existing policy still needs the separate edit above.
3. **An OpenCL runtime for the GPU** must already be installed:
   - NVIDIA: part of the driver on Linux and Windows.
   - Intel on Linux: `intel-opencl-icd`, or Mesa's `mesa-opencl-icd` (rusticl).
   - Intel and AMD on Windows: part of the graphics driver.
   - macOS: part of the system.

### Comparing results

Compare only like with like. The OpenCL platform and the driver are part of the result. On the Arc A380 in the
table below, Mesa's rusticl gives a device-memory triad of about 10 GB/s, far below what the card's memory should
allow. The driver path is the likely reason, but that is not established: Intel's own runtime was not installed on
the test machine, so no second measurement exists to compare.

On a GPU that shares host memory (integrated graphics, Apple Silicon) the device-memory and transfer figures are
system-memory figures. The result carries a note saying so.

## Browser rendering

Open the **GPU** page on the device you want to judge, say which device it is, and press *Measure and save*. The
page runs the tests in that browser, with the GPU and driver that browser uses, and stores the result as a run. A
device without an agent, such as a wall panel, gets a *browser only* device record. It can hold results and can
never be sent a job.

| Test | What it does | Figures |
|---|---|---|
| `web.render.pacing` | A fixed scene drawn on screen with `requestAnimationFrame`, then a load ladder | Detected refresh rate; frame-interval median, 95th and 99th percentile; late frames; the largest scene held at the refresh rate |
| `web.render.throughput` | Unthrottled drawing into a 1920×1080 off-screen target | Blended fill rate (Mpixel/s), small-triangle rate (Mtriangle/s), scene frames/s |
| `web.canvas2d` | A chart scene drawn with the Canvas 2D API | Chart redraws per second at saturation |
| `web.transfer` | Texture upload and frame read-back, 2048×2048 RGBA | MB/s each way |
| `web.gpu.compute` | The native integer and FP32 kernels as WebGPU compute shaders | ops/s, FLOP/s |
| `web.gpu.memory` | WebGPU buffer copy, upload and read-back, 64 MiB | MB/s |
| `web.render.sustained` | The fill workload for 60 s (optional) | Fill rate per window, end ÷ start |

Method:

- **A browser draws asynchronously.** An off-screen batch counts as finished only when a one-pixel read-back
  returns, so every timed WebGL batch ends with one. WebGPU work is timed to `onSubmittedWorkDone`.
- **On-screen drawing is capped by the display.** A 60 Hz panel shows 60 frames per second however fast the GPU is.
  The pacing test therefore reports smoothness (interval percentiles and late frames) and the largest scene still
  drawn at the refresh rate. It does not report a frames-per-second throughput. The refresh rate is taken from an
  idle loop first.
- **Canvas 2D is measured without read-backs.** Frequent read-backs make browsers move a canvas to CPU drawing,
  which would change what is measured. The test doubles the redraws per frame until the browser can no longer
  present at the refresh rate, then counts redraws × frames. The figure includes the page's own drawing calls, as it
  does in a real dashboard.
- Batches are calibrated to about 150 ms, two are discarded, and figures are medians. Uploaded and read-back pixels
  and the WebGPU results are checked.
- **WebGPU needs a secure context** (HTTPS or localhost). Where the browser has none, the two WebGPU tests are
  skipped with the reason and the rest still run.
- The tab must stay visible. A hidden tab stops `requestAnimationFrame`, and the on-screen tests then fail with that
  reason.

### What the browser is drawing with

The page shows the renderer and API before anything runs, and every result records them: the WebGL renderer and
vendor strings, the WebGL version, the WebGPU adapter, the browser, and the screen size.

- **Software rendering.** A renderer named after a software rasteriser (SwiftShader, llvmpipe, Microsoft Basic
  Render Driver and others) draws on the CPU. The page warns before the run. The server decides this again from the
  renderer string, whatever the page reported, and writes it on every affected result.
- **Two GPUs.** *GPU preference* asks the browser for the high-performance or the low-power adapter. It is a
  request. The renderer actually used is what gets recorded.
- Some browsers hide the real renderer name. The result then says so.

The WebGPU compute figures are not interchangeable with the native ones. The kernels are the same arithmetic, but
the shader compiler, the bounds checks and the driver path differ. On the Apple M4 below, the browser reaches 1.02
TFLOP/s where the native helper reaches 1.79.

These results are reported by the page, signed in as a BenchLab user. They are validated for shape and size like
agent results and labelled *browser* wherever they are shown.

## Validation

The tables below record pre-release measurements from 10 December 2026. They predate the additional
device-copy spot checks and the tighter transfer-buffer budget. The original copy measurements are
indicative only. Multiple adapters and driver failures were exercised with a simulated OpenCL runtime.
A physical multi-GPU machine has not been qualified.

### Native compute: physically validated

Sample duration 5 s, sustained run 60 s.

| GPU | OpenCL platform, driver | Integer ops/s | FP32 FLOP/s | Triad GB/s | Copy GB/s | Host → device GB/s | Device → host GB/s | Sustained ÷ start |
|---|---|---|---|---|---|---|---|---|
| NVIDIA Quadro RTX 5000 (Linux guest, passed through) | NVIDIA CUDA, 595.99.02 | 1.24 × 10¹² | 5.76 × 10¹² | 376 | 363 | 4.0 | 3.8 | 99.2 % |
| Intel Arc A380 (Linux guest, passed through) | Mesa rusticl, 25.0.7 | 2.40 × 10¹¹ | 1.79 × 10¹² | 10.3 | 10.4 | 7.1 | 0.73 | 99.1 % |
| Apple M4, 10-core GPU (macOS 27.3) | Apple OpenCL 1.2 | 2.06 × 10¹¹ | 1.79 × 10¹² | 90.5 | 88.0 | 28.5 | 28.4 | 100.2 % |

- **Repeatability.** Three consecutive `gpu.compute` runs differed by 1.6 % on the Quadro (each run slightly lower
  than the last; temperatures were not recorded, so the cause is not known), 0.6 % on the A380 and 1.1 % on the M4.
  Variation between dispatches inside a run was under 0.5 % on the two Linux guests and 4 to 10 % on the M4, which
  was running other desktop applications at the time.
- **Through the catalogue.** The three tests were also run through the agent's own execution path on each machine
  (the catalogue functions, the execution context and, on macOS, the process supervisor), with the same results.
- **Service sandbox (Linux).** In a unit with the agent's sandbox as shipped, the helper reports that no device is
  visible. With the properties the `--gpu` drop-in adds, an unprivileged sandboxed process reached the Quadro and
  the A380 at the same speed as outside the sandbox.
- **Identification.** On both Linux guests the inventory lists the QEMU display adapter as virtual and the passed
  through card as the one hardware GPU, with its driver.

### Browser rendering: physically validated

| Device | Browser and renderer | Frame p95 | Late frames | Scene held at refresh | Fill Mpx/s | Scene frames/s | Canvas 2D redraws/s | WebGPU FP32 FLOP/s |
|---|---|---|---|---|---|---|---|---|
| Apple M4 | Chrome 158, headless; ANGLE Metal | 16.8 ms | 0 % | 64,000 quads | 30,115 | 963 | 5,424 | 1.02 × 10¹² |
| 20-vCPU guest, no GPU | Chromium 159, headless; SwiftShader (**software**, flagged) | 50.1 ms | 100 % | none | 510 | 14 | 47 | 7.8 × 10⁹ |

Headless Chrome has no physical display, so the M4's pacing figures show that the test works. They are not a
measurement of a panel. The software row is the automated test environment. It is there to show that software
rendering is detected, labelled and about sixty times slower at filling pixels.

### Not physically validated

| Hardware or platform | State |
|---|---|
| Integrated Intel graphics (for example UHD 605, Jasper Lake UHD, Iris Xe) | Not run, natively or in a browser. |
| Windows, any GPU | The helper cross-compiles cleanly and imports only system DLLs. It has **not been run on Windows**. OpenCL from the agent's service session is untested. |
| macOS agent service | The helper and the catalogue ran in a login session on the M4. They have not been run from the launchd agent. |
| AMD GPUs | Not run. Nothing in the code is vendor specific; AMD's Windows driver and Mesa's rusticl (`radeonsi`) both provide OpenCL. |
| On-screen pacing on a real display | Not run. Both browser measurements were headless, so the pacing logic has only seen a virtual 60 Hz timer. |
| WebGPU on Intel and NVIDIA | Not run in a browser on those GPUs. |
| A GPU test through an installed agent on a machine with a GPU | Not run. The tests ran through the agent's execution path outside an installed agent, and through an installed agent only on a machine without a GPU. |

## Limits

- **No temperatures.** The sustained tests show the effect of thermal or power limiting, not its cause.
- **No rendering in the native helper.** A headless service has no display to draw to on every platform, and a
  native renderer would be a second, platform-specific code path. Rendering is measured where dashboards actually
  run: in a browser.
- **OpenCL is the one native API.** It is the only compute API present on all three platforms without an SDK.
  It is deprecated on macOS, where it still drives the GPU. A machine without an OpenCL runtime for its GPU has no
  native GPU figures.
- **The helper is dynamically linked on Linux** (libc and libm only), because a statically linked program cannot
  load a vendor's OpenCL driver. It needs glibc 2.34 or later, which every supported distribution has.
- **Browser figures depend on the browser.** Compare the same browser family, and prefer the same version.
- **Short samples can read low.** On the M4 the fill rate at the end of the 60 s browser run was 11 % above its
  start: the GPU was still ramping up during the first windows. A 5 s sample on such a device understates its
  steady state. Use a longer sample duration, or the sustained tests, when that matters.
- **Canvas 2D ranks CPUs as much as GPUs.** The test includes the page's own drawing calls, which run on one CPU
  thread. On the M4 it saturated at 256 redraws per frame, limited by that thread and not by the GPU.
