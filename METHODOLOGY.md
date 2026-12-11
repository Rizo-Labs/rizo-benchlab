# Rizo BenchLab benchmark methodology

Every number shown comes from a real tool invocation on the benchmarked host, executed by its agent and recorded with the
exact command line, tool version, parameters (including sample duration), unit, workload version (`v`) and an immutable
host snapshot. Nothing is synthesised, extrapolated or defaulted. The catalogue lives in `benchcore/benchmarks.py`; the
server only chooses tests and numeric parameters (duration 1–60 s, storage file 64–65536 MB (8192 MB before agent 2.4.0), latency set 16–4096 MB (agents ≥ 2.1.0; 1024 MB before), repeats 1–10 (agents ≥ 2.1.0), STREAM
total ≤ 192 GiB, threads ≤ visible CPUs; storage block size, queue depth and fio jobs from agent 2.4.0), and the agent
clamps them again to its local policy.

| Test id | Tool / command (abridged) | Reported metrics |
|---|---|---|
| cpu.int_single / int_multi | `sysbench cpu --cpu-max-prime=20000 --threads=N --time=D` | events/s, mean and p95 event latency (ms) |
| cpu.scaling | same, N = 1,2,4,…,max | events/s, speed-up, parallel efficiency % |
| cpu.per_node | same, pinned per NUMA node with `numactl --cpunodebind --membind` | events/s per node (skipped with one node) |
| cpu.float | `stress-ng --cpu N --cpu-method matrixprod --metrics` | bogo-ops/s (real time) |
| cpu.compress | `stress-ng --zlib N --metrics` (deflate+inflate) | bogo-ops/s |
| cpu.crypto | `openssl speed -evp {aes-256-gcm,sha256,ChaCha20-Poly1305} -bytes 8192 [-multi N]` | MB/s (decimal) |
| mem.seq / mem.rand / mem.scaling | `sysbench memory` 1 MiB seq / 4 KiB rnd, thread ladder — **labelled cache-resident** | MiB/s |
| mem.stream (v2) | `membw` STREAM-style copy/scale/add/triad/read/write, arrays ≥ 4× L2+L3 (≥ 256 MiB), pinned threads, `repeats` trials | MB/s (decimal): median of trial bests, min/max, CV, thread imbalance |
| mem.stream_scaling (v2) | `membw` triad, thread ladder, same working set at every count | MB/s, speed-up; spikes flagged and excluded from the peak |
| mem.numa | `membw` triad bound to node *i* CPUs with memory on node *j* | local vs remote MB/s matrix (skipped with one node) |
| mem.latency (v2) | `memlat --passes=3 --pin --pages=4k` dependent pointer chase, 64 B stride, 16 KiB … `mem_mb`, plus a THP pass at the largest set | ns per load (median of passes, spread), 4 KiB vs huge-page DRAM latency, inferred plateaus |
| sto.seq | `fio --rw=read/write --bs=1M --iodepth=16 --direct=1 --ioengine=libaio` (defaults; see *Storage parameters*) | MiB/s, p99 latency |
| sto.rand | `fio --rw=randread/randwrite --bs=4k --iodepth=32` | IOPS, MiB/s, p99 |
| sto.mixed | `fio --rw=randrw --rwmixread=70 --bs=4k --iodepth=32` | read/write/total IOPS, p99 |
| sto.latency | `fio` 4 KiB, QD1 random read and write (always fixed) | p50/p95/p99/p99.9 µs (p95 a metric from 2.4.0; read from the percentile series for older runs) |

### Storage parameters (agent ≥ 2.4.0, from 3 Dec 2026)
`sto_seq_bs_kib`, `sto_rand_bs_kib` (powers of two), `sto_qd` and `sto_jobs` (fio `--numjobs`, ≤ the permitted workers)
change sto.seq / sto.rand / sto.mixed. `0` means the test default (1 MiB QD16 sequential, 4 KiB QD32 random, 1 job), so
default runs produce exactly the job records older agents did and stay comparable with them. Non-default values are part
of comparability. A server never sends these keys to an older agent: at defaults they are stripped, otherwise the run is
refused with "needs agent 2.4.0". The scratch target is chosen per run from the host's policy `[scratch]` names; the
composer shows each host's path, filesystem and free space.

