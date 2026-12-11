# Rizo BenchLab

**Self-hosted, distributed hardware benchmarking with traceable results and procurement analysis.**

A central server schedules genuine benchmarks on the machines you enrol. A small agent on each machine polls the server
outbound over verified HTTPS and re-checks every job against a local safety policy that only the machine's owner can
change. It runs jobs from a fixed catalogue of well-known tools and a few small native helpers. Results come back
with the exact command line, tool version, parameters and a hardware snapshot. The web interface compares them,
explains why two values are or are not comparable, detects regressions and turns measured performance and power into
cost comparisons.

> **Status: 2.7.0-beta.** The second public release of a tool that has been in private use across a mixed fleet of
> physical servers, virtual machines and workstations since November 2026. It adds native CPU kernels that run on
> all three agent platforms and GPU benchmarks. See [Supported platforms](#supported-platforms) and
> [CHANGELOG.md](CHANGELOG.md).

![Overview dashboard](docs/screenshots/dashboard.png)

## What it does

- **Distributed, pull-only agents** for Linux (systemd), macOS on Apple Silicon (launchd) and Windows x64 (service).
  Agents accept no inbound connections, and there is no remote shell or arbitrary command execution.
- **Local safety policy on every host**, owned by root or Administrators. The server can narrow it but never widen it.
  Saturating all CPUs, and storage tests on production-class hosts, need explicit confirmation per run.
- **Benchmarks:** sysbench CPU and scaling; stress-ng; OpenSSL; per-NUMA-node CPU; native integer and FP64 kernels
  that are the same workload on Linux, Windows and macOS. Memory: a latency sweep with inferred cache plateaus,
  STREAM-style DRAM bandwidth and scaling, and NUMA local/remote. Storage: fio on disposable scratch files only.
- **GPU, two ways, never one score:** native compute through OpenCL (throughput, device memory, host transfers and
  a sustained run), and rendering measured in the browser of the device you are judging (frame pacing, fill and
  geometry throughput, Canvas 2D, WebGPU). Software rendering is detected and labelled. See
  [docs/GPU-BENCHMARKS.md](docs/GPU-BENCHMARKS.md).
- **Memory methodology** built to avoid the usual traps: arrays sized against the real cache bound, pinned threads,
  span timing, repeated trials, and plausibility checks against the theoretical DRAM peak. See
  [METHODOLOGY.md](METHODOLOGY.md).
- **Comparability reasoning per metric:** values from different tool versions, parameters or workload versions are
  marked not comparable, and the reasons are shown.
- **Regression detection** against each host's own comparable history.
- **Procurement analysis:** performance per unit cost, performance per watt from *measured* whole-system power only,
  and configurable 1-, 3- and 5-year total cost of ownership. Measured, partial (RAPL) and unavailable power are always
  kept distinct.
- **Operations:** campaigns across hosts (sequential or controlled parallel), leases, one job per physical machine,
  credential rotation and revocation, an audit log, CSV/JSON export and Markdown comparison reports.

## How it differs from other tools

| | Rizo BenchLab | Phoronix Test Suite + Phoromatic | Ad-hoc scripts |
|---|---|---|---|
| Test catalogue | Small, fixed, curated; each result carries command, version and parameters | Very large (hundreds of profiles) | Whatever you write |
| Agent model | Pull-only; local root-owned policy re-checks every job | Phoromatic clients follow the server's schedule | — |
| Comparability | Per-metric reasons; refuses cache-assisted or implausible memory results | Result viewer and comparisons | Manual |
| Procurement | perf/cost, perf/W (measured only), TCO | Not a focus | Manual |

Choose PTS when you need breadth: many application benchmarks, community result uploads. Choose BenchLab when you want
a small set of primitives measured carefully across a fleet you control, with guard rails for production machines and
cost comparisons you can trace back to measurements.

## Quick start

```bash
git clone https://github.com/rizo-labs/rizo-benchlab.git && cd rizo-benchlab/deploy/docker
cp env.example .env              # set BENCHLAB_HOSTNAME to the name agents will use
docker compose up -d
docker compose exec benchlab benchlab create-admin --stdout
```

Then sign in at `https://<BENCHLAB_HOSTNAME>/` and add your first host. The full walk-through is
[QUICKSTART.md](QUICKSTART.md).

## Documentation

| Document | Contents |
|---|---|
| [QUICKSTART.md](QUICKSTART.md) | Server, first administrator, first agent and first run in about 15 minutes |
| [INSTALLATION.md](INSTALLATION.md) | Docker Compose and native Linux server installs, TLS options, backup, restore, upgrade, rollback, uninstall |
| [CONFIGURATION.md](CONFIGURATION.md) | Every server setting, networks and proxies, power measurement, procurement defaults |
| [AGENTS.md](AGENTS.md) | Benchmark agents: installation per platform, the local safety policy, lifecycle, troubleshooting |
| [METHODOLOGY.md](METHODOLOGY.md) | What each test measures, comparability, virtualisation, cache artefacts, NUMA, energy, procurement limits |
| [docs/GPU-BENCHMARKS.md](docs/GPU-BENCHMARKS.md) | GPU compute and browser rendering tests: method, enabling them on a host, what has been validated on real hardware |
| [API.md](API.md) | Admin and agent HTTP APIs |
| [SECURITY.md](SECURITY.md) | Threat model, security properties and how to report a vulnerability |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Development setup, tests and contribution guidelines |
| [CHANGELOG.md](CHANGELOG.md) | Release history |
| [docs/articles/](docs/articles/) | Methodology articles, including a worked investigation of an impossible DRAM bandwidth result |

## Supported platforms

| Component | Platform | Status in 2.7.0-beta |
|---|---|---|
| Server (container) | linux/amd64, Docker Engine 24+ with Compose v2 | Tested on Debian 13 with Docker Compose and the bundled Caddy configuration |
| Server (native) | Debian 12, Debian 13, Ubuntu 24.04; amd64; systemd; Python 3.11+ from the distribution | Qualified on all three for 2.5.0-beta. Re-checked on Debian 13 for 2.7.0-beta |
| Server (native) | Ubuntu 22.04 (Python 3.10) | Not supported: the installer refuses before changing anything. Use the container |
| Linux agent | Debian 12, Debian 13, Ubuntu 22.04, Ubuntu 24.04 with systemd, x86_64 | Qualified on all four for 2.5.0-beta. Re-checked on Debian 13 for 2.7.0-beta, including `--gpu` |
| Linux agent | Debian 13, aarch64 | Memory helpers only, as in 2.5.0-beta (qualified then in a Debian 13 arm64 virtual machine on Apple Silicon). The native CPU and GPU helpers are built for x86-64 only |
| macOS agent | macOS 12+ on Apple Silicon (build target) | Beta: partly qualified for 2.5.0 on one Mac model with macOS 27 ([details](docs/MACOS-AGENT.md#qualification)). For 2.7.0 the native CPU and GPU helpers were run on an Apple M4 outside the installed agent |
| Windows agent | Windows 10 21H2+/11/Server 2019+, x64, ≤ 64 logical CPUs; native CPU and memory tests | Beta: in private use since 2.3; native CPU tests qualified on two Windows 11 machines in private use. Not re-qualified from the 2.7.0-beta artefacts |
| GPU compute (`gpu.*`) | Linux x86-64, Windows x64 or Apple Silicon with an OpenCL GPU runtime | Preview. Run on NVIDIA (Linux), Intel Arc (Linux, Mesa) and Apple M4 hardware. **Never run on Windows.** See [the validation record](docs/GPU-BENCHMARKS.md#validation) |
| Browser rendering (`web.*`) | A browser with WebGL2; WebGPU where available | Preview. Run in Chrome on an Apple M4 and in a software-rendered Chromium. Not yet run on a physical display |

"Qualified" means installed and exercised from the release artefacts in clean, disposable virtual machines with no
access to private networks. The full qualification was done for 2.5.0-beta and its record is in that release's notes.
For 2.7.0-beta the automated test suite was run in full and the rows above say what else was re-checked; nothing
else was. Other systemd-based Debian derivatives may work but are untested.

## Licence

Rizo BenchLab is licensed under the [Apache License 2.0](LICENSE); see also [NOTICE](NOTICE). Third-party
components and their licences, including the source of the statically linked GNU C Library, are listed in
[THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md).

## AI-assisted development

BenchLab was developed by its maintainer with substantial help from AI coding assistants (Anthropic Claude and OpenAI
Codex). This includes code, tests and documentation. Every change was directed and reviewed by the maintainer, and
validated by the automated test suite (unit, API, real-agent integration with genuine benchmarks, and browser
end-to-end tests) and by qualification on real hardware. Contributions made with AI assistance are welcome under the
same rules: see [CONTRIBUTING.md](CONTRIBUTING.md#ai-assisted-contributions).
