/* membw - sustained memory bandwidth (STREAM-style methodology, original implementation). Version 2.
 *
 * usage: membw <array_mib> <threads> <repetitions> [pin]
 *   pin 0 (default): threads float under the OS scheduler (the v1 behaviour)
 *   pin 1: thread i is bound to the i-th CPU of a "spread" order over the process's allowed CPUs: one logical CPU per
 *          physical core first (by sysfs core_cpus_list / thread_siblings_list), SMT siblings only after every core
 *          has one thread. Binding keeps each thread's slice of the arrays on the same CPU between repetitions, so
 *          placement is reproducible instead of depending on where the scheduler happened to put threads. Inside a
 *          VM or WSL2 this binds to virtual CPUs only; the hypervisor still decides which physical core runs them.
 *
 * Timing (native 2.1): each repetition is timed from the earliest thread's start to the latest thread's end, using
 * per-thread CLOCK_MONOTONIC stamps. Native 2.0 started the clock on thread 0 after the barrier; a descheduled thread 0
 * then missed the other threads' early work and the best-of selection favoured those under-timed repetitions.
 *
 * Three double arrays a, b, c of <array_mib> MiB each are first-touched by the worker threads that later use them
 * (so pages land on the threads' local NUMA nodes under the default policy). Each thread owns the contiguous slice
 * [n*id/T, n*(id+1)/T) of every array; slices never overlap. Each kernel runs <repetitions> times between barriers.
 * Bytes counted per element (STREAM convention: write-allocate traffic is not counted):
 *   copy  c=a        16   scale b=s*c      16   add c=a+b   24   triad a=b+s*c   24
 *   read  sum+=a      8   write  c=s        8
 * Results are validated against closed-form expected values, so the compiler cannot elide the work.
 *
 * Because each thread re-touches only its own slice, any slice that fits in the cache that thread's core can reach
 * is served from that cache on every repetition. The caller must therefore size the arrays well beyond the *physical*
 * aggregate cache (benchcore.benchmarks.cache_bound), not the cache a guest happens to report.
 *
 * Output (JSON lines, MB/s in decimal megabytes = 1e6 bytes, as STREAM):
 *   {"meta": ...}                         version, element count, bytes per array, pinning and the CPU of each thread
 *   {"kernel": ..., "mb_s": ...}          per kernel: best (STREAM's headline), median and worst repetition, the
 *                                         coefficient of variation of the repetition times (first repetition is
 *                                         warm-up and excluded), and the thread-imbalance ratio: the median over
 *                                         repetitions of slowest/fastest per-thread loop time. A large imbalance means
 *                                         some threads were descheduled, migrated or served from a different level of
 *                                         the hierarchy while others ran: the wall time then measures stragglers.
 *
 * Platforms: Linux (pthreads, sysfs topology, CLOCK_MONOTONIC), Windows (_WIN32: Win32 threads,
 * SYNCHRONIZATION_BARRIER, GetLogicalProcessorInformationEx core topology, QueryPerformanceCounter), and macOS ARM64
 * (pthreads, scheduler-managed placement, system page size). On macOS pin=1 is rejected; output explicitly reports
 * pinned=false and unknown CPU IDs. Kernels, byte accounting, validation and timing are shared.
 */
#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#elif defined(__APPLE__)
#include <pthread.h>
#include <sys/types.h>
#include <unistd.h>
#else
#define _GNU_SOURCE
#include <pthread.h>
#include <sched.h>
#endif
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#define MAXT 1024
#define MAXR 1000

static double *a, *b, *c;
static size_t n;
static int nthreads, reps, pin;
static double times[6][MAXR];
static double *tthread;            /* [k][r][id] per-thread loop time */
static double *tstart;             /* [k][r][id] per-thread loop start (CLOCK_MONOTONIC, system-wide) */
static double partial[MAXT];
static int cpu_of[MAXT];
static int pinned_ok[MAXT];
static const double scalar = 3.0;
static const char *names[6] = {"copy", "scale", "add", "triad", "read", "write"};
static const double bytes_per[6] = {16, 16, 24, 24, 8, 8};

