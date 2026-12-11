/* cpubench - fixed native CPU throughput kernels, one source for Linux, Windows and macOS. Version 1.
 *
 * usage: cpubench <int|fp> <seconds 1-60> <workers 1-1024> <pin 0|1>
 *
 * Kernels (identical source on every platform; never a command interpreter):
 *   int  xorshift64 integer loop, 2048 iterations between clock checks. This is the macbench `cpu` kernel verbatim
 *        (benchcore/native/macbench.c), so it measures the same integer work as mac.cpu.native.
 *   fp   eight independent double-precision multiply-add chains (x = x*a + b, contraction disabled at build time with
 *        -ffp-contract=off so every platform executes a separate multiply and add), 256 iterations between clock checks.
 *        The chains converge towards b/(1-a) and never reach denormals or infinities; the result is checked.
 *
 * Timing: all workers are released together by a barrier. Each worker then runs its kernel for <seconds> measured on its
 * own monotonic clock and reports operations per second over the time it actually ran (not the nominal duration, which
 * a last chunk can overshoot). The aggregate is the sum of the per-worker rates (benchlab aggregation v2: macbench v1
 * reported one worker's rate as the total). Imbalance is the fastest worker's rate over the slowest's.
 *
 * Placement with pin=1 (Linux and Windows): worker i is bound to the i-th logical CPU of a fixed order over the CPUs
 * this process may use:
 *   1. one logical CPU (the lowest-numbered) of every physical core before any SMT sibling;
 *   2. within each of those two passes, cores alternate between NUMA nodes (node 0 core 0, node 1 core 0, node 0 core 1,
 *      ...), so on a two-socket machine N workers are split evenly between the packages instead of filling one first.
 * A count above the number of permitted CPUs wraps round and is reported as oversubscribed. pin=0 leaves placement to the
 * operating system (always the case on macOS, where threads cannot be bound). Windows: processor group 0 only; a machine
 * with more than one processor group is refused rather than measured on part of its CPUs.
 *
 * Output: one JSON object. rate unit: integer kernel iterations/s ("ops") or floating-point operations/s ("flops",
 * multiply and add counted separately).
 */
#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#elif defined(__APPLE__)
#include <pthread.h>
#include <time.h>
#else
#define _GNU_SOURCE
#include <dirent.h>
#include <pthread.h>
#include <sched.h>
#include <time.h>
#endif
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define CPUBENCH_VERSION 1
#if defined(__clang__)
#define COMPILER "clang " __clang_version__
#elif defined(__GNUC__)
#define COMPILER "gcc " __VERSION__
#else
#define COMPILER "unknown"
#endif
#define MAXW 1024
#define MAXCPU 1024

static int nworkers, seconds, kernel_fp;
static double rate[MAXW], ran_s[MAXW];
static int cpu_of[MAXW], node_of[MAXW], core_of[MAXW], pinned_ok[MAXW];
static volatile uint64_t sink;

/* ------------------------------------------------------------------ platform layer */
#ifdef _WIN32
#define PLATFORM "win32"
static double qpf;
static double now_s(void) { LARGE_INTEGER t; QueryPerformanceCounter(&t); return (double)t.QuadPart / qpf; }
static SYNCHRONIZATION_BARRIER bar;
static void bar_init(int n) { LARGE_INTEGER f; QueryPerformanceFrequency(&f); qpf = (double)f.QuadPart; InitializeSynchronizationBarrier(&bar, n, -1); }
static void bar_wait(void) { EnterSynchronizationBarrier(&bar, 0); }
static int pin_self(int cpu) { return SetThreadAffinityMask(GetCurrentThread(), (DWORD_PTR)1 << cpu) != 0; }
static void sink_xor(uint64_t v) { InterlockedXor64((volatile LONG64 *)&sink, (LONG64)v); }
typedef HANDLE thread_t;
static DWORD WINAPI worker_entry(LPVOID arg);
static int thread_start(thread_t *t, intptr_t id) { *t = CreateThread(NULL, 0, worker_entry, (LPVOID)id, 0, NULL); return *t == NULL; }
static void thread_join(thread_t t) { WaitForSingleObject(t, INFINITE); CloseHandle(t); }

