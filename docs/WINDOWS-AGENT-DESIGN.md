# Native Windows agent: design

**Status:** phase 1 implemented in BenchLab 2.3.0 (memory tests). This document records the design and its rationale.
The operator guide is [WINDOWS-AGENT.md](WINDOWS-AGENT.md).

## 1. Why

Before 2.3, agents ran only on Linux, and Windows machines could be measured only through WSL2, which puts Hyper-V between the benchmark and the hardware. On a 16-core AMD EPYC 7F52 workstation (Windows 11, 8 × 8 GB DDR4 at 2667 MT/s), prototype Windows builds of the same native helpers showed:

- **Bandwidth:** about the same sustained peak as WSL2 (≈96 GB/s triad), but stable at one thread per core. In WSL2 the best repetition beat the median by 8%, thread imbalance was 1.75 and placement had to be inferred.
- **Latency:** **15% lower DRAM latency** (137 ns against 161 ns at 1 GiB with 4 KiB pages) and 31–56% lower near the L3 boundary. WSL2's figures include second-level page walks for every TLB miss.
- **Topology:** Windows sees the real hardware: 16 L3 instances totalling 256 MB, 8 DIMMs with part numbers and configured speed. WSL2 sees one 16 MiB L3 and no DIMMs, which is the root cause of the methodology-1 failure.

A native agent gives Windows machines first-class, comparable results. It also produces the WSL-against-native comparison as data, not inference.

## 2. Scope

**Phase 1 (memory first):**
- Windows 10 21H2+ / 11 / Server 2019+, x86-64, one processor group (≤ 64 logical CPUs).
- Tests: `mem.stream`, `mem.stream_scaling`, `mem.latency`, plus `mem.numa` when more than one NUMA node is present.
- Enrolment, heartbeat, inventory, cancellation, results spooling and policy enforcement, all identical in protocol to the Linux agent.

**Phase 2:**
- Storage through `fio` (Windows build, `ioengine=windowsaio`, `--direct=1`).
- Crypto through `openssl speed`.
- Processor groups larger than 64 and multi-socket NUMA placement (`SetThreadGroupAffinity`, `VirtualAllocExNuma`).

**Not planned:**
- `sysbench` and `stress-ng` CPU tests. Neither has a maintained Windows build. Their tests are reported `skipped: not available on this platform`, never emulated with a different tool under the same test id. A Windows CPU score would need new test ids and its own comparability rules.
- RAPL power. Windows exposes no RAPL without a kernel driver, so power stays "unavailable" unless measured externally (wall meter or iDRAC).

## 3. Architecture

```
C:\Program Files\RizoBench\                    (Administrators: full; others: read/execute)
  releases\<version>-<sha>\
    python\        CPython embeddable distribution (pinned version, SHA-256 in the manifest; stdlib only, no pip)
    app\           rizobench_agent\, benchcore\  (the same Python packages as Linux)
    bin\           membw.exe, memlat.exe, rizobench-svc.exe
  current -> releases\<version>-<sha>             (directory junction, swapped atomically on upgrade)
C:\ProgramData\RizoBench\
  etc\policy.conf, ca.pem                      (Administrators: full; service: read)
  state\credential.json, state.json, spool\    (service: modify; Administrators: full; nobody else)
  scratch\                                     (default scratch; the policy may name others)
```

### 3.1 Runtime: embedded CPython
The agent is already standard-library-only Python. The bundle ships the official CPython "embeddable package" for amd64: about 11 MB, no installer, no registry, isolated `python._pth`. The agent runs as `python.exe -I -m rizobench_agent run`.

Alternatives rejected:
- **System Python:** usually absent (only the Microsoft Store stub), and its version drifts.
- **PyInstaller or Nuitka freezing:** a build-time dependency, and a larger antivirus false-positive surface.