#define TT(k, r, id) tthread[((size_t)(k) * reps + (r)) * nthreads + (id)]
#define TS(k, r, id) tstart[((size_t)(k) * reps + (r)) * nthreads + (id)]

/* ------------------------------------------------------------------ platform layer */
#ifdef _WIN32
#define PLATFORM "win32"
static SYNCHRONIZATION_BARRIER bar;
static double qpf;
static double now(void) { LARGE_INTEGER t; QueryPerformanceCounter(&t); return (double)t.QuadPart / qpf; }
static void bar_init(int nt) { LARGE_INTEGER f; QueryPerformanceFrequency(&f); qpf = (double)f.QuadPart; InitializeSynchronizationBarrier(&bar, nt, -1); }
static void bar_wait(void) { EnterSynchronizationBarrier(&bar, 0); }
static int pin_self(int cpu) { return SetThreadAffinityMask(GetCurrentThread(), (DWORD_PTR)1 << cpu) != 0; }
static void *page_alloc(size_t bytes) { return VirtualAlloc(NULL, bytes, MEM_RESERVE | MEM_COMMIT, PAGE_READWRITE); }
/* Spread order from the processor-core relation: the lowest allowed logical processor of every core first, then the
 * remaining SMT siblings. Processor group 0 only (<= 64 logical processors); larger systems are refused, not guessed. */
static int spread_order(int *out, int max) {
    DWORD_PTR proc, sys;
    if (!GetProcessAffinityMask(GetCurrentProcess(), &proc, &sys)) return 0;
    if (GetActiveProcessorGroupCount() > 1) { fprintf(stderr, "more than one processor group is not supported\n"); return 0; }
    DWORD len = 0;
    GetLogicalProcessorInformationEx(RelationProcessorCore, NULL, &len);
    char *buf = malloc(len);
    if (!buf || !GetLogicalProcessorInformationEx(RelationProcessorCore, (PSYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX)buf, &len)) { free(buf); return 0; }
    KAFFINITY masks[MAXT]; int ncore = 0;
    for (DWORD off = 0; off < len && ncore < MAXT;) {
        PSYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX e = (PSYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX)(buf + off);
        if (e->Relationship == RelationProcessorCore && e->Processor.GroupMask[0].Group == 0)
            masks[ncore++] = e->Processor.GroupMask[0].Mask & proc;
        off += e->Size;
    }
    free(buf);
    int cnt = 0;
    for (int pass = 0; pass < 2; pass++)
        for (int k = 0; k < ncore; k++) {
            int first = 1;
            for (int cpu = 0; cpu < 64 && cnt < max; cpu++) {
                if (!(masks[k] >> cpu & 1)) continue;
                if ((pass == 0) == first) out[cnt++] = cpu;
                first = 0;
            }
        }
    /* ascending within each pass, like the Linux order */
    int primaries = 0; for (int k = 0; k < ncore; k++) if (masks[k]) primaries++;
    for (int lo = 0, hi = primaries; lo < cnt; lo = hi, hi = cnt)
        for (int i = lo + 1; i < hi; i++) for (int j = i; j > lo && out[j - 1] > out[j]; j--) { int t = out[j]; out[j] = out[j - 1]; out[j - 1] = t; }
    return cnt;
}
typedef HANDLE thread_t;
static DWORD WINAPI worker_entry(LPVOID arg);
static int thread_start(thread_t *t, long id) { *t = CreateThread(NULL, 0, worker_entry, (LPVOID)(intptr_t)id, 0, NULL); return *t == NULL; }
static void thread_join(thread_t t) { WaitForSingleObject(t, INFINITE); CloseHandle(t); }
#elif defined(__APPLE__)
#define PLATFORM "macos"
static pthread_mutex_t bar_mutex = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t bar_cond = PTHREAD_COND_INITIALIZER;
static int bar_count, bar_total, bar_generation;
static double now(void) { struct timespec t; clock_gettime(CLOCK_MONOTONIC, &t); return t.tv_sec + t.tv_nsec * 1e-9; }
static void bar_init(int nt) { bar_total = nt; }
static void bar_wait(void) { pthread_mutex_lock(&bar_mutex); int g=bar_generation; if(++bar_count==bar_total){bar_count=0;bar_generation++;pthread_cond_broadcast(&bar_cond);}else while(g==bar_generation)pthread_cond_wait(&bar_cond,&bar_mutex); pthread_mutex_unlock(&bar_mutex); }
static int pin_self(int cpu) { (void)cpu; return 0; }
static void *page_alloc(size_t bytes) { void *p = NULL; size_t pg = (size_t)sysconf(_SC_PAGESIZE); return posix_memalign(&p, pg, bytes) ? NULL : p; }
typedef pthread_t thread_t;
static void *worker_entry(void *arg);
static int thread_start(thread_t *t, long id) { return pthread_create(t, NULL, worker_entry, (void *)id); }
static void thread_join(thread_t t) { pthread_join(t, NULL); }
static int spread_order(int *out, int max) { (void)out; (void)max; return 0; }
#else
#define PLATFORM "linux"
static pthread_barrier_t bar;
static double now(void) { struct timespec t; clock_gettime(CLOCK_MONOTONIC, &t); return t.tv_sec + t.tv_nsec * 1e-9; }
static void bar_init(int nt) { pthread_barrier_init(&bar, NULL, nt); }
static void bar_wait(void) { pthread_barrier_wait(&bar); }
static int pin_self(int cpu) { cpu_set_t s; CPU_ZERO(&s); CPU_SET(cpu, &s); return pthread_setaffinity_np(pthread_self(), sizeof s, &s) == 0; }
static void *page_alloc(size_t bytes) { void *p; return posix_memalign(&p, 4096, bytes) ? NULL : p; }