/* Cores (lowest logical CPU and the full mask) and NUMA node masks for processor group 0, restricted to the process
 * affinity mask. Returns the number of cores found, or -1 when the machine cannot be described safely. */
static int topology(int *core_first, uint64_t *core_mask, int *core_node, int max) {
    DWORD_PTR proc, sys;
    if (!GetProcessAffinityMask(GetCurrentProcess(), &proc, &sys)) return -1;
    if (GetActiveProcessorGroupCount() > 1) { fprintf(stderr, "more than one processor group is not supported\n"); return -1; }
    DWORD len = 0;
    GetLogicalProcessorInformationEx(RelationAll, NULL, &len);
    char *buf = malloc(len ? len : 1);
    if (!buf || !GetLogicalProcessorInformationEx(RelationAll, (PSYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX)buf, &len)) { free(buf); return -1; }
    uint64_t node_mask[64]; int node_id[64], nnode = 0, ncore = 0;
    for (DWORD off = 0; off < len;) {
        PSYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX e = (PSYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX)(buf + off);
        if (e->Relationship == RelationNumaNode && e->NumaNode.GroupMask.Group == 0 && nnode < 64) {
            node_mask[nnode] = (uint64_t)e->NumaNode.GroupMask.Mask; node_id[nnode++] = (int)e->NumaNode.NodeNumber;
        } else if (e->Relationship == RelationProcessorCore && e->Processor.GroupMask[0].Group == 0 && ncore < max) {
            uint64_t m = (uint64_t)e->Processor.GroupMask[0].Mask & (uint64_t)proc;
            if (m) { core_mask[ncore] = m; core_first[ncore] = __builtin_ctzll(m); core_node[ncore++] = 0; }
        }
        off += e->Size;
    }
    free(buf);
    for (int k = 0; k < ncore; k++)
        for (int j = 0; j < nnode; j++)
            if (node_mask[j] >> core_first[k] & 1) core_node[k] = node_id[j];
    return ncore;
}
#else
#ifdef __APPLE__
#define PLATFORM "macos"
#else
#define PLATFORM "linux"
#endif
static double now_s(void) { struct timespec t; clock_gettime(CLOCK_MONOTONIC, &t); return t.tv_sec + t.tv_nsec * 1e-9; }
static pthread_mutex_t bar_mutex = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t bar_cond = PTHREAD_COND_INITIALIZER;
static int bar_count, bar_total, bar_generation;
static void bar_init(int n) { bar_total = n; }
static void bar_wait(void) {
    pthread_mutex_lock(&bar_mutex);
    int g = bar_generation;
    if (++bar_count == bar_total) { bar_count = 0; bar_generation++; pthread_cond_broadcast(&bar_cond); }
    else while (g == bar_generation) pthread_cond_wait(&bar_cond, &bar_mutex);
    pthread_mutex_unlock(&bar_mutex);
}
static void sink_xor(uint64_t v) { __atomic_fetch_xor(&sink, v, __ATOMIC_RELAXED); }
typedef pthread_t thread_t;
static void *worker_entry(void *arg);
static int thread_start(thread_t *t, intptr_t id) { return pthread_create(t, NULL, worker_entry, (void *)id); }
static void thread_join(thread_t t) { pthread_join(t, NULL); }
#ifdef __APPLE__
static int pin_self(int cpu) { (void)cpu; return 0; }
static int topology(int *core_first, uint64_t *core_mask, int *core_node, int max) {
    (void)core_first; (void)core_mask; (void)core_node; (void)max;
    fprintf(stderr, "pinning is not available on macOS; use pin=0\n");
    return -1;
}
#else
/* Linux: a core is (physical_package_id, core_id) from sysfs; the node is the nodeN entry under the CPU's directory.
 * core_mask is unused here (CPUs may exceed 64); siblings are found by matching the core key. */