### Native CPU kernels (cpubench 1, agent ≥ 2.7.0)
One C source (`benchcore/native/cpubench.c`) built for Linux (gcc, static), Windows (MinGW-w64) and macOS (clang), all with
`-ffp-contract=off` so the FP kernel is a separate multiply and add everywhere. The integer kernel is the macOS
`mac.cpu.native` loop verbatim. Every worker is released by a barrier, runs for D seconds on its own monotonic clock and
reports work ÷ the time it actually ran; the multi-worker figure is the sum (aggregation v2; the defect fixed in macbench
v2 cannot recur). The FP chains are latency-bound by design, so vectorisation does not change the result: the figure
tracks sustained clock and FP latency, not peak vector throughput.

*Placement* (Linux and Windows): one logical CPU of every physical core before any SMT sibling, and cores alternate
between NUMA nodes, so on a two-socket host N workers are split evenly between the packages (on a 2 × 12-core machine: 1 → socket 0, 2 → one
per socket, 24 → every core once, 48 → every logical CPU). Each result records the CPU, node and SMT sharing of every
worker; a count above the permitted CPUs is flagged as oversubscribed. macOS cannot bind threads, so runs there are
scheduler-managed. Windows: processor group 0 only (≤ 64 logical CPUs).

*Comparability*: the same test id on every platform. Placement is a recorded parameter, so a pinned (Linux/Windows) and
a scheduler-managed (macOS) run are not compared; helper version and workload version must match. Platform, compiler,
execution environment (bare metal, WSL2, root partition) and SMT sharing are shown as context. `cpu.native` never
compares with the sysbench tests: different tool, different workload.

*Dispatch*: an agent from 2.7.0 reports the tests it can run (its platform's catalogue, less any whose native helper is
missing). The server sends a test only to an agent that reported it; an agent that reports nothing (2.5.0 and earlier)
is offered only tests every such agent has. Profiles span platforms: the Run page lists, per host,
each test that host will skip and why, and the run records those tests as *skipped* with the reason. The CLI does the
same for profiles; an explicit `--tests` list or API call without `skip_unavailable` is refused as before.

### GPU (agent ≥ 2.7.0)
Native compute (`gpu.compute`, `gpu.memory`, `gpu.sustained`, the `gpubench` helper through OpenCL) and browser
rendering (`web.*`, measured by the GPU page in the browser of the device being judged) are separate families with
separate metric keys. Nothing combines them into a score. Method, device selection, software-rendering detection,
how to enable the tests on a host, and what has been physically validated: [docs/GPU-BENCHMARKS.md](docs/GPU-BENCHMARKS.md).

### Thread ladder
Scaling tests (`cpu.scaling`, `cpu.native_scaling`, `mem.scaling`, `mem.stream_scaling`) step 1, 2, 4, … up to the run's threads and also
include the host's topology marks: the physical-core count (SMT on/off boundary) and, on multi-node hosts, the CPUs of one
NUMA node. A 36-thread run on an 18-core Gold 6254 measures 1, 2, 4, 8, 16, 18, 32, 36.

## Cache-resident vs DRAM bandwidth
`sysbench memory` walks one per-thread buffer of the block size; with 1 MiB blocks that buffer stays in cache, so its
figures are cache/memory-subsystem throughput and are labelled *cache-resident* everywhere. Sustained DRAM bandwidth comes
from `membw` (`benchcore/native/membw.c`, an original STREAM-style implementation). MB/s is decimal, as in STREAM. Bytes
counted per element: copy 16, scale 16, add 24, triad 24, read 8, write 8 (STREAM's convention: no write-allocate
traffic counted). Results are validated against closed-form values so the work cannot be elided.