### 3.2 Service host: `rizobench-svc.exe` (new, C, about 300 lines)
A tiny native service built with the same MinGW toolchain. It:
1. registers with the Service Control Manager;
2. creates a Job Object with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`, plus memory and active-process limits taken from the policy;
3. starts `python.exe -I -m rizobench_agent run` inside it;
4. restarts on failure with back-off;
5. treats agent exit code 3 (credential revoked) as a permanent stop, mirroring `RestartPreventExitStatus=3`;
6. relays SCM stop and shutdown requests as a graceful stop and, after a grace period, closes the job.

Alternatives rejected:
- **NSSM or WinSW:** third-party binaries in a security-sensitive path.
- **pywin32:** not stdlib, needs DLL registration.
- **Task Scheduler:** no service status, weaker stop semantics.

### 3.3 Identity: virtual service account
The service runs as `NT SERVICE\RizoBenchAgent`, a per-service virtual account. It has no password to manage, holds no privileges beyond those of an ordinary service, can be targeted precisely by ACLs, and disappears with the service. It is the Windows equivalent of the Linux `rizobench` user with `NoNewPrivileges`.

- **It cannot write** the policy, the binaries, or anything outside its state and scratch directories.
- **It does not hold `SeLockMemoryPrivilege`.** Granting it, so that large-page latency can be measured, is an explicit owner opt-in (`install.ps1 -EnableLargePages`). It is recorded in the inventory and reversed on uninstall.

### 3.4 Process control (replaces process groups and `/proc`)
Each benchmark step:
1. is created with `CREATE_SUSPENDED | CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP`;
2. is assigned to a **per-step Job Object** (kill on close, active-process limit, and the policy's memory cap as `JobMemoryLimit`);
3. is then resumed.

Cancellation and timeout call `TerminateJobObject`. Because jobs are kill-on-close, **an agent crash kills every benchmark process automatically**, so the Linux orphan-reaping pass has nothing to do on Windows.

The tool allow-list is unchanged. Executables resolve only to `current\bin` or, in phase 2, to pinned `fio.exe` or `openssl.exe` shipped in the bundle, never through `PATH`.

### 3.5 Platform layer in Python (`benchcore/winplat.py`, `benchcore/winjob.py`)
`inventory.py` and `policy.py` call Windows-specific functions where Linux reads `/proc` and sysfs. The Windows side uses only `ctypes`, plus fixed-argument PowerShell for slow inventory items.

| Fact | Linux source | Windows source |
|---|---|---|
| Logical CPUs, cores, SMT pairs | lscpu, sysfs | `GetLogicalProcessorInformationEx(RelationProcessorCore)` |
| Caches: size, instances, sharing mask | sysfs `cache/index*` | `GetLogicalProcessorInformationEx(RelationCache)`, real per-CCX L3 instances |
| NUMA nodes | sysfs | `GetNumaHighestNodeNumber`, `GetNumaNodeProcessorMaskEx` |
| Memory total/available | `/proc/meminfo` | `GlobalMemoryStatusEx` |
| DIMMs, BIOS, board | dmidecode (root helper) | SMBIOS via `GetSystemFirmwareTable('RSMB')`, parsed in Python (types 0, 1, 2, 4, 17). No admin needed, so **no privileged helper on Windows**. |
| Load | `os.getloadavg()` | CPU busy % over a 1 s window from `GetSystemTimes` (Windows has no load average) |
| Machine identity | `/etc/machine-id` | `HKLM\SOFTWARE\Microsoft\Cryptography\MachineGuid` (hashed, as now) |
| Virtualisation | systemd-detect-virt | CPUID hypervisor bit, `Win32_ComputerSystem.HypervisorPresent`, VBS state. A Windows host with Hyper-V or VBS runs as the root partition: recorded as `virt: "root partition"`, topology trusted. |
| Disks and volumes (phase 2) | lsblk | `Get-PhysicalDisk`, `Get-Volume` (fixed PowerShell), `GetDriveTypeW`, `GetVolumeInformationW` |
| Temperatures and power | hwmon, RAPL | unavailable (reported as such) |

### 3.6 Policy on Windows
Same `policy.conf` format and server-side limits, with these differences:

- **Load gate:** `max_cpu_busy_pct` (default 15% for *physical*, 30% otherwise; measured over 1 s) replaces `max_load_per_cpu`. The heartbeat reports both forms; `loadavg` is `null` on Windows.
- **Memory gate:** unchanged (`GlobalMemoryStatusEx` available memory).
- **Scratch guard:**
  - refuses remote drives (`DRIVE_REMOTE`), RAM disks (`DRIVE_RAMDISK`), removable drives and non-NTFS/ReFS volumes;
  - requires 2× size plus the free-space floor;
  - creates fresh per-run directories ACL'd to the service account.
- **No Defender exclusion is added.** Storage results on Windows are labelled "real-time antivirus active" when Defender real-time protection is on, because it can scan scratch files.

### 3.7 Comparability
- **Same measurement, same version.** Native helpers are the same source, so tests keep their ids and workload versions and `tool_version` stays `benchlab-native 2.1`. The platform is recorded separately (`params.platform`, `snapshot.summary.os`, compiler in `env.tool_versions`). A WSL-against-native comparison of the same machine is therefore allowed, with context lines: "Windows native vs Linux (WSL2): Hyper-V second-level paging in the WSL run" and "different compilers: gcc 14 vs MinGW-w64 gcc 14".
- **Assessment (`memassess`):** on Windows, cache bounds come from the real `cache_detail` (bare-metal rule). The `wsl` flag does not apply. A `root-partition` info flag is added when Hyper-V or VBS is active.
- **Thread counts.** The catalogue's scaling ladder adds the physical core count and the full logical count as explicit points (as well as powers of two), so a 16-core, 32-thread machine is measured at 16 and 32 rather than 31.

### 3.8 One machine, two agents
A Windows machine may carry both a WSL2 agent and the native agent. The native agent enrols as a separate host, because `MachineGuid` differs from the WSL machine-id. Classification:

- **Native agent:** physical (standalone).
- **WSL host:** a guest of it (`parent_id` = native host).

The scheduler's existing same-machine rule (`scheduler._group_ids`) then never runs jobs on both at once, with no new code. Results stay in separate host histories, and Compare aligns them as same chassis, different execution environment.

### 3.9 Installer and upgrade (`install.ps1`, served by the server like `install.sh`)
Run from an elevated PowerShell:

```
(the server generates the full command: it pins the CA, downloads install.ps1, verifies it, and runs it with -Server and a one-time token)
```

What it does:
1. Checks the OS build, architecture, single processor group and admin rights.
2. Fetches `manifest.json` and the `win64` zip over TLS with the BenchLab CA pinned, verifies SHA-256 and refuses on mismatch. It extracts to `releases\<ver>` and swaps the junction.
3. Creates `C:\ProgramData\RizoBench\{etc,state,scratch}` with ACLs (`icacls`, inheritance removed). It writes the default policy only if none exists, keeping it on upgrade.
4. Creates the service with `sc.exe create RizoBenchAgent obj= "NT SERVICE\RizoBenchAgent" start= delayed-auto`, failure actions and a description. It enrols with a one-time token (`rizobench_agent enroll`) and starts the service.
5. `-Upgrade` refuses while a job is running (same `state.json` check as Linux). `-Uninstall` stops and deletes the service, removes the binaries and optionally the state, and revokes the large-page grant if it was made.

There is no code signing yet: SmartScreen and Defender treat the binaries as unknown. Integrity rests on the TLS-pinned manifest hash. Authenticode signing is a later decision (it needs a certificate).

### 3.10 Build and server changes
- **`scripts/build-agent-bundle.sh`** gains a `win64` target:
  - cross-compiles `membw.exe`, `memlat.exe` and `rizobench-svc.exe` with `x86_64-w64-mingw32-gcc-posix -static`;
  - adds the CPython embeddable zip from a build cache, verified against a pinned SHA-256;
  - writes the bundle as `rizobench-agent-win64-<ver>-<sha>.zip`, with a per-platform entry in `manifest.json`.
- The build host needs the Debian package `gcc-mingw-w64-x86-64-posix`. The container image build includes it.
- **Server:**
  - `hosts.platform` from enrolment;
  - per-platform install and upgrade commands on the host page;
  - catalogue entries gain a `platforms` field, so the Run page and scheduler skip unsupported tests explicitly;
  - Compare and memassess context as in §3.7;
  - `/agent/install.ps1` route.

## 4. Testing
- **Unit tests on Linux CI:**
  - the Windows platform module tested against recorded fixtures: `GetLogicalProcessorInformationEx` buffers and an SMBIOS (`RSMB`) dump from a real workstation, captured read-only;
  - policy gates with a fake busy-% sampler;
  - the job-object wrapper behind an interface.
- **Native helpers:** the existing Linux tests, plus a cross-compile check (`-Wall -Werror`) for the Windows build in the suite.
- **Integration on real hardware:**
  - install with a test enrolment token against a throwaway BenchLab server;
  - run `dram-qualification` natively at 16 and 32 threads;
  - check cancellation (job killed, scratch removed), agent-crash kill-on-close, upgrade, uninstall and reboot persistence;
  - check that the WSL and native agents never run concurrently.
- **Acceptance:** native 16-thread triad CV ≤ 1% and best/median gap ≤ 2%. Latency passes agree within 2%. Inventory reports the real L3 instances and DIMMs, matching an owner annotation.
