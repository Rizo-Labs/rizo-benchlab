# BenchLab on Apple Silicon

BenchLab has a native ARM64 launchd agent for Apple Silicon Macs (since 2.2). It uses the same scheduler, leases, signed agent protocol and results schema as the Linux agent. The macOS package contains relocatable CPython and native benchmark executables, so an enrolled Mac can run without Homebrew, Xcode or Rosetta.

## Enrol a Mac

1. The server needs a CA configured (`BENCHLAB_AGENT_CA_FILE`, automatic in the Docker Compose deployment), because the
   macOS bootstrap always pins an explicit root certificate.
2. Sign in to BenchLab and open **Hosts → Add host**. Choose **macOS (Apple Silicon)** and usually **Standalone**, and
   enter a name.
3. Copy the generated command into Terminal on the Mac and authenticate to `sudo` before the token expires. The
   bootstrap uses macOS's system Ruby to fetch the installer over HTTPS, verified against an explicit store containing
   only the embedded root. It then verifies the ARM64 bundle checksum, enrols and starts the service.
4. Confirm the host shows **Idle** with the expected chip, performance and efficiency core counts, and unified memory.
   Then choose **Run → macos-bounded** for that host. The installer itself starts no benchmark.

From the server shell instead of the web interface, issue the command and pipe it to the Mac's shell:

```sh
ssh admin@benchlab-server 'sudo benchlab-admin enroll-command --platform macos --class standalone --name "Studio M4"' \
  | /bin/bash
```

The command carries a single-use secret, so keep it within the target Terminal session.

## Service and policy

The launchd daemon is `com.rizobenchlab.agent` (agents installed before 2.5.0 used an older label; the 2.5.0 installer and uninstaller recognise it). The program runs as the non-login `_rizobench` account. Releases, certificate and policy are root-owned under `/Library/RizoBenchLab`. Agent state, HMAC credentials and pending results are in the service's mode-0700 directory at `/var/db/rizobench-agent`. The credential file is mode 0600. The Python client verifies the pinned CA and hostname, and declines redirects. The Mac makes only outbound HTTPS requests.

The default policy caps a job at two workers, 768 MiB of benchmark memory, a 256 MiB scratch file and 600 seconds. Full-host saturation is disabled. The agent checks load and available memory at admission and checks memory headroom while running. A native process supervisor applies CPU-time and file-size limits to each fixed workload and cleans up its group if the agent exits. The runner also stops the group on cancellation, step timeout or lease loss.

Keep the Mac awake while it may run benchmarks. The agent neither prevents nor detects sleep, and the CPU,
compression, cryptography, storage and memory-bandwidth tests time themselves with a clock that keeps counting while
the Mac sleeps, so a run that overlaps sleep reports low figures without an error. A sleeping Mac, for example one with
its lid closed, still wakes briefly in the background for maintenance and Power Nap, and the agent can accept a job
during such a wake and run it across the next sleep. Leave the lid open, turn off automatic sleep on power adapter
(System Settings, or `sudo pmset -c sleep 0`), and do not put the Mac to sleep while runs may be scheduled.

Use the upgrade command from the macOS enrolment dialog. It verifies the new release, checks for an active job, preserves local policy and credentials, and changes the active release only after staging. Inspect and restart the service with:

```sh
sudo launchctl print system/com.rizobenchlab.agent
sudo launchctl kickstart -k system/com.rizobenchlab.agent
```

Uninstall with `sudo /Library/RizoBenchLab/current/uninstall.sh` (`--keep-config` keeps `/Library/RizoBenchLab/etc`).
macOS can refuse to let root delete the hidden `_rizobench` account: it checks the deletion against the Full Disk Access
of the app running the command. The uninstaller then removes everything else, keeps the account and its group, and
prints the commands to delete them once that app has Full Disk Access (this last step is untested). A
later install reuses the account. Revoke the host in BenchLab when retiring it. Server-side benchmark history remains
available.

## Catalogue and comparison

| Test ID | Measurement | Comparison scope |
| --- | --- | --- |
| `mac.cpu.native` | Fixed scalar integer kernel, one worker and configured workers | Match native kernel, version and worker count. |
| `mac.compress.native` | Deterministic input, system zlib compression | Match level, input and tool version. |
| `mac.compress.7zip` | Optional 7-Zip built-in rating via a native ARM64 `/opt/homebrew/bin/7zz` | Match tool version, dictionary and worker count. The agent reports skipped when unavailable. |
| `mac.crypto.native` | System CommonCrypto AES-256-CBC and SHA-256 throughput | Match API, algorithm and block size. |
| `mem.stream`, `mem.stream_scaling` | Methodology-2 STREAM-style kernels, repeated trials, timing from earliest worker start to last finish | Align placement, trial count, array size and thread count. BenchLab records cross-platform placement differences. |
| `mem.latency` | Dependent random pointer chase using the measured base page size | Align set sizes, page size and placement. Realized 16 KiB Apple Silicon pages and Linux 4 KiB or huge-page modes exercise different TLB behavior. |
| `mac.storage.native` | Local disposable file, sequential throughput and random 4 KiB reads | Match filesystem, cache mode and test shape. Separate from Linux fio tests. |