/* First CPU number in a sysfs cpulist ("3,35" or "3-4"), or -1. */
static int first_in_list(const char *path) {
    FILE *f = fopen(path, "r");
    if (!f) return -1;
    int v = -1;
    if (fscanf(f, "%d", &v) != 1) v = -1;
    fclose(f);
    return v;
}

/* Spread order: allowed CPUs that are the first sibling of their core, then the rest, each group ascending. */
static int spread_order(int *out, int max) {
    cpu_set_t set;
    if (sched_getaffinity(0, sizeof set, &set)) return 0;
    int cnt = 0;
    for (int pass = 0; pass < 2; pass++)
        for (int cpu = 0; cpu < CPU_SETSIZE && cnt < max; cpu++) {
            if (!CPU_ISSET(cpu, &set)) continue;
            char p[128];
            snprintf(p, sizeof p, "/sys/devices/system/cpu/cpu%d/topology/core_cpus_list", cpu);
            int first = first_in_list(p);
            if (first < 0) {
                snprintf(p, sizeof p, "/sys/devices/system/cpu/cpu%d/topology/thread_siblings_list", cpu);
                first = first_in_list(p);
            }
            int primary = (first < 0 || first == cpu);
            if ((pass == 0) == primary) out[cnt++] = cpu;
        }
    return cnt;
}
typedef pthread_t thread_t;
static void *worker_entry(void *arg);
static int thread_start(thread_t *t, long id) { return pthread_create(t, NULL, worker_entry, (void *)id); }
static void thread_join(thread_t t) { pthread_join(t, NULL); }
#endif
/* ------------------------------------------------------------------ measurement (identical on every platform) */

