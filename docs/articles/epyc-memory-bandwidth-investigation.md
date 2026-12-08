# An impossible DRAM bandwidth result: anatomy of a cache artefact

*A worked investigation from BenchLab's development (November 2026). It explains why BenchLab's memory methodology
works the way it does. Run numbers refer to the original private installation.*

## The symptom

A 16-core AMD EPYC 7F52 workstation (Zen 2 "Rome", 16 cores / 32 threads, one core per CCX and 16 × 16 MB of L3; a
Supermicro H11SSL-i board; Windows 11 with the BenchLab agent inside WSL2) was benchmarked at several memory
configurations. One scaling run reported a STREAM-style **triad of 281,097 MB/s at 16 threads**.

With 8 channels of DDR4 at 2400 MT/s, the theoretical peak is 8 × 2400 × 8 B = **153,600 MB/s**. The recorded figure is
183 % of what the memory can physically deliver. It was displayed as a DRAM bandwidth figure anyway, because nothing
checked it against physics.

The runs examined, with the memory configuration the owner recorded for each:

| Run | Profile | DIMMs | Ch | MT/s | Theoretical (MB/s) |
|---|---|---|---|---|---|
| #19 | memory-only | 4 × 16 GB Micron DDR4-2666 (running at 3200) | 4 | 3200 | 102,400 |
| #25 | memory-only | 8 × 8 GB Samsung M393A1G43DB0-CPB 2Rx8 DDR4-2133 | 8 | 2133 | 136,512 |
| #26 | memory-only | same | 8 | 2400 | 153,600 |
| #27 | standard ("2666 MT/s run") | same | 8 | 2666 | 170,624 |
| #28 | memory-only | same | 8 | 2666 | 170,624 |

All five runs used the first memory methodology: three 64 MiB arrays (a 192 MiB working set), unpinned threads,
`membw 64 31 24` for `mem.stream`, `membw 64 {1,2,4,8,16,31} 12` for scaling, and a single trial.

| Run | MT/s | `mem.stream` triad (31 thr) | Scaling triad at 16 thr (copy) | Scaling triad at 31 thr | Latency, 512 MiB |
|---|---|---|---|---|---|
| #19 | 3200 (4 ch) | 60,481 | 110,406 (copy 218,783) | 56,718 | 162.1 ns |
| #25 | 2133 | 60,097 | 100,383 (copy 145,261) | 61,969 | 187.0 ns |
| #26 | 2400 | 53,672 | **281,097** (copy 236,427) | 54,677 | 194.0 ns ¹ |
| #27 | 2666 | 23,416 (1 thread) ² | — | — | 146.4 ns at 256 MiB ² |
| #28 | 2666 | 71,347 | 96,636 (copy 222,712) | 55,658 | 153.8 ns |

¹ The #26 latency curve is non-monotonic: 128 MiB measured 212.6 ns, *above* the 512 MiB value. That is single-pass noise of more than 10%.
² Run #27 used the *standard* profile with `max_threads = 1`, and its latency sweep stopped at 256 MiB. It is not comparable with the others.

¹ The latency curve of that run is non-monotonic: 128 MiB measured 212.6 ns, *above* the 512 MiB value. That is
single-pass noise of more than 10 %.
² This run used the *standard* profile limited to one thread, and its latency sweep stopped at 256 MiB.

## Root cause

Three defects combined.

1. **Arrays were sized against the reported cache, not the real one.** The STREAM-style arrays were 4 × the *reported*
   last-level cache. Inside WSL2 the guest sees one 16 MiB L3, but the 7F52 has 16 L3 instances of 16 MB, 256 MB in
   total. Each array was therefore 64 MiB, and the 192 MiB working set was *smaller than the real L3*.
2. **Threads were unpinned and only one trial was taken.** At 31 threads, SMT sharing, Hyper-V vCPU placement and
   stragglers dominate, and nothing recorded the variability.
3. **Nothing checked the result against a physical limit.** No memory configuration or theoretical peak was stored.

Step by step, from configuration to the recorded number:

1. The inventory reported a total last-level cache of 16 MiB: what `lscpu` shows inside WSL2.
2. The scaling test sized each array at 4 × 16 MiB = 64 MiB: three arrays, 192 MiB.
3. At 16 threads, each thread's static slice was 192 / 16 = 12 MiB. The 7F52 has one core per CCX and 16 MB of L3 per
   CCX. After first touch and warm-up, each slice sat in the L3 of the core streaming it.
4. The best of 12 repetitions was taken. With every slice cache-resident, wall time was set by L3 bandwidth: about
   16 × 17.5 GB/s ≈ 281 GB/s aggregate.