### Methodology 2 (workload v2, agent ≥ 2.1.0, from 24 Nov 2026)
* **Sizing.** Each array is at least 4× the cache that could hold it (STREAM's rule) and at least 256 MiB. The cache
  bound is L2 + L3 summed over all instances on bare metal. Virtual topologies are not trusted: on AMD guests (WSL2,
  KVM) the bound is L3-per-instance × physical cores + L2, because Zen parts have one L3 per CCX (EPYC 7F52: 16 × 16 MB)
  and hypervisors commonly present one; on Intel guests it is 2× what is reported. The array is reduced to fit the
  memory budget; if that drops it below the rule the result is marked `dram_qualified: false` and classified
  *cache-assisted*. `params.sizing` records the bound, its basis and the array-to-cache ratio.
* **Threads** are pinned (`pthread_setaffinity_np`) in spread order: one per physical core first, SMT siblings last.
  Each thread's own time is recorded; `imbalance` = slowest / fastest thread. Above 1.5 the wall time is measuring
  stragglers (descheduled vCPUs, host contention).
* **Timing** (native 2.1, agent ≥ 2.1.1): a repetition is the span from the earliest thread's start to the latest
  thread's end. Native 2.0 (agent 2.1.0 only) started the clock on thread 0 after the barrier, which under-timed
  repetitions whenever thread 0 was descheduled and biased the best-of headline upwards; found on a WSL2 guest on an EPYC 7F52
  (best repetition 7–9% above the median at 16 threads, one trial reading 218 GB/s). The assessment flags
  `best-median-gap` (best > 1.05× median repetition) and checks every trial, not only the headline, against the
  theoretical peak. The tool version differs, so Compare keeps 2.0- and 2.1-timed results apart.
* **Repeats.** `repeats` independent processes each take the best of their repetitions; the headline is the median of
  those bests, with min, max and CV reported. Differences under about 2× the CV are noise.
* **Scaling** uses the same working set at every thread count. A point more than 1.5× every lower thread count that
  falls back at higher counts is flagged `scaling-spike` and excluded from the peak.
* **Copy is not comparable with reference STREAM.** Compiled STREAM 5.10 turns its copy loop into `memcpy`, and glibc
  uses non-temporal stores for large copies, which skip the write-allocate read; reference copy therefore reads ~1.4–1.5×
  higher than `membw` copy. Triad, add and scale agree with reference STREAM within ~2% at DRAM sizes (validated on
  a Xeon Gold 6230 KVM guest, 24 Nov 2026). Use triad as the headline.

### Methodology 1 (workload v1, agent 2.0.x, before 24 Nov 2026)
Arrays were 4× the *reported* last-level cache only (L2 ignored, virtual topologies trusted), threads were unpinned and a
single trial was taken. On a WSL2 EPYC 7F52 that gave 64 MiB arrays against 256 MB of real L3, so its "DRAM" figures were
largely cache bandwidth. v1 results are kept as recorded and are marked not comparable with v2.

## Physical-plausibility assessment
`benchlab/memassess.py` evaluates every stored STREAM/latency result at read time (never rewriting it) and returns flags
(crit / warn / info) plus a classification per test: `dram`, `dram (methodology 1)`, `cache-assisted`, `implausible`,
`dram+tlb (...)`. The theoretical DRAM peak is channels × MT/s × 8 bytes, taken from an owner-supplied **memory
annotation** on the run (`benchlab annotate-memory RUN --dimms … --channels N --mt-s N`, or the form on the
result page; audited as `run.annotate`). Any value above the peak is `exceeds-theoretical` (crit, *implausible*); ≥95%
is `near-theoretical` (sustained STREAM rarely exceeds ~85%). Other flags: `working-set` / `working-set-minor`,
`slice-fits-l3`, `scaling-spike`, `imbalance`, `variability`, `non-monotonic` latency, `wsl`. Compare refuses to compare
a memory test classified *cache-assisted* or *implausible*.
Native Windows runs size arrays from the real cache topology (`GetLogicalProcessorInformationEx`: all L3 instances), as on
bare metal. They carry an info flag `root-partition` when Hyper-V or VBS is active (the host OS runs on the hypervisor,
but without second-level page walks for its own memory, unlike WSL2), and never the `wsl` flag.

## DRAM qualification profile
`dram-qualification`: `mem.stream`, `mem.stream_scaling`, `mem.latency`, 10 s, `repeats` 5, `mem_mb` 1024. Run it with
the host otherwise idle and record the memory annotation before comparing memory configurations. Needs agent ≥ 2.1.0
(older agents are sent only the keys they understand and are refused jobs that need the new ones).

## Memory-latency helper and plateaus
`memlat` links 64-byte nodes into a single random cycle (Sattolo shuffle), **verifies the cycle visits every node**,
warms it, then chases `p = *p` through `volatile` loads. Reported ns/load = elapsed / loads. Cache plateaus are
*inferred*: consecutive working sets whose latency rises by more than 35 % mark a boundary; each plateau is shown with
its median latency next to the cache sizes the OS reports.

v2 controls page size with `madvise`: `--pages=4k` (default, `MADV_NOHUGEPAGE`) so large sets include page-walk cost
independent of the host's THP policy, and one `--pages=thp` pass at the largest set reporting the huge-page coverage
actually obtained (`thp_pct`, from `/proc/self/smaps`). Each size is split into 3 passes (median, min, max) on a pinned
CPU. v1 left page size to the host policy: on a THP=`always` host its large-set values were huge-page latency. Reference
measurement (Xeon Gold 6230 KVM guest, 24 Nov 2026): ~133–137 ns with 4 KiB pages, ~87–89 ns with huge pages; the v1 helper
reported ~87–90 ns there, i.e. the huge-page figure.

On Windows `VirtualAlloc` never uses large pages unless asked, so `--pages=4k` is exact. `--pages=thp` requests
`MEM_LARGE_PAGES` (2 MiB), which needs `SeLockMemoryPrivilege` for the service account (off by default). Without it
the helper exits with "large pages unavailable", the pass is recorded as unavailable with a note, and nothing is
silently measured on 4 KiB pages; `thp_pct` is 100 or 0.

## Power
| Basis | Source | Used for perf/W and TCO |
|---|---|---|
| measured | wall-meter reading entered on a run; BMC Redfish `PowerConsumedWatts` (whole system, PSU input, e.g. iDRAC/iLO/XCC) sampled during the run | yes |
| measured-partial | RAPL package + DRAM counters from the agent's power helper | no — shown separately |
| unavailable | none | no; shown as unavailable, never estimated silently |

Guests inherit their physical parent's Redfish endpoint and are labelled as sharing the chassis.

## Comparability and regressions
Compare aligns metrics against the first selected run. A value is marked not comparable, with reasons, when the workload
version, test parameters (duration, threads, block size, working set, fio job shape) or tool version differ. A different
host is *context*, not a veto. Regression detection compares each host's latest completed value of a headline metric with
the median of up to five earlier comparable runs (at least two) and flags it when worse by more than max(5 %, 3 × the
baseline's median absolute deviation).

The **comparison overview** (Compare page, `/api/compare/overview`) shows a short fixed set of metrics side by side:
CPU (single/multithread integer, float, compression, AES-GCM), memory (STREAM-style triad only, never the cache-resident
sysbench figures; latency at the largest set; NUMA), storage (sequential, 4 KiB random IOPS, QD1 p95/p99) and power (RAPL
CPU package + DRAM power and perf/W, labelled as such; whole-system wall/iDRAC power separately). Complementary runs of
one machine configuration (same host, CPU, sockets, logical CPUs, RAM and benchmark threads, no completed test in common;
e.g. cpu-only + memory-only) share a column; each value names the run it came from and comparability is judged between
the two runs that produced the two values. Differences are oriented per metric (lower latency or power is better).
Peak temperature and sustained frequency are not recorded by the agent and are shown as not recorded.

## Virtualisation effects
A guest measures what the hypervisor lets it see, so read virtual results with that in mind:

* **CPU.** vCPUs may share physical cores with other guests, or be SMT siblings of each other. Steal time, host
  frequency policy and noisy neighbours appear as variance, not as a lower fixed number. The host record shows the
  virtualisation type BenchLab detected (`systemd-detect-virt` or the platform equivalent). Two runs on the same guest
  at different times can differ more than two different guests can.
* **Memory.** The topology presented to a guest (sockets, NUMA nodes, cache sizes) is often simplified or wrong.
  Methodology 2 therefore distrusts virtual cache sizes when sizing STREAM-style arrays (see above). Guest page tables
  add a second level of address translation, which is why latency at large working sets is higher in a guest than on
  the bare host. The 4 KiB vs huge-page latency pair shows how much of that is page-walk cost.
* **Storage.** Direct I/O on a virtual disk measures the virtual device and whatever cache or backing store sits
  behind it (host page cache, write-back controller cache, thin provisioning, a network pool), not necessarily the
  physical media. Results are useful for comparing what workloads in that guest will experience. They are not media
  specifications.
* **WSL2** is a Hyper-V guest. BenchLab flags WSL runs (`wsl`) and applies the virtual-topology sizing rules. Native
  Windows runs carry `root-partition` instead when Hyper-V or VBS is active.
* **Guests of one machine** compete with each other. Record the physical parent on each guest (Hosts → Edit → Runs on
  physical host), so the scheduler never benchmarks two guests of the same machine at once.

## Cache artefacts
The most common way to get an impossible memory-bandwidth figure is a working set that still fits in cache, so the
benchmark measures cache bandwidth and reports it as DRAM. BenchLab guards against this in three ways:

1. **Sizing**: arrays are at least 4× the cache that could hold them, using conservative bounds where the reported
   topology cannot be trusted.
2. **Qualification**: a result whose sizing fell short of the rule is stored with `dram_qualified: false` and
   classified *cache-assisted*. Compare refuses to put it next to DRAM results.
3. **Plausibility**: with a memory annotation (DIMMs, channels, MT/s), any value above the theoretical peak is
   classified *implausible* (`exceeds-theoretical`), and values at or above 95% are flagged.

The worked example in [docs/articles/epyc-memory-bandwidth-investigation.md](docs/articles/epyc-memory-bandwidth-investigation.md)
shows how a 281 GB/s "DRAM" result on an eight-channel DDR4-2133 system (theoretical peak about 136.5 GB/s) came from
a combination of undersized arrays, a virtual cache topology and a timing bias. It then shows how methodology 2
removes each cause.

`sysbench memory` results are always labelled *cache-resident*: with 1 MiB blocks its per-thread buffer stays in
cache, so it never measures DRAM bandwidth.

## NUMA considerations
* `cpu.per_node`, `mem.numa` and the NUMA marks in scaling ladders run only when the host has more than one NUMA node.
  They need `numactl` on Linux.
* Local-vs-remote bandwidth and latency are measured with explicit CPU and memory binding. Everything else runs
  unbound with spread thread placement, which on a multi-node host interleaves local and remote accesses as a normal
  multi-threaded program would.
* Sub-NUMA clustering, NPS modes on AMD and BIOS memory interleaving change both the node count and the per-node
  results. Record them in the run's notes or memory annotation. BenchLab does not read BIOS settings and never changes them.
* Guests rarely see the host's real NUMA layout. A single-node guest on a two-socket host can still be served by both
  sockets' memory.

## Measured energy methodology
* **Measured** means whole-system input power: a wall meter reading you enter on a run (load and idle watts), or a BMC
  Redfish `PowerConsumedWatts` reading sampled during the run (read-only, HTTPS verified, configured per host in
  `SECRETS_DIR/redfish.json`). Only measured power feeds perf/W and TCO energy cost.
* **Measured-partial** means RAPL package and DRAM energy counters from the Linux agent's optional root helper. It
  covers CPU and memory only (no fans, drives, PSU losses or platform), so it is shown separately and labelled, and is
  never used for perf/W or TCO.
* **Unavailable** is shown as unavailable. BenchLab never substitutes a TDP or a nameplate figure.
* A guest that inherits its parent's Redfish endpoint is labelled as sharing whole-chassis power with every other
  workload on that machine.
* Wall-meter accuracy, PSU efficiency at partial load and the sampling interval all limit precision. Treat
  differences under a few percent as noise unless you have repeated measurements.

## Procurement comparisons and their limits
Procurement analysis (perf/£, perf/W, 1/3/5-year TCO) combines measured benchmark results with prices, power tariffs
and running hours that you enter. Limits to keep in mind:

* **Benchmarks are proxies.** The catalogue measures CPU, memory and storage primitives. Your workload may depend on
  things it does not measure (accelerators, network, large caches, specific instructions, licence costs per core).
* **Configuration matters as much as model.** The same CPU with half its memory channels populated, a different power
  profile or another BIOS can differ by tens of percent. Compare runs, not product names.
* **Measured power only.** Candidates without measured power show perf/W and energy cost as unavailable rather than
  estimated. TCO without measured power shows energy cost as unavailable.
* **Prices and tariffs are inputs, not facts.** TCO is `price + years × (watts ÷ 1000 × hours per year × price per
  kWh)` for 1, 3 and 5 years, using the purchase price, electricity price and running hours you supply, in the
  currency you choose (never converted). It does not include cooling or PUE overhead, financing, depreciation, tax,
  support contracts, spares or resale value.
* **Single samples mislead.** Use the *thorough* profile or repeated runs and check the variability BenchLab
  reports before ranking candidates that are within a few percent of each other.

## Safety (agent side)
* Only allow-listed executables run (`sysbench fio stress-ng openssl memlat membw numactl`), argv built from validated
  numbers only — no shell, no user strings. The agent re-validates every job against its local policy (`/etc/rizobench-agent/policy.conf` on Linux; see [AGENTS.md](AGENTS.md)).
* Before each job: 1-minute load per CPU and free memory must be inside the policy, otherwise the job is refused.
* Each tool runs in its own process group with a hard timeout; cancel/timeout sends SIGTERM then SIGKILL to the group.
* Storage tests create one new disposable file inside a policy-named scratch directory in a fresh per-run directory (refused if the path already exists, so no existing file is ever overwritten);
  the guard refuses raw devices, network/tmpfs/FUSE filesystems and volumes short of 2×size + the free-space floor.
  Scratch is removed after every test, on cancel and at agent start.
* Nothing changes governors, BIOS, NUMA, VM, network or storage configuration; `numactl` is only used to bind a process.
* The Linux agent's systemd unit runs as `rizobench` with `NoNewPrivileges`, a read-only system and memory/task limits. The macOS and Windows agents use equivalent unprivileged service accounts (see [AGENTS.md](AGENTS.md)).

## Interpreting results
* Inside a VM, CPU, memory and storage figures include hypervisor and neighbour effects. Every run records `loadavg` and available RAM at start (`run.env`).
* Single samples of a few seconds are noisy (typically ±1–3 %, observed up to ±10 % on latency); use the *thorough* profile or repeat runs and use Compare.
* `stress-ng` bogo-ops are only comparable between identical stress-ng versions/methods. Sysbench events/s is the primary cross-host CPU score.
* Storage direct-I/O numbers on a virtual disk reflect the host cache/backing store, not necessarily the physical media.
* sysbench *random* memory write at many threads can be slower than single thread (contention on the shared region); this is tool behaviour, reported as measured.
* Results from different hosts are directly comparable only for the same workload version and parameters; Compare says why when they are not.