static void worker(long id) {
    if (pin && cpu_of[id] >= 0) pinned_ok[id] = pin_self(cpu_of[id]);
    size_t lo = n * id / nthreads, hi = n * (id + 1) / nthreads;
    for (int r = 0; r < reps; r++) {
        /* untimed reset (and, on the first pass, first touch by the owning thread) */
        for (size_t i = lo; i < hi; i++) { a[i] = 1.0; b[i] = 2.0; c[i] = 0.0; }
        for (int k = 0; k < 6; k++) {
            double s = 0;
            bar_wait();
            double l0 = now();
            switch (k) {
            case 0: for (size_t i = lo; i < hi; i++) c[i] = a[i]; break;              /* c = 1  */
            case 1: for (size_t i = lo; i < hi; i++) b[i] = scalar * c[i]; break;     /* b = 3  */
            case 2: for (size_t i = lo; i < hi; i++) c[i] = a[i] + b[i]; break;       /* c = 4  */
            case 3: for (size_t i = lo; i < hi; i++) a[i] = b[i] + scalar * c[i]; break; /* a = 15 */
            case 4: {   /* 8 independent accumulators: a single FP add chain would measure add latency, not memory */
                double s0 = 0, s1 = 0, s2 = 0, s3 = 0, s4 = 0, s5 = 0, s6 = 0, s7 = 0; size_t i = lo;
                for (; i + 8 <= hi; i += 8) { s0 += a[i]; s1 += a[i+1]; s2 += a[i+2]; s3 += a[i+3];
                                              s4 += a[i+4]; s5 += a[i+5]; s6 += a[i+6]; s7 += a[i+7]; }
                for (; i < hi; i++) s0 += a[i];
                s = ((s0 + s1) + (s2 + s3)) + ((s4 + s5) + (s6 + s7)); partial[id] = s; break; }   /* 15 per element */
            case 5: for (size_t i = lo; i < hi; i++) c[i] = scalar; break;            /* c = 3  */
            }
            TT(k, r, id) = now() - l0;
            TS(k, r, id) = l0;
            bar_wait();
        }
    }
}
#ifdef _WIN32
static DWORD WINAPI worker_entry(LPVOID arg) { worker((long)(intptr_t)arg); return 0; }
#else
static void *worker_entry(void *arg) { worker((long)arg); return NULL; }
#endif

static int cmpd(const void *x, const void *y) { double d = *(const double *)x - *(const double *)y; return (d > 0) - (d < 0); }
static double median(double *v, int m) { qsort(v, m, sizeof(double), cmpd); return m % 2 ? v[m / 2] : 0.5 * (v[m / 2 - 1] + v[m / 2]); }