5. At 31 threads the slices shrink, but SMT pairs share an L3 and placement is uncontrolled, so locality is lost and the
   result collapses to about 55 GB/s.
6. The parser took the maximum over all thread counts as the "peak".

So **281,097 MB/s is aggregate L3 bandwidth**. That point is 3.5 × every lower thread count, and falls to 54,677 MB/s at 31
threads. Copy at 16 threads exceeded the theoretical DRAM peak in every run examined (by 6 % to 114 %). The 31-thread
values were not trustworthy either: they *did not follow the memory configuration*. Four channels at 3200 MT/s
(102 GB/s theoretical) gave the same 60 GB/s as eight channels at 2133 (137 GB/s theoretical), 2400 came out slower than
2133, and 2666 came out 33 % faster than 2400. No conclusion about memory speed or channel count could be drawn from
that data.

## Other defects found on the way

| Area | Finding | Severity |
|---|---|---|
| STREAM-style sizing | 4 × *reported* LLC only, L2 ignored, virtual topologies trusted. Wrong by 16 × on this WSL2 guest. A Xeon Gold 6230 KVM guest also misreported (one 16 MiB L3 against 27.5 MB per socket). | Critical |
| Threading | No pinning; thread count = all vCPUs; no per-thread timing, so stragglers were invisible | High |
| Trials | Best-of-repetitions within one process, one process per test, no spread recorded | High |
| Scaling logic | Different thread counts got slices with different cache residency; peak = maximum with no spike detection | High |
| Latency | Page size left to the transparent-huge-page (THP) policy; one unpinned pass per size | Medium |
| Comparability | Workload version ignored for memory; cache-resident and DRAM results could be compared | Medium |
| Frontend | Unqualified "DRAM bandwidth" headlines; stored test notes never shown | Medium |
| Byte accounting, kernel validation, parser | Correct (STREAM's convention: 16/16/24/24 B per element for copy/scale/add/triad) | OK |

**Latency page size matters more than expected.** On a Linux guest with THP set to `always` (3 repeats each):

| Mode | 512 MiB set | 1 GiB set |
|---|---|---|
| v1 helper (policy-dependent) | 87.6–88.9 ns | 87.4–89.6 ns |
| v2 `--pages=4k` | 134.8–137.2 ns | 133.2–136.5 ns |
| v2 `--pages=thp` (100% coverage) | 86.8–88.8 ns | 86.9–88.8 ns |

On a THP=always host the old helper silently measured *huge-page* latency. The page-walk component was about 47 ns.

**Sizing inflates results even where topology is only understated.** On the Xeon guest at 6 threads, the old sizing
(3 × 64 MiB, unpinned) gave a triad of 51,340–53,116 MB/s; the new automatic sizing (3 × 512 MiB, pinned) gave
49,592–49,716 MB/s. That is 4–7 % inflation without any dramatic topology error.

## What changed: methodology 2

The corrections became BenchLab's memory methodology 2 (workload version 2), described in
[METHODOLOGY.md](../../METHODOLOGY.md):

- **Cache bound.** On bare metal, L2 + L3 summed over distinct instances. On a virtual AMD guest, L3 per instance ×
  physical cores + L2 (virtual topology is not trusted). On a virtual Intel guest, 2 × the reported value.
- **Sizing.** Each array is at least 4 × the cache bound and at least 256 MiB. If the memory budget forces it lower, the
  result is marked as not DRAM-qualified, and the sizing basis is recorded with the result.
- **Pinning.** Threads are pinned in spread order: one per physical core first, SMT siblings last.
- **Trials.** Independent processes; the headline is the median of trial bests, with minimum, maximum and coefficient of
  variation. Per-thread times give an imbalance figure.
- **Span timing.** Each repetition is timed from the earliest thread start to the last thread finish, so a late-starting
  thread cannot inflate the result.
- **Scaling.** The same working set at every thread count. Spikes (more than 1.5 × all lower counts, then falling back)
  are flagged and excluded from the peak.
- **Latency.** 4 KiB pages with 3 pinned passes, plus a huge-page pass at the largest set with the obtained coverage
  read back from `/proc/self/smaps`.
- **Plausibility assessment.** Every stored memory result is classified when read (`dram`, `cache-assisted`,
  `implausible`, …) against the cache bound and, when a memory configuration is recorded, the theoretical peak
  (channels × MT/s × 8 B). Flags:

  | Flag | Level |
  |---|---|
  | `exceeds-theoretical` | crit |
  | `near-theoretical` (≥ 95%) | warn |
  | `working-set` | warn |
  | `working-set-minor` | info |
  | `slice-fits-l3` | warn |
  | `scaling-spike` | warn |
  | `imbalance` (> 1.5) | warn |
  | `variability` (CV > 5%) | warn |
  | `non-monotonic` (latency) | warn |
  | `methodology-1` | info |
  | `wsl` | info |

  Values are explained, never hidden or clamped. Compare refuses cache-assisted and implausible results, and never
  compares results from different workload versions.

## Validation against reference STREAM

The new `membw` helper was checked against John McCalpin's STREAM 5.10 (`stream.c`, built with
`-O2 -march=x86-64-v2 -fopenmp -mcmodel=medium -DNTIMES=12`, `OMP_PROC_BIND=spread OMP_PLACES=cores`, array size matched
to each membw size; every run printed "Solution Validates") on a 12-vCPU Xeon Gold 6230 KVM guest, at up to 6 threads.
Medians of 3 or 5 trials, all MB/s:

| Array | Threads | membw triad | STREAM triad | Ratio | Scale ratio | Add ratio | Copy ratio | membw triad CV |
|---|---|---|---|---|---|---|---|---|
| 512 MiB | 1 | 13,612 | 13,781 | 0.988 | 1.009 | 0.992 | 0.684 | 1.4% |
| 512 MiB | 2 | 26,022 | 26,230 | 0.992 | 0.995 | 0.996 | 0.657 | 0.8% |
| 512 MiB | 4 | 42,948 | 43,586 | 0.985 | 0.990 | 1.000 | 0.647 | 0.4% |
| 512 MiB | 6 | 49,516 | 50,064 | 0.989 | 0.991 | 0.991 | 0.661 | 0.5% |
| 256 MiB | 1–6 | — | — | 0.980–0.985 | 0.985–0.993 | 0.988–1.001 | 0.650–0.689 | 0.5–0.7% |
| 64 MiB | 1–6 | — | — | 0.973–1.023 | 0.984–1.030 | 0.990–1.058 | 0.685–0.733 | 0.8–1.6% |
| 16 MiB | 6 | 74,145 | 50,637 | 1.464 | 1.343 | 1.449 | 1.213 | 16.6% |
| 4 MiB | 4–6 | — | — | 1.43 | 1.20–1.35 | 1.40–1.57 | 1.02–1.32 | 5.6–11.8% |

- **At DRAM sizes, triad, scale and add agree with reference STREAM within about 2 %.** membw is consistently 1–2 % lower,
  plausibly from its per-thread barrier and timing overhead.
- **Copy differs by design.** Compiled STREAM's copy kernel calls `memcpy`, and glibc uses non-temporal stores for large
  copies, so no write-allocate read happens while STREAM still counts 16 B per element. membw's explicit loop does incur
  write-allocate. **Use triad as the headline.**
- **At cache-resident sizes the two tools disagree by 1.2–1.6 × and both are unstable** (CV up to 17 %). That is exactly
  the regime the first methodology was measuring on the EPYC.

## Re-measurement

The workstation was re-measured with methodology 2 at 2666 MT/s with 8 × 8 GB on 8 channels: profile
`dram-qualification`, 5 repeats, automatic sizing to 3 × 1,056 MiB (a 3.1 GiB working set, 4.0 × the 264 MiB cache
bound), with the Windows side idle (4 % CPU) and WSL load under 0.1.

| Run | Agent / timing | Threads | Triad (median of 5 trial bests) | Trial range, CV | Median repetition | Best/median gap | Imbalance | Read | Copy |
|---|---|---|---|---|---|---|---|---|---|
| #31 | 2.1.0 / thread-0 clock | 16 | 94,200 | 93,125–95,810, 1.1% | 87,325 | +7.5% | 1.67 | 113,954 | 80,435 |
| #32 | 2.1.0 / thread-0 clock | 31 | 97,058 | 96,642–97,902, 0.5% | 95,086 | +2.0% | 1.47 | 126,203 (one trial 218,525) | 84,192 |
| #33 | 2.1.1 / span | 16 | 93,877 | 92,257–94,880, 1.1% | 87,444 | +8.0% | 1.75 | 111,871 | 82,490 |
| **#34** | **2.1.1 / span** | **31** | **95,660** | **95,617–95,874, 0.1%** | **95,264** | **+0.5%** | 1.47 | 115,973 | 82,513 |

All values are MB/s. Theoretical peak: 170,624 MB/s.

All values are MB/s. Theoretical peak: 170,624 MB/s. The first two runs used an agent build whose timing started at
thread 0. The last two used span timing.

Scaling (triad), last run:

| Threads | Best | Median repetition |
|---|---|---|
| 1 | 25,048 | — |
| 2 | 44,270 | — |
| 4 | 69,833 | 58,147 |
| 8 | 87,096 | — |
| 16 | 94,259 | 87,907 |
| 31 | 95,409 | 95,142 |

Latency at 1 GiB:

| | 4 KiB pages | Huge pages (100% coverage) |
|---|---|---|
| Across all four runs | 159.2–162.6 ns | 141.2–143.6 ns |
| Pass spread | 0.05–2.7% | |

| Level | Latency |
|---|---|
| L1 | 1.05 ns |
| L2 (up to 256 KiB) | ~3.1 ns |
| L3 (1–8 MiB) | ~11–17 ns |
| DRAM | 109 ns at 32 MiB, 160 ns at 1 GiB, as TLB reach runs out |

## Findings

1. **The qualified sustained DRAM bandwidth at 2666 MT/s is about 95.7 GB/s** (CV 0.1 %, best/median gap 0.5 %, no
   warnings): 56 % of theoretical by STREAM's byte count. STREAM-style triad does not count write-allocate reads; actual
   traffic is 32/24 of the counted figure, about 127.5 GB/s, or **75 % of theoretical**. The read-only kernel reaches
   116 GB/s (68 %). Both are healthy for Zen 2 without non-temporal stores (inferred from typical published STREAM
   efficiencies, not measured here).
2. **The old figures were wrong in both directions.** At the same 2666 MT/s, the old 31-thread triad (71,347 MB/s) was
   25 % *low* (unpinned stragglers), while its 16-thread copy (222,712 MB/s) was 31 % *above the physical peak* (L3
   bandwidth).
3. **A thread-0 timing defect was real but small at the headline level.** It produced one impossible trial (read
   218,525 MB/s, now classified `implausible`) and inflated one triad by about 1.5 %. Span timing recorded a median start
   skew of 0.34 ms at 16 threads and 0.81 ms at 31.
4. **16-thread runs inside WSL2 still vary between repetitions** (best 8 % above median, imbalance 1.6–1.8), even with
   one pinned thread per core: Hyper-V and the Windows scheduler can still move or share physical cores (inferred). The
   4-thread point was bimodal in every run, consistent with some vCPU placements sharing a CCD's link to the I/O die
   (inferred). Use the all-thread figure or the median repetition, not best-of results. The `best-median-gap` flag says
   so on the result page.

## WSL2 and other virtualisation caveats

- **Scheduling.** Hyper-V schedules the guest's vCPUs onto physical threads and may move them. Pinning inside the guest
  binds vCPUs, not physical cores. Windows activity competes for the same cores with no guest-visible signal apart from
  per-thread imbalance.
- **Cache topology.** The guest sees one L3 instance, so the virtual-AMD cache bound is applied instead of trusting it.
- **Memory.** WSL2 memory is a dynamic Hyper-V allocation; guest-physical contiguity, and so huge-page coverage, is not
  guaranteed. The latency test reports the coverage it obtained.
- **NUMA.** Not exposed; NPS settings cannot be observed from inside the guest.

WSL2 results can qualify as DRAM measurements under methodology 2, but they carry a `wsl` flag and should be compared
only with other WSL2 runs on the same machine. A native Windows agent (BenchLab 2.3) or bare-metal Linux removes the
Hyper-V layer: see [WINDOWS-AGENT-DESIGN.md](../WINDOWS-AGENT-DESIGN.md).

## Uncertainties

- Only one memory speed (2666 MT/s) was re-measured. The methodology-2 figures for the other configurations are
  unknown.
- WSL2 vCPU placement is not observable from the guest. Pinning reduces the noise but cannot guarantee one vCPU per
  physical core.
- The old latency ordering across memory speeds (2666 < 3200 < 2133 ≈ 2400) might reflect Rome's FCLK coupling (3200
  MT/s runs decoupled), but that is an inference from single-pass data with more than 10 % noise.
- The copy discrepancy with reference STREAM depends on the glibc version's `memcpy` strategy; other systems may differ.
- The 25 % "cache-assisted" threshold in the assessment is a judgement, documented in `benchlab/memassess.py`.

## Lessons

- **Never trust a virtual machine's view of the cache.** Size against the real topology, or a conservative bound.
- **A bandwidth figure without a physical ceiling next to it is a guess.** Record the memory configuration and compare
  against channels × transfer rate × 8 bytes.
- **Best-of-N hides placement luck.** Report medians, spread and per-thread imbalance.
- **Scaling curves should be monotonic or explained.** A spike at exactly the core count is a cache signature, not a
  result.
- **Keep the history.** Old results were reclassified when read, never rewritten, so the investigation remains
  reproducible from the stored data.
