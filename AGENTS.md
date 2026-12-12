# Benchmark agents

> This file documents BenchLab's benchmark **agents**, the small services that run on the machines you measure. It is
> not an instruction file for AI coding assistants.

- [How agents work](#how-agents-work)
- [Linux](#linux)
- [macOS (Apple Silicon)](#macos-apple-silicon)
- [Windows x64](#windows-x64)
- [The local safety policy](#the-local-safety-policy)
- [GPU tests](#gpu-tests)
- [Host lifecycle](#host-lifecycle)
- [Upgrade](#upgrade)
- [Uninstall](#uninstall)
- [Host states](#host-states)
- [Troubleshooting](#troubleshooting)

## How agents work

- **Pull only.** The agent opens outbound HTTPS connections to the server's public URL and long-polls for work. It
  listens on no port. The server cannot open a connection to it.
- **Verified TLS, always.** The agent pins the CA certificate it was installed with, or uses the system trust store
  when you chose "target already trusts the CA". There is no option to turn verification off. Redirects are refused.
- **Signed requests.** Each agent has its own credential, derived on the server from a master key and delivered once at
  enrolment. Every request is signed with HMAC-SHA256 and replay-protected. Credentials can be rotated and revoked.
- **A fixed catalogue.** A job names a test from the agent's built-in catalogue plus bounded parameters. The agent
  builds the command line itself. The server cannot send a command, a script or a file path outside the scratch
  directories named in the local policy.
- **Local policy re-check.** Before and during every job the agent checks it against the root-owned local policy and the
  machine's current load and free memory. It refuses anything outside them, whatever the server asked.
- **Unprivileged execution.** Benchmarks run as a dedicated unprivileged account (`rizobench`, `_rizobench` or the
  `NT SERVICE\RizoBenchAgent` virtual account), in a process group or Job Object that is killed on cancellation, step
  timeout, lease loss or agent exit.
- **Never upgraded remotely.** Installing, upgrading and uninstalling are always done by an administrator on the host.

An installer never runs a benchmark. The first job runs only when someone starts it from the Run page or the CLI.

## Linux

**Requirements:** Debian 12/13 or Ubuntu 22.04/24.04 with systemd. x86_64 is qualified on all four; aarch64 only on Debian 13 (see the
[platform table](README.md#supported-platforms)). You need `sudo`, outbound HTTPS to the server, and access to the
distribution's package repositories.

**Enrol.** In the web interface: **Hosts → Add host → Linux**, a name, and a classification:

| Classification | Use it for | Default policy (generation 2) |
|---|---|---|
| *VM* | Virtual machines | All CPUs, saturation allowed, storage files up to 8 GiB |
| *Physical* | Production or shared bare metal | All CPUs and storage up to 16 GiB, **but each saturating or storage job needs explicit confirmation**; stricter load and memory gates (load ≤ 0.25 per CPU, 25 % and 8 GiB free memory) |
| *Standalone* | Workstations and dedicated test machines | All CPUs, saturation allowed, storage up to 16 GiB |
| *Container* | LXC or other system containers | No saturation, storage up to 4 GiB, 2 GiB benchmark memory |

You can also set a group and the **physical machine it runs on**. Guests of the same physical machine never benchmark at
the same time. Copy the command and run it on the target as a user who can `sudo`. The command is single-use and
expires.

From the server shell instead (the token is never displayed when piped):

```bash
sudo benchlab-admin enroll-command --name web01 --class vm | ssh web01 'sudo bash -s'                      # native server
docker compose exec -T benchlab benchlab enroll-command --name web01 --class vm | ssh web01 'sudo bash -s'  # Compose
```

**What the installer does:**

1. Verifies TLS against the embedded CA and downloads the bundle, checking its SHA-256 against the server's manifest.
2. Installs `sysbench`, `fio`, `stress-ng`, `numactl` and `dmidecode` (when available) from the distribution's signed repositories.
3. Creates the `rizobench` system account and installs the release under `/opt/rizobench-agent/releases/`, with
   `current` pointing at the active one.
4. Writes `/etc/rizobench-agent/policy.conf` for the chosen class, **only if it does not exist**.
5. Installs `rizobench-agent.service` (hardened; write access only to its state and the policy's scratch directories),
   an inventory timer (every 6 hours; its `rizobench-inventory.service` runs as root, read-only, to read memory and
   BIOS facts with `dmidecode`) and, when the CPU exposes RAPL counters, `rizobench-power.service`.
6. Enrols and waits for the first heartbeat.

| Path | Contents |
|---|---|
| `/etc/rizobench-agent/` | `policy.conf`, `ca.pem` (root-owned) |
| `/var/lib/rizobench-agent/` | Credential (mode 0600), result spool, default scratch directory |
| `/opt/rizobench-agent/` | Releases; the previous one is kept for rollback |
| `/var/lib/rizobench-agent-root/` | Output of the root-run inventory (memory and BIOS facts), read by the agent |
| `/etc/systemd/system/rizobench-*` | Units and the `rizobench-agent.service.d/10-scratch.conf` drop-in (write access to the scratch directories) |

```bash
systemctl status rizobench-agent
journalctl -u rizobench-agent -f
sudo -u rizobench /opt/rizobench-agent/current/rizobench-agent status
sudo /opt/rizobench-agent/current/rizobench-agent policy-check        # validate policy.conf, print the scratch dirs
```

## macOS (Apple Silicon)

**Requirements:** Apple Silicon running macOS 12 or later (the build target; 2.5.0 was tested on macOS 27 only), administrator access, outbound HTTPS to the server. Nothing else
is installed: the bundle carries a relocatable CPython and native benchmark programs, so Homebrew, Xcode and Rosetta are
not needed. The server must have a CA configured (`BENCHLAB_AGENT_CA_FILE`, set automatically in Compose), because the
bootstrap always pins an explicit root.

**Enrol:** **Hosts → Add host → macOS (Apple Silicon)**, usually class *Standalone*. Paste the command into Terminal and
authenticate to `sudo`. The bootstrap uses the system Ruby to fetch the installer over HTTPS pinned to the embedded CA,
verifies the bundle checksum, enrols and starts the service.

| Item | Value |
|---|---|
| launchd daemon | `com.rizobenchlab.agent` (`/Library/LaunchDaemons/com.rizobenchlab.agent.plist`) |
| Account | `_rizobench` (hidden, no login shell) |
| Releases, policy, CA | `/Library/RizoBenchLab/` (root-owned) |
| State, credential, spool | `/var/db/rizobench-agent/` (mode 0700; credential 0600) |

```bash
sudo launchctl print system/com.rizobenchlab.agent
sudo launchctl kickstart -k system/com.rizobenchlab.agent
```

Agents installed before 2.5.0 used a different launchd label. The 2.5.0 installer recognises that service by its
program path, replaces it, and restores it if the upgrade fails.

The macOS default policy is deliberately tighter than Linux, because these are usually personal workstations: two
workers, no saturation, 768 MiB of benchmark memory, a 256 MiB scratch file and 600 seconds per job (raise
`max_workers` in `policy.conf` to measure more cores; the native workloads accept up to 64). The macOS
catalogue uses native workloads (`mac.cpu.native`, `mac.compress.native`, `mac.crypto.native`, `mac.storage.native`,
optional `mac.compress.7zip`) plus the shared memory tests. Details are in [docs/MACOS-AGENT.md](docs/MACOS-AGENT.md).

## Windows x64

**Requirements:** Windows 10 21H2+, Windows 11 or Server 2019+, x64, at most 64 logical CPUs (one processor group), the
built-in **Windows PowerShell 5.1** (PowerShell 7 is refused, because the bootstrap cannot pin a CA there), and outbound
HTTPS to the server. Windows agents run the native CPU tests (`cpu.native`, `cpu.native_scaling`), the memory tests
(`mem.stream`, `mem.stream_scaling`, `mem.latency`) and, where enabled, the GPU compute tests. The tests built on
Linux tools (sysbench, stress-ng, OpenSSL, fio) are reported as skipped, never emulated.

**Enrol:** **Hosts → Add host → Windows** (class *Standalone* or *Physical*; *Container* is refused). Paste the command
into an **elevated** Windows PowerShell. It pins the CA, verifies the bundle hash, creates the `RizoBenchAgent` service
(virtual account `NT SERVICE\RizoBenchAgent`, not an administrator), writes the default policy if none exists, enrols
and waits for the first heartbeat.

| Item | Location |
|---|---|
| Releases | `C:\Program Files\RizoBench\releases\`, active via the `current` junction |
| Policy, CA | `C:\ProgramData\RizoBench\etc\` (Administrators and SYSTEM only) |
| Credential, spool, logs | `C:\ProgramData\RizoBench\state\` |

```powershell
Get-Service RizoBenchAgent
Restart-Service RizoBenchAgent
Get-Content -Encoding UTF8 C:\ProgramData\RizoBench\state\logs\agent.log -Tail 50
```

The binaries are not Authenticode-signed, so SmartScreen may warn. Integrity rests on the TLS-pinned manifest hash.
Optional large-page support, the Job Object design and the Windows policy differences are in
[docs/WINDOWS-AGENT.md](docs/WINDOWS-AGENT.md).

A machine running both a native Windows agent and a WSL2 Linux agent appears as two hosts. Make the WSL host a guest of
the Windows host (Hosts → WSL host → Edit → *Runs on physical host*) so they never benchmark at the same time.

## The local safety policy

`policy.conf` is owned by root (Administrators on Windows). The server can only narrow it, never widen it. A job that
breaks it is refused on the host and shown as *failed: Refused by the host's local safety policy*. Restart the agent
after editing it. Comments must be on their own lines (starting with `#`), not after a value.

```ini
[policy]
classification = vm
production = no
# Cap on worker threads; default: all logical CPUs.
# max_workers = 8
# May a job use every logical CPU?
allow_saturation = yes
# Largest benchmark working set.
max_mem_mb = 4096
# Refuse to start, or stop, if free memory falls below these.
min_free_mem_mb = 1024
min_free_mem_pct = 15
# Largest storage test file, and the free space that must remain on the scratch filesystem.
max_storage_mb = 8192
min_free_scratch_gb = 8
# Admission load gates: 1-minute load per CPU (Linux, macOS); CPU busy % over one second (Windows).
max_load_per_cpu = 0.5
max_cpu_busy_pct = 30
max_job_seconds = 3600
allowed_categories = cpu,memory,storage

[scratch]
default = /var/lib/rizobench-agent/scratch
# More directories that storage tests may use:
# data = /srv/bench-scratch
```

- **`production = yes`** (the *Physical* default) does not remove capabilities. It makes every job that saturates all
  CPUs or writes storage files require an explicit confirmation from the operator on that job. The server asks for it
  and the agent re-checks it.
- **Storage tests** only ever create a new temporary file in a fresh per-run directory under a `[scratch]` directory, and
  delete it afterwards. Raw block devices, and pools without a filesystem, are refused by design. To test another disk,
  mount a filesystem on it and name a directory in `[scratch]`. Re-run the installer (or restart the agent on macOS and
  Windows) so the service is allowed to write there. On Windows, scratch must be a local fixed NTFS or ReFS drive.
- **Generation 1 policies** (written by agents before 2.4.0) capped *Physical* hosts at half the CPUs and no storage. A
  Linux upgrade replaces an **unedited** generation-1 default with the generation-2 one, keeping the old file as
  `policy.conf.gen1`. An edited policy is never touched. To do the same by hand:
  `sudo /opt/rizobench-agent/current/rizobench-agent policy-migrate`. On macOS and Windows, edit the file.

The Hosts and Run pages show each host's detected CPUs against its permitted ceiling, and name the limiting setting.

## GPU tests

GPU tests are off on every host until you turn them on there. BenchLab installs no driver and no OpenCL runtime and
changes no GPU configuration. Method, limits and the hardware they have been run on:
[docs/GPU-BENCHMARKS.md](docs/GPU-BENCHMARKS.md).

**Native compute, through the agent (2.7.0 or later):**

1. Add `gpu` to `allowed_categories` in the host's `policy.conf` and restart the agent.
2. On Linux, also give the agent access to the GPU's device nodes. The agent's unit hides every device, so run the
   installer with `--gpu`: add it to the enrolment command for a new host, or to the [upgrade](#upgrade) command for
   an existing one (after `--upgrade`). This writes `/etc/systemd/system/rizobench-agent.service.d/20-gpu.conf`, which shows the agent the DRM and NVIDIA
   character devices and adds the `render` and `video` groups. Nothing else about the sandbox changes.
   `--upgrade --no-gpu` removes it.
3. The GPU needs an OpenCL runtime that is already installed: part of the driver for NVIDIA (Linux and Windows) and
   for Intel and AMD on Windows; `intel-opencl-icd` or `mesa-opencl-icd` for Intel on Linux; part of macOS.

The host's Hardware page then lists its adapters, their drivers and the compute devices with their index. Run the
`gpu-compute` profile. On a machine with several GPUs, choose the index under *GPU device* on the Run page. A host
that cannot run a GPU test shows it as unavailable with the reason, and a run records it as skipped.

**Browser rendering, no agent:** on the device itself, open BenchLab, sign in, go to **GPU**, say which device it is
and press *Measure and save*. Keep the tab visible while it runs (about a minute). A device without an agent gets a
*browser only* record. A warning before the run means the browser is drawing in software.

## Host lifecycle

Under **Hosts → host**:

| Action | Effect |
|---|---|
| Disable / Enable | Stops or resumes dispatch. The agent stays enrolled. |
| Rotate credential | A new secret is delivered on the agent's next request. The old one stops working once the new one is used. |
| Revoke agent | The credential is invalid immediately and any active run is cancelled. The agent stops itself and is not restarted. History is kept. |
| Remove | Soft delete: the host is hidden and revoked, and every run is kept. *Show removed* → Restore. |
| Re-enrol | A new single-use install command bound to the same host record, keeping its history. Use it after reinstalling the OS or changing the server CA. |

## Upgrade

After a server upgrade, **Settings → Agents** lists hosts running older agents, with the upgrade command for each
platform. Older agents can run the tests they support. Wait for the host to be idle and save the local
policy before upgrading. The Linux example assumes the agent has a pinned CA. For a host installed with
system trust and no local CA file, omit the `--cacert /etc/rizobench-agent/ca.pem` argument and verify the
server is still trusted by the system. Run the command on the host:

```bash
# Linux (the server shows this with your URL filled in)
sudo bash -c 'set -euo pipefail; d=$(mktemp -d); trap "rm -rf $d" EXIT; curl -fsS --proto =https --tlsv1.2 --cacert /etc/rizobench-agent/ca.pem -o $d/install.sh https://benchlab.example.internal/agent/install.sh && bash $d/install.sh --server https://benchlab.example.internal --upgrade'
```

```powershell
# Windows, elevated
& "C:\Program Files\RizoBench\current\install.ps1" -Server https://benchlab.example.internal -Upgrade
```

The macOS command is shown in the UI. Every upgrade verifies the new bundle against the pinned manifest. It refuses
while a job is running (`--force` / `-Force` overrides), keeps the credential and edited policy, stages the new release
before switching, and keeps the previous release. Review [generation 1 policy migration](#the-local-safety-policy)
before a Linux upgrade from an agent older than 2.4.0. The replacement defaults can allow more work.

## Uninstall

```bash
sudo /opt/rizobench-agent/current/uninstall.sh                 # Linux; --keep-config keeps policy.conf and ca.pem
sudo /Library/RizoBenchLab/current/uninstall.sh                # macOS
```

```powershell
& "C:\Program Files\RizoBench\current\uninstall.ps1"           # Windows, elevated; -KeepConfig keeps policy and CA
```

Uninstalling stops and removes the service, the releases, the agent's state and the default scratch directory. The
service account is also removed (on Windows, the virtual account disappears with the service). Then revoke or remove the
host in BenchLab. Its results stay on the server.

## Host states

| State | Meaning | What to do |
|---|---|---|
| Pending | Token issued, agent not yet enrolled | Run the install command before it expires, or issue a new one |
| Idle | Heartbeating and ready | — |
| Busy | Running a job | — |
| Unavailable | The agent reports it cannot take jobs right now | Check the agent log |
| Offline | No heartbeat for `BENCHLAB_OFFLINE_AFTER_S` (90 s) | See below |
| Disabled | An administrator stopped dispatch | Enable it |
| Revoked | Credential revoked; the agent has stopped | Re-enrol to use the host again |
| Removed | Hidden; history kept | *Show removed* → Restore |

Queued runs for a host that stays offline, disabled or revoked are marked **unavailable** after 30 minutes. Failed,
interrupted, timed-out and unavailable runs are never retried automatically. Re-run them from Results.

## Troubleshooting

| Symptom | Likely cause and fix |
|---|---|
| Installer: `curl: (60) SSL certificate problem` | The proxy's certificate is not issued by the CA in the command. Check `BENCHLAB_AGENT_CA_FILE` matches the proxy's issuer, and that the name in `BENCHLAB_PUBLIC_URL` is in the certificate. |
| Installer: `could not resolve host` | The server name does not resolve on the target. Add DNS or an `/etc/hosts` entry. With Caddy internal TLS, use the configured hostname so the client sends SNI. |
| Installer: `403` | The target's address is outside `BENCHLAB_ALLOW`, or a proxy in between is not in `BENCHLAB_TRUSTED_PROXIES`. |
| Installer: token expired or already used | Issue a new command. Tokens are single-use. |
| Installer: `local policy is invalid` | Fix the reported line in `policy.conf`. A scratch directory must be an absolute path the installer can create. |
| Host stays **Offline** after install | `journalctl -u rizobench-agent` (Linux), `/var/log/rizobench-agent.log` (macOS) or `state\logs\agent.log` (Windows). Common causes: clock skew of more than 5 minutes (signed requests are time-bound; enable NTP), or a proxy that buffers or times out long-polls (keep read timeouts above 60 s). |
| Agent log: `revoked` | The host was revoked or removed. Re-enrol it. |
| Run *failed: Refused by the host's local safety policy* | The job exceeds `policy.conf` (workers, memory, storage size, category) or lacks the production confirmation. The result names the setting. |
| Run fails: `insufficient free space` | Storage tests need twice the file size plus `min_free_scratch_gb` free on the scratch filesystem (the message reports decimal GB; the reserve is in GiB). Lower the file size or point `[scratch]` elsewhere. |
| Run refused: load or free memory | The host was busy at admission (`max_load_per_cpu`, `max_cpu_busy_pct`, `min_free_mem_*`). Retry when it is quiet. |
| Memory result flagged *cache-assisted* or *implausible* | The arrays fitted in cache, or the result exceeds the DRAM peak. See [METHODOLOGY.md](METHODOLOGY.md#cache-artefacts). |
| Run *interrupted* after a server restart | The agent did not reconnect within `BENCHLAB_AGENT_GRACE_S`. Re-run it. |