int main(int argc, char **argv) {
    if (argc != 4 && argc != 5) { fprintf(stderr, "usage: membw array_mib threads repetitions [pin]\n"); return 2; }
    long mib = atol(argv[1]);
    nthreads = atoi(argv[2]);
    reps = atoi(argv[3]);
    pin = argc == 5 ? atoi(argv[4]) : 0;
    if (mib < 1 || mib > 65536 || nthreads < 1 || nthreads > MAXT || reps < 2 || reps > MAXR || pin < 0 || pin > 1) {
        fprintf(stderr, "argument out of range\n"); return 2;
    }
    n = (size_t)mib * 1048576 / sizeof(double);
    if (n < (size_t)nthreads * 64) { fprintf(stderr, "array too small for thread count\n"); return 2; }
    a = page_alloc(n * sizeof(double)); b = page_alloc(n * sizeof(double)); c = page_alloc(n * sizeof(double));
    if (!a || !b || !c) { fprintf(stderr, "alloc failed\n"); return 3; }
    tthread = calloc((size_t)6 * reps * nthreads, sizeof(double));
    tstart = calloc((size_t)6 * reps * nthreads, sizeof(double));
    if (!tthread || !tstart) { fprintf(stderr, "alloc failed\n"); return 3; }

    int order[MAXT], ncpu;
    for (int i = 0; i < nthreads; i++) cpu_of[i] = -1;
#if defined(__APPLE__)
    if (pin) { fprintf(stderr, "CPU affinity is not supported on macOS; use scheduler-managed workers\n"); return 2; }
#endif
    if (pin) {
        ncpu = spread_order(order, MAXT);
        if (ncpu < nthreads) { fprintf(stderr, "pinning needs %d allowed CPUs, %d available\n", nthreads, ncpu); return 2; }
        for (int i = 0; i < nthreads; i++) cpu_of[i] = order[i];
    }
    bar_init(nthreads);
    static thread_t th[MAXT];
    for (long i = 0; i < nthreads; i++)
        if (thread_start(&th[i], i)) { fprintf(stderr, "thread create failed\n"); return 3; }
    for (int i = 0; i < nthreads; i++) thread_join(th[i]);

    /* Validate against the closed-form final state: a = 15, b = 3, c = 3, sum(a) = 15 n. */
    double sum = 0; for (int i = 0; i < nthreads; i++) sum += partial[i];
    size_t bad = 0;
    for (size_t i = 0; i < n; i++) if (a[i] != 15.0 || b[i] != 3.0 || c[i] != 3.0) bad++;
    if (bad || fabs(sum - 15.0 * (double)n) > 1e-9 * 15.0 * (double)n) {
        fprintf(stderr, "validation failed: %zu bad elements, sum %.17g expected %.17g\n", bad, sum, 15.0 * (double)n); return 4;
    }
    /* Repetition time = earliest thread start to latest thread end. v2.0 timed from thread 0's clock read after the
     * barrier, so when thread 0 was descheduled (e.g. a Hyper-V vCPU) the other threads' early work went untimed and
     * the "best" repetition was biased towards under-timed ones. start_skew = latest - earliest start. */
    double skew[MAXR];
    for (int k = 0; k < 6; k++)
        for (int r = 0; r < reps; r++) {
            double s0 = 1e300, s1 = 0, e1 = 0;
            for (int id = 0; id < nthreads; id++) {
                double st = TS(k, r, id), en = st + TT(k, r, id);
                if (st < s0) s0 = st;
                if (st > s1) s1 = st;
                if (en > e1) e1 = en;
            }
            times[k][r] = e1 - s0;
            if (k == 3) skew[r] = s1 - s0;
        }
    int all_pinned = pin;
    for (int i = 0; i < nthreads && pin; i++) if (!pinned_ok[i]) all_pinned = 0;
    double skew_med = median(skew + 1, reps - 1);
    printf("{\"meta\": {\"membw\": 2, \"timing\": \"span\", \"platform\": \"" PLATFORM "\", \"triad_start_skew_s\": %.6f, \"elements\": %zu, \"bytes_per_array\": %zu, \"threads\": %d, \"reps\": %d, "
           "\"pin\": %d, \"pinned\": %s, \"cpus\": [", skew_med, n, n * sizeof(double), nthreads, reps, pin, all_pinned ? "true" : "false");
    for (int i = 0; i < nthreads; i++) printf("%s%d", i ? ", " : "", cpu_of[i]);
    printf("]}}\n");

    double *v = malloc(sizeof(double) * reps), *imb = malloc(sizeof(double) * reps);
    if (!v || !imb) { fprintf(stderr, "alloc failed\n"); return 3; }
    for (int k = 0; k < 6; k++) {
        int m = reps - 1;   /* first repetition is warm-up, as in STREAM */
        double avg = 0, var = 0;
        for (int r = 1; r < reps; r++) { v[r - 1] = times[k][r]; avg += times[k][r]; }
        avg /= m;
        for (int r = 0; r < m; r++) var += (v[r] - avg) * (v[r] - avg);
        double cv = m > 1 ? sqrt(var / (m - 1)) / avg : 0;
        double med = median(v, m), best = v[0], worst = v[m - 1];   /* median() sorted v */
        for (int r = 1; r < reps; r++) {
            double lo = 1e30, hi = 0;
            for (int id = 0; id < nthreads; id++) { double t = TT(k, r, id); if (t < lo) lo = t; if (t > hi) hi = t; }
            imb[r - 1] = lo > 0 ? hi / lo : 1;
        }
        double imb_med = median(imb, m);
        double bytes = bytes_per[k] * (double)n;
        printf("{\"kernel\": \"%s\", \"mb_s\": %.1f, \"mb_s_median\": %.1f, \"mb_s_worst\": %.1f, \"best_s\": %.6f, "
               "\"median_s\": %.6f, \"avg_s\": %.6f, \"max_s\": %.6f, \"cv\": %.4f, \"imbalance\": %.3f, "
               "\"bytes\": %.0f, \"array_mib\": %ld, \"threads\": %d, \"reps\": %d}\n",
               names[k], bytes / best / 1e6, bytes / med / 1e6, bytes / worst / 1e6, best, med, avg, worst, cv, imb_med,
               bytes, mib, nthreads, reps);
    }
    return 0;
}