static int lx_pkg[MAXCPU], lx_core[MAXCPU], lx_node[MAXCPU], lx_allowed[MAXCPU];
#ifdef CPUBENCH_TEST_TOPOLOGY
/* Test build only: the topology comes from the file named by CPUBENCH_TOPOLOGY ("cpu package core node" per line) and
 * binding is not performed, so the placement order of machines that are not present can be checked. */
static int pin_self(int cpu) { (void)cpu; return 1; }
static int load_topology(void) {
    const char *fn = getenv("CPUBENCH_TOPOLOGY"); FILE *f = fn ? fopen(fn, "r") : NULL;
    if (!f) return -1;
    int c, pkg, core, node;
    while (fscanf(f, "%d %d %d %d", &c, &pkg, &core, &node) == 4)
        if (c >= 0 && c < MAXCPU) { lx_allowed[c] = 1; lx_pkg[c] = pkg; lx_core[c] = core; lx_node[c] = node; }
    fclose(f); return 0;
}
#else
static int pin_self(int cpu) {
    cpu_set_t s; CPU_ZERO(&s); CPU_SET(cpu, &s);
    return pthread_setaffinity_np(pthread_self(), sizeof s, &s) == 0;
}
static int read_int(const char *path, int *v) {
    FILE *f = fopen(path, "r"); if (!f) return 0;
    int ok = fscanf(f, "%d", v) == 1; fclose(f); return ok;
}
static int load_topology(void) {
    cpu_set_t allowed;
    if (sched_getaffinity(0, sizeof allowed, &allowed)) return -1;
    for (int c = 0; c < MAXCPU && c < CPU_SETSIZE; c++) {
        if (!CPU_ISSET(c, &allowed)) continue;
        char p[128]; int pkg = 0, core = c, node = 0;
        snprintf(p, sizeof p, "/sys/devices/system/cpu/cpu%d/topology/physical_package_id", c); read_int(p, &pkg);
        snprintf(p, sizeof p, "/sys/devices/system/cpu/cpu%d/topology/core_id", c); read_int(p, &core);
        snprintf(p, sizeof p, "/sys/devices/system/cpu/cpu%d", c);
        DIR *d = opendir(p);
        if (d) { struct dirent *e; while ((e = readdir(d))) if (!strncmp(e->d_name, "node", 4) && e->d_name[4] >= '0' && e->d_name[4] <= '9') node = atoi(e->d_name + 4); closedir(d); }
        lx_allowed[c] = 1; lx_pkg[c] = pkg; lx_core[c] = core; lx_node[c] = node;
    }
    return 0;
}
#endif
static int topology(int *core_first, uint64_t *core_mask, int *core_node, int max) {
    if (load_topology()) return -1;
    int ncore = 0;
    for (int c = 0; c < MAXCPU; c++) {
        if (!lx_allowed[c]) continue;
        int k = 0;
        for (; k < ncore; k++) if (lx_pkg[core_first[k]] == lx_pkg[c] && lx_core[core_first[k]] == lx_core[c]) break;
        if (k == ncore) { if (ncore == max) break; core_first[ncore] = c; core_mask[ncore] = 0; core_node[ncore++] = lx_node[c]; }
    }
    return ncore;
}
#endif
#endif

