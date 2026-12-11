# BenchLab on Windows

The Windows x64 agent runs native CPU tests (`cpu.native`, `cpu.native_scaling`) and memory tests (`mem.stream`,
`mem.stream_scaling`, `mem.latency`). [OpenCL tests](GPU-BENCHMARKS.md) are an opt-in preview and have not been
exercised on Windows. Unsupported tests are skipped. Windows uses the same signed protocol, scheduler, leases
and results schema as Linux and macOS. See the [original design](WINDOWS-AGENT-DESIGN.md) for the memory-only phase.

Requirements:
- Windows 10 21H2 or later, Windows 11, or Server 2019 or later;
- x86-64, one processor group (64 logical CPUs or fewer);
- Windows PowerShell 5.1, the built-in "Windows PowerShell" (PowerShell 7 cannot pin the CA in the bootstrap and is refused);
- outbound HTTPS to BenchLab.

Nothing else is installed: the bundle carries the official CPython embeddable package and the native helpers.

## Enrol a Windows machine

1. **Hosts → Add host**, choose **Windows** and a classification. *Standalone* suits a workstation; *Physical* gets the production policy. *Container* is refused on Windows.
2. Copy the command and paste it into an **elevated Windows PowerShell** on the target ("Run as administrator"). It:
   - verifies TLS against the embedded CA from the first request;
   - downloads `install.ps1` and the win64 bundle and checks the bundle SHA-256 against the server manifest;
   - creates the `RizoBenchAgent` service, writes the default local policy if none exists, enrols and waits for the first heartbeat.

   **It never runs a benchmark.**
3. Review `C:\ProgramData\RizoBench\etc\policy.conf`, then `Restart-Service RizoBenchAgent` if you change it.

From the server shell instead of the UI (the token is not displayed):

```bash
sudo benchlab-admin enroll-command --platform windows --class standalone --name "win-workstation" > enrol.ps1
```

Run the content of `enrol.ps1` in the elevated PowerShell on the target, then delete the file: it holds a single-use
token.

A machine with both a WSL2 agent and a native agent appears as two hosts. Make the WSL host a guest of the native host (**Hosts → WSL host → Edit → Runs on physical host**) so the scheduler never runs both at once.

## Service, files and policy

| What | Where |
|---|---|
| Service | `RizoBenchAgent`, delayed-auto start, runs as the virtual account `NT SERVICE\RizoBenchAgent` (no password, no interactive logon, not an administrator) |
| Releases | `C:\Program Files\RizoBench\releases\<version>-<sha12>`, active one via the `current` junction; the previous release is kept |
| Policy, CA | `C:\ProgramData\RizoBench\etc` (writable only by Administrators and SYSTEM) |
| Credential, spool, logs | `C:\ProgramData\RizoBench\state` (service account Modify; inheritance removed) |
| Default scratch | `C:\ProgramData\RizoBench\scratch` |

`rizobench-svc.exe` is a small native service host. It starts `python.exe -I -m rizobench_agent run` inside a Job Object that kills the agent and everything under it if the service host stops or crashes. It restarts the agent with back-off (2 s up to 60 s) and stops for good if the server revokes the host. Logs are `state\logs\service.log` and `state\logs\agent.log` (UTF-8: read them with `Get-Content -Encoding UTF8`).

Every benchmark step runs in its own Job Object. The process is created suspended and resumed only after it is in the job, so it can never run outside it. The job has:
- kill-on-close;
- at most 4 processes;
- a per-process committed-memory cap of the policy's `max_mem_mb` plus 64 MiB.

Cancellation, a step timeout, lease loss or an agent crash all end the job.

Policy differences from Linux:
- **Load gate:** `max_cpu_busy_pct` (physical 15, others 30), the CPU busy percentage over one second, replaces `max_load_per_cpu`. The heartbeat reports `cpu_busy_pct`, and `loadavg` is null.
- **Scratch:** must be a local fixed drive with a drive letter, formatted NTFS or ReFS. Network shares, RAM disks, removable media and relative paths are refused, and the real path is checked after resolving links.
- **Agent refuses to run elevated.** `rizobench_agent run` exits if started as an administrator; use the service.

```powershell
Get-Service RizoBenchAgent
Restart-Service RizoBenchAgent
& "C:\Program Files\RizoBench\current\python\python.exe" -I -m rizobench_agent status
```

### Large pages (optional)

The latency test's large-page pass needs `SeLockMemoryPrivilege` ("Lock pages in memory"). It is **off by default**, because it is a local security-policy change. Without it the pass is recorded as unavailable and the 4 KiB pass still runs. To enable it, from an elevated Windows PowerShell:

```powershell
& "C:\Program Files\RizoBench\current\install.ps1" -Server https://benchlab.example.internal -Upgrade -EnableLargePages
```

This grants the right to `NT SERVICE\RizoBenchAgent` only and adds it to the service's required privileges. It also writes `etc\large-pages.granted`, so uninstall revokes it again.

## Upgrade and uninstall

After a server deployment, **Settings → Agents** lists outdated Windows agents and shows the upgrade command. From an elevated Windows PowerShell on the host:

```powershell
& "C:\Program Files\RizoBench\current\install.ps1" -Server https://benchlab.example.internal -Upgrade
```

It fetches the Windows manifest over the pinned CA and verifies the bundle hash. It refuses while a job is running (`-Force` overrides), keeps policy and credential, and switches the `current` junction only after the new release is staged. Agents are never upgraded remotely.

```powershell
& "C:\Program Files\RizoBench\current\uninstall.ps1"           # add -KeepConfig to keep policy.conf and ca.pem
```

Uninstalling removes the service, release files, state and default scratch, and revokes the large-page right if the installer granted it. Then revoke or remove the host in BenchLab. Server-side history is kept.

## Comparability

Native Windows memory results use the same helper source and workload versions as Linux, so they compare directly with WSL2 or Linux runs of the same machine. Platform, compiler and page mode are recorded with each result.

On Windows the cache bound comes from the real topology (`GetLogicalProcessorInformationEx`), so arrays are sized against all L3 instances. A `root-partition` information flag marks runs where Hyper-V or VBS is active: the host OS then itself runs on the hypervisor, but with direct page tables for its own memory. The `wsl` flag does not apply.

There is no RAPL on Windows, so power is unavailable unless measured externally.

## Build and publish

`scripts/build-agent-bundle.sh` builds the Windows bundle when `x86_64-w64-mingw32-gcc-posix` is present (`gcc-mingw-w64-x86-64-posix` on Debian). The container image build always includes it:

```sh
scripts/build-agent-bundle.sh /path/to/out win64     # or: all
```

The build:
- cross-compiles `membw.exe`, `memlat.exe` and `rizobench-svc.exe` statically (`-Wall -Werror`); they import only `KERNEL32`, `ADVAPI32` and `msvcrt`;
- adds the CPython embeddable package pinned in `agent/windows/python-embed.json`, downloaded once into `$RIZOBENCH_BUILD_CACHE` and verified by SHA-256 before use;
- writes the zip deterministically as `rizobench-agent-win64-<version>-<commit>.zip` with `manifest-win64.json`.

The server serves `/agent/install.ps1` (with the bundle hash substituted), `/agent/manifest-win64.json` and the bundle.

The binaries are not Authenticode-signed, so SmartScreen and Defender treat them as unknown. Integrity rests on the TLS-pinned manifest hash.