The STREAM-style workloads use the corrected span timer, identical byte accounting and the existing spike and variability checks. Darwin sizing includes a conservative allowance for cache that macOS does not expose. Each automatically sized array targets at least 256 MiB and four times the working cache bound. Apple publishes 120 GB/s for M4 and 273 GB/s for M4 Pro. These are upper bounds for plausibility checks, while real CPU throughput depends on worker placement and contention from the GPU and other unified-memory users. [Apple Mac mini specifications](https://support.apple.com/en-gb/121555)

macOS exposes performance levels and the cache sharing of CPU clusters through `sysctlbyname`. Worker placement, migration and core selection belong to the scheduler. QoS can influence placement. It provides no verified per-core affinity for these benchmarks. The agent records scheduler-managed placement and actual page size. NUMA placement, a controlled huge-page pass and privileged power or temperature sampling are unavailable. Use a wall meter for whole-machine energy. [Apple processor and cache capabilities](https://developer.apple.com/documentation/kernel/1387446-sysctlbyname/determining_system_capabilities) · [Apple Silicon performance tuning](https://developer.apple.com/documentation/apple-silicon/tuning-your-code-s-performance-for-apple-silicon/)

## Qualification

2.5.0 was partly qualified, in two parts. The root installation would replace an existing BenchLab agent on the test
Mac, so there the agent ran as an ordinary user, against the real hardware. That part covered inventory, benchmarks,
worker allocation, policy refusals, a 75-second server outage during a job, and the installer's upgrade guard tested
against the agent's own state during a job and when idle. The documented root installation ran, with pre-release
builds of 2.5.0, in a disposable macOS 27.2 virtual machine on the same Mac. That part covered enrolment, TLS pinning,
launchd ownership, the default policy, restart after `kill -9`, reboot persistence, uninstall, and an upgrade to a test
build of the next version that kept the agent's identity. A repeated upgrade left the local policy file unchanged.

Three things were not exercised on macOS. In the virtual machine, the load check refused benchmark jobs, correctly for
a physical host whose guest was busy. As a result, neither jobs under launchd nor an upgrade attempted during a job
were seen there. The uninstaller's handling of an account that macOS keeps was corrected after that run and is covered
by tests only. Other Mac models and macOS releases before 27 are untested. The benchmark results below were
checked with the Mac awake; runs made while it was asleep with the lid closed returned low figures, as described under
[Service and policy](#service-and-policy).

## Example: Apple M4 Pro

The 2.5.0 qualification ran the released agent as an ordinary user on an Apple M4 Pro Mac with macOS 27.3,
8 performance and 4 efficiency cores, 24 GiB of unified memory and 16 KiB base pages. The run used the installer's
default policy and the `macos-bounded` profile. That policy allows two workers, a 256 MiB scratch file and no
saturation. The agent's inventory matched `sysctl` in every field.

| Workload | Measured result |
| --- | --- |
| Integer loop | 721 million ops/s at one worker, 1.42 billion at two (1.95×) |
| zlib compression | 605 MiB/s at one worker, 1,161 MiB/s at two (1.93×) |
| AES-256-CBC and SHA-256 (CommonCrypto) | about 1,800 and 3,040 MiB/s |
| STREAM-style triad, two workers | about 220 GB/s |
| Pointer chase | about 115 ns at 256 MiB |
| Buffered APFS scratch, 256 MiB | 9,300 to 10,000 MiB/s write, 18,400 to 20,900 MiB/s read, 1.5 to 1.7 million random-read IOPS (three runs) |

With `max_workers = 8` in the local policy, the integer loop scaled 7.0× across eight workers. Repeated passes can land
on different core types. Buffered APFS scores include caching and are unsuitable as raw SSD figures. These samples
characterize the bounded job on this machine at that time.

Before 2.5.0, `mac.cpu.native` and `mac.compress.native` reported the first worker's rate as the multi-worker figure,
and a worker count above one overran a buffer. Version 2 of both workloads reports the aggregate rate. BenchLab does
not compare version 1 results with version 2.

## Build and publish

On an Apple Silicon Mac with the Xcode Command Line Tools and `zstd`, build from a clean checkout. The script verifies
the pinned upstream CPython archives and writes the bundle and its manifest. It takes the licence texts and component
versions of the statically linked libraries from the full upstream distribution. It also checks them against what the
runtime reports and what it links. Then it writes them to `python/licenses/` and to `components` in the manifest. The
build stops if the runtime contains an unknown library or a different version. Tcl/Tk, tkinter, IDLE and pip are
removed from the bundle.

```sh
scripts/build-agent-macos-bundle.sh /path/to/out
```

Publish it by copying the bundle and then `manifest.json` into the server's bundle directory under `macos/`
(`/data/agent-bundle/macos/` in the container), or build the container image with `MACOS_BUNDLE_DIR` pointing at the
output. Check `/agent/macos/manifest.json` afterwards.