/* Ordered CPU list per the placement rule above, plus the core index and node of each entry. */
static int spread_order(int *cpu, int *core, int *node, int max) {
    static int first[MAXCPU], cnode[MAXCPU], used[MAXCPU];
    static uint64_t cmask[MAXCPU];
    int ncore = topology(first, cmask, cnode, MAXCPU);
    if (ncore <= 0) return ncore;
    /* sort cores by (node, lowest CPU) */
    for (int i = 1; i < ncore; i++)
        for (int j = i; j > 0 && (cnode[j - 1] > cnode[j] || (cnode[j - 1] == cnode[j] && first[j - 1] > first[j])); j--) {
            int t = first[j]; first[j] = first[j - 1]; first[j - 1] = t;
            t = cnode[j]; cnode[j] = cnode[j - 1]; cnode[j - 1] = t;
            uint64_t m = cmask[j]; cmask[j] = cmask[j - 1]; cmask[j - 1] = m;
        }
    /* siblings of each core, ascending, first entry = the core's lowest CPU */
    static int sib[MAXCPU][8]; static int nsib[MAXCPU];
    for (int k = 0; k < ncore; k++) {
        nsib[k] = 0;
#ifdef _WIN32
        for (int c = 0; c < 64; c++) if ((cmask[k] >> c & 1) && nsib[k] < 8) sib[k][nsib[k]++] = c;
#elif !defined(__APPLE__)
        for (int c = 0; c < MAXCPU; c++)
            if (lx_allowed[c] && lx_pkg[c] == lx_pkg[first[k]] && lx_core[c] == lx_core[first[k]] && nsib[k] < 8) sib[k][nsib[k]++] = c;
#endif
        if (!nsib[k]) sib[k][nsib[k]++] = first[k];
    }
    /* rank of each core within its node, for the node interleave */
    int rank[MAXCPU];
    for (int k = 0, r = 0; k < ncore; k++) { r = (k && cnode[k] == cnode[k - 1]) ? r + 1 : 0; rank[k] = r; }
    int cnt = 0, maxrank = 0;
    for (int k = 0; k < ncore; k++) if (rank[k] > maxrank) maxrank = rank[k];
    memset(used, 0, sizeof used);
    for (int pass = 0; pass < 8; pass++)
        for (int r = 0; r <= maxrank; r++)
            for (int k = 0; k < ncore; k++)
                if (rank[k] == r && pass < nsib[k] && cnt < max) { cpu[cnt] = sib[k][pass]; core[cnt] = k; node[cnt] = cnode[k]; cnt++; }
    return cnt;
}

/* ------------------------------------------------------------------ kernels */
static void run_int(int id) {
    double t0 = now_s(), end = t0 + seconds, t; uint64_t n = 0, x = 0x123456789abcdefULL;
    do { for (int i = 0; i < 2048; i++) { x ^= x << 13; x ^= x >> 7; x ^= x << 17; n++; } } while ((t = now_s()) < end);
    sink_xor(x); ran_s[id] = t - t0; rate[id] = n / ran_s[id];
}

static int fp_bad;
static void run_fp(int id) {
    const double a = 0.999999, b = 1e-6;
    double x0 = 1.0, x1 = 1.1, x2 = 1.2, x3 = 1.3, x4 = 1.4, x5 = 1.5, x6 = 1.6, x7 = 1.7, t0 = now_s(), end = t0 + seconds, t;
    uint64_t n = 0;
    do {
        for (int i = 0; i < 256; i++) {
            x0 = x0 * a + b; x1 = x1 * a + b; x2 = x2 * a + b; x3 = x3 * a + b;
            x4 = x4 * a + b; x5 = x5 * a + b; x6 = x6 * a + b; x7 = x7 * a + b;
        }
        n += 256;
    } while ((t = now_s()) < end);
    double s = x0 + x1 + x2 + x3 + x4 + x5 + x6 + x7;
    if (!(s > 7.0 && s < 14.0) || !isfinite(s)) fp_bad = 1;      /* every chain stays within [1, 1.7] */
    uint64_t bits; memcpy(&bits, &s, sizeof bits); sink_xor(bits);
    ran_s[id] = t - t0; rate[id] = (double)n * 16.0 / ran_s[id];   /* 8 chains x (1 multiply + 1 add) */
}

static int pin;
#ifdef _WIN32
static DWORD WINAPI worker_entry(LPVOID arg)
#else
static void *worker_entry(void *arg)
#endif
{
    int id = (int)(intptr_t)arg;
    if (pin) pinned_ok[id] = pin_self(cpu_of[id]);
    bar_wait();
    if (kernel_fp) run_fp(id); else run_int(id);
    return 0;
}

