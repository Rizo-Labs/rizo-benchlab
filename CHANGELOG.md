# Changelog

All notable changes are recorded here. Versions follow [semantic versioning](https://semver.org/). Agents and server
share a version number. Older agents keep working with newer servers.

## [Unreleased]

## [2.5.0-beta] – 2026-12-08

The first public release. The application's behaviour is unchanged from 2.4.0 except where listed. Everything below
concerns packaging, portability and defaults for installations outside the original private deployment.

### Added
- Licensed under the Apache License 2.0 (`LICENSE`, `NOTICE`). Every agent bundle and the Compose kit carry the licence,
  the NOTICE and THIRD-PARTY-NOTICES.md; Linux and Windows bundles also carry the licences of their statically linked C
  runtime (glibc, libgcc, MinGW-w64) and a record of the exact source packages. Each release attaches the
  corresponding glibc source.
- **Docker Compose deployment** (`deploy/docker/`): an unprivileged application container (uid 10001, read-only root
  filesystem, all capabilities dropped) behind Caddy for TLS. TLS options: a private internal CA, your own certificate,
  or ACME. The internal CA's public certificate is exported automatically and embedded in agent install commands. Agent
  bundles for Linux (x86-64 and AArch64 helpers) and Windows x64 are built into the image and published at start, with
  their checksums verified.
  `BENCHLAB_CADDY_IMAGE` lets hosts without registry access use a loaded Caddy image (`docker load` drops digests).
- **Native Linux server installer** (`deploy/linux/install-server.sh`): side-by-side releases, a hash-locked virtual
  environment, a hardened systemd unit, a daily backup timer, a pre-upgrade backup, plus `rollback-server.sh` and
  `uninstall-server.sh`. Sample Caddy and nginx configurations.
- `deploy/make-local-ca.sh` creates a private CA and a server certificate for installations without a PKI.
- **First-run experience:** `/api/health` reports `setup_required`, and the sign-in page explains how to create the first
  administrator. `create-admin --stdout` and `reset-password --stdout` print the generated password once instead of
  writing a handover file.
- **Configurable currency:** `BENCHLAB_CURRENCY` and `BENCHLAB_DEFAULT_KWH_PRICE` set the defaults, and Procurement →
  Assumptions selects the currency. Amounts are displayed in the chosen currency and never converted.
- AArch64 builds of the native memory helpers in the Linux bundle (`native_arches` in the manifest). The Linux installer
  selects them on aarch64.
- Agent bundles can be built outside a Git checkout (`RIZOBENCH_SOURCE_COMMIT`, `SOURCE_DATE_EPOCH`).
- Hash-locked dependency files (`requirements.lock`, `requirements-dev.lock`), and `httpx` moved to development
  requirements.
- Public documentation: quick start, installation, configuration, agents, methodology (with sections on
  virtualisation, cache artefacts, NUMA, measured energy and the limits of procurement comparisons), API, security, and
  a worked article on an impossible DRAM bandwidth result.
- `scripts/demo-data.py` creates a database of synthetic demonstration data; `scripts/screenshots.py` regenerates the
  documentation screenshots from it.
- GitHub Actions workflows for tests, bundles, the container image, security scans, SBOMs and releases.

### Changed
- The macOS launchd label is now `com.rizobenchlab.agent`. The installer recognises an agent installed under the
  previous label by its program path, replaces it, and restores it if the upgrade fails. The uninstaller removes either.
- The CLI's error hint refers to `benchlab-admin` for packaged installs.
- The sign-in subtitle and other UI text no longer assume a particular organisation, currency or second-hand purchases
  ("Performance per unit cost").
- `benchlab run --host NAME` refuses a name shared by several hosts (a machine enrolled again under the same name)
  and lists their ids, instead of picking one, possibly the stale offline record, whose run then waits 30 minutes.
- `benchlab enroll-command` tokens now default to `BENCHLAB_TOKEN_MINUTES` (30), as documented, instead of 15 minutes.
- The Linux agent and server installers wait up to five minutes for the package manager lock (a freshly booted cloud
  host often runs its own updates first) instead of failing.
- The container image applies Debian security updates at build time and no longer has pip installed (only its vendored
  libraries carried scanner findings; the application never used them). CPython's `ensurepip` module still carries a
  pip wheel, which is never installed or run.
- The macOS agent bundle now carries the licence text of every third-party library linked into its Python runtime
  (OpenSSL, SQLite, expat, mpdecimal, xz, bzip2, libffi, libuuid, HACL*) and CPython's complete licence, indexed in
  `python/licenses/README.txt`. The build takes them from the matching python-build-standalone distribution and
  refuses to finish if the runtime links anything they do not cover. Tcl/Tk, tkinter, IDLE and pip, which the agent
  never used, are no longer included. Earlier macOS bundles shipped only CPython's base licence.
- The Windows agent bundle adds CPython's licences for incorporated software and the HACL* notice under
  `python\licenses\`, which the embeddable distribution's `LICENSE.txt` omits.

### Fixed
- Refusal messages for macOS hosts named `/Library/Application Support/RizoBench/etc/policy.conf`; the installer writes
  `/Library/RizoBenchLab/etc/policy.conf`.
- **macOS native CPU and compression results (workload version 2).** With two workers, `mac.cpu.native` and
  `mac.compress.native` reported one worker's rate as the multi-worker figure, and the native helper wrote one value
  past the end of a stack array while collecting it. The figure is now the sum over workers. Results from earlier
  macOS agents (workload version 1) are not compared with version 2. The native CPU and zlib workloads now
  accept up to 64 workers instead of failing above two, so a raised `max_workers` is honoured. Found on physical Apple
  Silicon qualification.
- **macOS uninstaller.** macOS can refuse to delete the `_rizobench` service account even for root. It checks the
  deletion against the Full Disk Access of the app that runs the command. The uninstaller ignored the refusal, still deleted the group and reported
  a complete removal, so a later install would fail for want of the group. It now keeps the group with the account,
  says that the account was kept and how to remove it, and the installer recreates a missing group.
  `uninstall.sh --keep-config` now leaves only `etc/`; before, it also left the `current` link and `INSTALLATION.txt`.
- **`benchlab run --confirm-production`.** The CLI could not queue storage tests on hosts whose local policy says
  `production = yes` (the default for physical machines): it had no counterpart to the web interface's confirmation.
- **macOS default policy storage limit.** Since 2.4.0, a fresh macOS install wrote `max_storage_mb = 16384` instead of the
  intended workstation limit of 256 MiB, because the installer adjusted the generated policy by matching
  generation-1 values. It now sets each workstation limit by key, and fails the install if one cannot be applied.
  Existing macOS hosts installed with 2.4.x keep their policy file: check `/Library/RizoBenchLab/etc/policy.conf` and
  lower `max_storage_mb` if needed.
- **Linux agent upgrades during a job.** `install.sh --upgrade` is meant to refuse while a benchmark job runs, but its
  check never matched the agent's state file, so an upgrade restarted the agent and the run was recorded as
  *interrupted*. The check now works as on macOS and Windows. Upgrade commands run from a 2.5.0-beta server use the
  corrected installer.
- **Worker count on the Run page.** When the page opened with no host selected, the worker count was fitted to 1 and
  stayed at 1 after hosts were chosen, so multi-thread tests ran with one worker unless it was changed by hand. It is
  now refitted from the profile whenever the targets change, until you set it yourself. Check `max_threads` in the
  configuration of runs started from the UI with an earlier release.
- **Memory analysis cache markers** now come from the host of the selected run (previously the newest run's host), and
  host details show the last-level cache size (previously always "—").

### Known limitations
- The macOS agent is qualified on one Mac model and one macOS release. The agent ran as an ordinary user on an Apple M4
  Pro Mac with macOS 27.3, which covered inventory, benchmarks, policy limits, a server outage and the upgrade
  guard's view of a running job. The root launchd installation was tested with pre-release builds in a macOS 27.2
  virtual machine: restart, reboot, upgrade and uninstall. Benchmark jobs under launchd and an upgrade attempted during a job were not exercised
  on macOS, and the corrected uninstaller is covered by tests only. Other Mac models and macOS releases before 27 are
  untested. The Windows agent is unchanged from 2.4.0 and not re-qualified for this release.
- If an agent stops abruptly while waiting for work (killed, crashed or powered off), a run queued in the next 25
  seconds can be handed to the stopped process. It ends as *interrupted* ("agent did not acknowledge the dispatched
  job") about a minute later and has to be started again. A normal restart or upgrade does not cause this on Linux.
- macOS: a benchmark run that overlaps system sleep reports low CPU, compression, cryptography, storage and memory
  bandwidth figures without an error, because their timing includes the time asleep. A sleeping Mac, for example one
  with its lid closed, still wakes briefly in the background (maintenance and Power Nap), and the agent can accept a
  job during such a wake and run it across the next sleep. Keep a Mac that runs benchmarks awake: lid open, automatic
  sleep turned off on power adapter, and not put to sleep while runs may be scheduled. Discard results from a run
  during which it slept.
- Linux on aarch64 is qualified on Debian 13 only (an arm64 virtual machine on Apple Silicon).
- The admin API is not yet a stable, versioned interface.
- There are no per-user roles: every account is an administrator.
- Windows: memory tests only, 64 logical CPUs at most, binaries not Authenticode-signed.
- Agents do not record CPU temperature or sustained clock frequency.

## [2.4.0] – 2026-12-03

- **Full topology by default (policy generation 2).** Every class may use all logical CPUs and run storage tests.
  Production hosts confirm saturating and storage jobs explicitly instead of being capped. Unedited generation-1
  policies migrate on upgrade (`policy.conf.gen1` is kept). Detected and permitted CPUs, and the limiting setting, are
  shown on the Run and Hosts pages.
- **Thread presets** (1 thread, physical cores, all logical, custom) resolve per host. Scaling ladders include the
  physical-core and NUMA-node counts.
- **Storage parameters:** a target directory per run from the policy's `[scratch]`, file size up to 64 GiB, block size,
  queue depth and fio jobs (agent ≥ 2.4.0). Capacity and filesystem are shown before queueing.
- **Comparison overview:** hardware and a fixed metric set across runs, with a selectable baseline, per-metric
  direction, ≠ for values that are not comparable, source runs, and RAPL labelled separately from whole-system power.
- Mobile layout improvements on run detail and comparison.
- Schema 4 (`runs.confirm_production`).

## [2.3.0] – 2026-11-24

- **Native Windows x64 agent** (memory tests): virtual-account service, per-step Job Objects, real cache and DIMM
  topology, optional large pages.
- **Memory methodology 2** (workload v2, agent ≥ 2.1.0): span timing, repeated trials, cache-bound sizing, and a
  physical-plausibility assessment against the theoretical DRAM peak.
- One catalogue with per-platform test sets. The scheduler refuses tests that a host's platform cannot run.

## [2.2.0] – 2026-11

- **Native Apple Silicon agent:** launchd service, relocatable CPython, native workloads and a bounded workstation
  policy.

## [2.0.0 – 2.1.x] – 2026-11

- Distributed platform: central server, pull-only signed agents, enrolment tokens, leases, campaigns, local safety
  policy, Redfish and RAPL power, procurement analysis. It replaced the original single-host version.

[Unreleased]: https://github.com/rizo-labs/rizo-benchlab/compare/v2.5.0-beta...HEAD
[2.5.0-beta]: https://github.com/rizo-labs/rizo-benchlab/releases/tag/v2.5.0-beta