int main(int argc, char **argv) {
    if (argc != 5) { fprintf(stderr, "usage: cpubench <int|fp> <seconds 1-60> <workers 1-%d> <pin 0|1>\n", MAXW); return 2; }
    if (!strcmp(argv[1], "int")) kernel_fp = 0; else if (!strcmp(argv[1], "fp")) kernel_fp = 1;
    else { fprintf(stderr, "unsupported kernel\n"); return 2; }
    seconds = atoi(argv[2]); nworkers = atoi(argv[3]); pin = atoi(argv[4]);
    if (seconds < 1 || seconds > 60 || nworkers < 1 || nworkers > MAXW || (pin != 0 && pin != 1)) { fprintf(stderr, "argument out of range\n"); return 2; }
    int ncpu = 0, oversub = 0, smt_shared = 0;
    static int ocpu[MAXCPU], ocore[MAXCPU], onode[MAXCPU], cores_used[MAXCPU];
    for (int i = 0; i < nworkers; i++) { cpu_of[i] = -1; core_of[i] = -1; node_of[i] = -1; }
    if (pin) {
        ncpu = spread_order(ocpu, ocore, onode, MAXCPU);
        if (ncpu <= 0) { fprintf(stderr, "could not determine the CPU topology for pinning\n"); return 3; }
        oversub = nworkers > ncpu;
        for (int i = 0; i < nworkers; i++) { cpu_of[i] = ocpu[i % ncpu]; core_of[i] = ocore[i % ncpu]; node_of[i] = onode[i % ncpu]; }
        for (int i = 0; i < nworkers; i++) if (cores_used[core_of[i]]++ == 1) smt_shared++;
    }
    bar_init(nworkers);
    static thread_t th[MAXW];
    for (int i = 0; i < nworkers; i++) if (thread_start(&th[i], i)) { fprintf(stderr, "thread creation failed\n"); return 3; }
    for (int i = 0; i < nworkers; i++) thread_join(th[i]);
    if (fp_bad) { fprintf(stderr, "floating-point kernel produced an invalid result\n"); return 4; }
    int all_pinned = pin;
    for (int i = 0; i < nworkers && pin; i++) if (!pinned_ok[i]) all_pinned = 0;
    if (pin && !all_pinned) { fprintf(stderr, "could not bind every worker to its CPU\n"); return 3; }
    double total = 0, lo = rate[0], hi = rate[0];
    for (int i = 0; i < nworkers; i++) { total += rate[i]; if (rate[i] < lo) lo = rate[i]; if (rate[i] > hi) hi = rate[i]; }
    int nodes_used = 0; { int seen[64] = {0}; for (int i = 0; i < nworkers; i++) if (node_of[i] >= 0 && node_of[i] < 64 && !seen[node_of[i]]++) nodes_used++; }
    printf("{\"cpubench\":%d,\"platform\":\"%s\",\"kernel\":\"%s\",\"unit\":\"%s\",\"workers\":%d,\"seconds\":%d,"
           "\"compiler\":\"%s\",\"pinned\":%s,\"placement\":\"%s\",\"permitted_cpus\":%d,\"oversubscribed\":%s,\"smt_shared_cores\":%d,\"nodes_used\":%d,"
           "\"total\":%.2f,\"min\":%.2f,\"max\":%.2f,\"imbalance\":%.4f,\"cpus\":[",
           CPUBENCH_VERSION, PLATFORM, kernel_fp ? "fp" : "int", kernel_fp ? "flops" : "ops", nworkers, seconds, COMPILER,
           pin ? "true" : "false", pin ? "pinned: cores first, nodes interleaved" : "scheduler-managed", ncpu,
           oversub ? "true" : "false", smt_shared, nodes_used, total, lo, hi, lo > 0 ? hi / lo : 0.0);
    for (int i = 0; i < nworkers; i++) printf("%s%d", i ? "," : "", cpu_of[i]);
    printf("],\"nodes\":[");
    for (int i = 0; i < nworkers; i++) printf("%s%d", i ? "," : "", node_of[i]);
    printf("],\"rates\":[");
    for (int i = 0; i < nworkers; i++) printf("%s%.2f", i ? "," : "", rate[i]);
    printf("],\"ran_s\":[");
    for (int i = 0; i < nworkers; i++) printf("%s%.4f", i ? "," : "", ran_s[i]);
    printf("]}\n");
    return 0;
}
