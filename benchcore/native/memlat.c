/* memlat - pointer-chasing memory latency helper. Version 2.
 *
 * usage: memlat [--passes=N] [--pin] [--pages=4k|thp] <seconds_per_size> <size_kb> [size_kb ...]
 * macOS ARM64 accepts only --pages=system, reports the actual VM page size, and uses scheduler-managed placement;
 * it makes no CPU-affinity or huge-page claim.
 *
 * For each working-set size builds a random single-cycle permutation of cache-line-sized (64 B) nodes (Sattolo's
 * algorithm), verifies the cycle covers every node, warms it, then chases dependent loads (p = *p through a volatile
 * pointer, so every load depends on the previous one and none can be elided or overlapped).
 *
 *   --passes=N  split seconds_per_size into N timed passes and report the median, minimum and maximum (default 1,
 *               the v1 behaviour). The spread is the run-to-run noise at that size.
 *   --pin       bind the process to the CPU it starts on, so mid-sized sets are not lost from a private cache when the
 *               scheduler migrates the thread (on chiplet CPUs each core may reach only its own L3 slice).
 *   --pages=4k  (default) madvise(MADV_NOHUGEPAGE): 4 KiB pages regardless of the system THP policy, so large sets
 *               include the TLB-miss / page-walk cost. v1 did not control this, so its large-set values depended on
 *               the host's transparent-huge-page setting.
 *   --pages=thp madvise(MADV_HUGEPAGE): request 2 MiB pages, which removes most TLB misses; comparing the two modes at
 *               the same size separates page-walk cost from DRAM latency. The huge-page coverage actually obtained is
 *               read back from /proc/self/smaps and reported (thp_pct), never assumed.
 *
 * Output: one JSON line per size: size_kb, ns (median pass), ns_min, ns_max, passes, steps, pages, thp_pct, cpu.
 *
 * Windows (_WIN32): VirtualAlloc never backs memory with large pages unless MEM_LARGE_PAGES is requested, so
 * --pages=4k is exact. --pages=thp requests MEM_LARGE_PAGES, which needs SeLockMemoryPrivilege; without it the
 * helper exits 5 ("large pages unavailable") rather than silently measuring 4 KiB pages. thp_pct is 100 or 0.
 */
#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#elif defined(__APPLE__)
#include <mach/mach_time.h>
#include <sys/mman.h>
#include <unistd.h>
#else
#define _GNU_SOURCE
#include <sched.h>
#include <sys/mman.h>
#endif
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

static uint64_t s = 88172645463325252ULL;
static inline uint64_t xr(void) { s ^= s << 13; s ^= s >> 7; s ^= s << 17; return s; }
#ifdef _WIN32
static double now(void) { static double f; LARGE_INTEGER t; if (!f) { QueryPerformanceFrequency(&t); f = (double)t.QuadPart; }
                          QueryPerformanceCounter(&t); return (double)t.QuadPart / f; }
static int cur_cpu(void) { return (int)GetCurrentProcessorNumber(); }
static int pin_cpu(int cpu) { return SetThreadAffinityMask(GetCurrentThread(), (DWORD_PTR)1 << cpu) != 0; }
static int enable_lock_memory(void) {
    HANDLE tok; TOKEN_PRIVILEGES tp = {1, {{{0, 0}, SE_PRIVILEGE_ENABLED}}};
    if (!OpenProcessToken(GetCurrentProcess(), TOKEN_ADJUST_PRIVILEGES | TOKEN_QUERY, &tok)) return 0;
    int ok = LookupPrivilegeValueA(NULL, "SeLockMemoryPrivilege", &tp.Privileges[0].Luid) &&
             AdjustTokenPrivileges(tok, FALSE, &tp, 0, NULL, NULL) && GetLastError() == ERROR_SUCCESS;
    CloseHandle(tok); return ok;
}
/* returns the usable buffer; base and maplen are what to free */
static char *buf_alloc(size_t len, int thp, void **base, size_t *maplen) {
    if (thp) {
        size_t lp = GetLargePageMinimum(); if (!lp) return NULL;
        *maplen = (len + lp - 1) / lp * lp;
        *base = VirtualAlloc(NULL, *maplen, MEM_RESERVE | MEM_COMMIT | MEM_LARGE_PAGES, PAGE_READWRITE);
    } else { *maplen = len; *base = VirtualAlloc(NULL, len, MEM_RESERVE | MEM_COMMIT, PAGE_READWRITE); }
    return *base;
}
static void buf_free(void *base, size_t maplen) { (void)maplen; VirtualFree(base, 0, MEM_RELEASE); }
static double thp_pct(void *addr, size_t len, int thp) { (void)addr; (void)len; return thp ? 100.0 : 0.0; }
#elif defined(__APPLE__)
static double now(void) { static mach_timebase_info_data_t tb; if (!tb.denom) mach_timebase_info(&tb); return (double)mach_absolute_time() * tb.numer / tb.denom * 1e-9; }
static int cur_cpu(void) { return -1; }
static int pin_cpu(int cpu) { (void)cpu; return 0; }
static char *buf_alloc(size_t len, int thp, void **base, size_t *maplen) {
    (void)thp;
    *maplen = len;
    *base = mmap(NULL, len, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANON, -1, 0);
    return *base == MAP_FAILED ? NULL : *base;
}
static void buf_free(void *base, size_t maplen) { munmap(base, maplen); }
#else
static double now(void) { struct timespec t; clock_gettime(CLOCK_MONOTONIC, &t); return t.tv_sec + t.tv_nsec * 1e-9; }
static int cur_cpu(void) { return sched_getcpu(); }
static int pin_cpu(int cpu) { cpu_set_t set; CPU_ZERO(&set); CPU_SET(cpu, &set); return sched_setaffinity(0, sizeof set, &set) == 0; }
#endif
static int cmpd(const void *x, const void *y) { double d = *(const double *)x - *(const double *)y; return (d > 0) - (d < 0); }

#if !defined(_WIN32) && !defined(__APPLE__)
/* Percentage of the mapping starting at addr backed by anonymous huge pages, from /proc/self/smaps; -1 if unknown. */
static double thp_pct(void *addr, size_t len, int thp) {
    (void)thp;
    FILE *f = fopen("/proc/self/smaps", "r");
    if (!f) return -1;
    char line[512];
    int in = 0;
    double pct = -1;
    unsigned long start = (unsigned long)addr;
    while (fgets(line, sizeof line, f)) {
        unsigned long lo, hi;
        if (sscanf(line, "%lx-%lx ", &lo, &hi) == 2 && strchr(line, '-') < strchr(line, ' ')) { in = (lo <= start && start < hi); continue; }
        long kb;
        if (in && sscanf(line, "AnonHugePages: %ld kB", &kb) == 1) { pct = 100.0 * kb * 1024.0 / (double)len; break; }
    }
    fclose(f);
    return pct > 100 ? 100 : pct;
}
static char *buf_alloc(size_t len, int thp, void **base, size_t *maplen) {
    *maplen = len + (thp ? 2097152 : 0);
    char *raw = mmap(NULL, *maplen, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (raw == MAP_FAILED) return NULL;
    *base = raw;
    char *buf = thp ? (char *)(((uintptr_t)raw + 2097151) & ~(uintptr_t)2097151) : raw;   /* 2 MiB aligned for THP */
    madvise(buf, len, thp ? MADV_HUGEPAGE : MADV_NOHUGEPAGE);
    return buf;
}
static void buf_free(void *base, size_t maplen) { munmap(base, maplen); }
#endif

int main(int argc, char **argv) {
    int passes = 1, pin = 0, thp = 0, a = 1;
    for (; a < argc && strncmp(argv[a], "--", 2) == 0; a++) {
        if (strncmp(argv[a], "--passes=", 9) == 0) passes = atoi(argv[a] + 9);
        else if (strcmp(argv[a], "--pin") == 0) {
#ifdef __APPLE__
            fprintf(stderr, "CPU affinity is not supported on macOS; use scheduler-managed placement\n"); return 2;
#else
            pin = 1;
#endif
        }
#ifdef __APPLE__
        else if (strcmp(argv[a], "--pages=system") == 0) thp = 0;
#else
        else if (strcmp(argv[a], "--pages=4k") == 0) thp = 0;
        else if (strcmp(argv[a], "--pages=thp") == 0) thp = 1;
#endif
        else { fprintf(stderr, "unknown option %s\n", argv[a]); return 2; }
    }
    if (argc - a < 2 || passes < 1 || passes > 50) { fprintf(stderr, "usage: memlat [--passes=N] [--pin] [--pages=4k|thp] secs size_kb...\n"); return 2; }
    double secs = atof(argv[a]);
    if (secs <= 0 || secs > 30) { fprintf(stderr, "bad seconds\n"); return 2; }
    int cpu = cur_cpu();
    if (pin && cpu >= 0 && !pin_cpu(cpu)) { fprintf(stderr, "pin failed\n"); return 3; }
#ifdef _WIN32
    if (thp && (!enable_lock_memory() || !GetLargePageMinimum())) { fprintf(stderr, "large pages unavailable (SeLockMemoryPrivilege not held)\n"); return 5; }
#endif
    for (a = a + 1; a < argc; a++) {
        long kb = atol(argv[a]);
        if (kb < 4 || kb > 4194304) { fprintf(stderr, "size out of range\n"); return 2; }
        size_t n = (size_t)kb * 1024 / 64, len = n * 64;
        void *raw = NULL; size_t maplen = 0;
        char *buf = buf_alloc(len, thp, &raw, &maplen);
        uint32_t *perm = malloc(n * sizeof(uint32_t));
        if (!buf || !perm) { fprintf(stderr, thp ? "large-page allocation failed\n" : "alloc failed\n"); return thp ? 5 : 3; }
        memset(buf, 0, len);                                                                    /* populate */
        for (size_t i = 0; i < n; i++) perm[i] = (uint32_t)i;
        for (size_t i = n - 1; i > 0; i--) { size_t j = xr() % i; uint32_t t = perm[i]; perm[i] = perm[j]; perm[j] = t; }
        for (size_t i = 0; i < n; i++) *(void **)(buf + (size_t)perm[i] * 64) = buf + (size_t)perm[(i + 1) % n] * 64;
        void *start = buf + (size_t)perm[0] * 64, *p = start;
        for (size_t i = 0; i < n; i++) p = *(void *volatile *)p;       /* validation walk + warm-up */
        if (p != start) { fprintf(stderr, "permutation is not a single cycle\n"); return 4; }
        double ns[50];
        uint64_t total = 0;
        for (int k = 0; k < passes; k++) {
            uint64_t steps = 0; double t0 = now(), el;
            do {
                for (int i = 0; i < 1 << 16; i++) { p = *(void *volatile *)p; p = *(void *volatile *)p; p = *(void *volatile *)p; p = *(void *volatile *)p;
                                                    p = *(void *volatile *)p; p = *(void *volatile *)p; p = *(void *volatile *)p; p = *(void *volatile *)p; }
                steps += 8u << 16; el = now() - t0;
            } while (el < secs / passes);
            ns[k] = el / steps * 1e9;
            total += steps;
        }
        volatile void *sink = p; (void)sink;
#ifndef __APPLE__
        double hp = thp_pct(buf, len, thp);
#endif
        qsort(ns, passes, sizeof(double), cmpd);
        double med = passes % 2 ? ns[passes / 2] : 0.5 * (ns[passes / 2 - 1] + ns[passes / 2]);
#ifdef __APPLE__
        long page_bytes = sysconf(_SC_PAGESIZE);
#endif
        printf("{\"size_kb\": %ld, \"ns\": %.3f, \"ns_min\": %.3f, \"ns_max\": %.3f, \"passes\": %d, \"steps\": %llu, "
#ifdef __APPLE__
               "\"pages\": \"system\", \"page_bytes\": %ld, \"thp_pct\": null, \"cpu\": -1}\n",
               kb, med, ns[0], ns[passes - 1], passes, (unsigned long long)total, page_bytes);
#else
               "\"pages\": \"%s\", \"thp_pct\": %.1f, \"cpu\": %d}\n",
               kb, med, ns[0], ns[passes - 1], passes, (unsigned long long)total, thp ? "thp" : "4k", hp, pin ? cpu : -1);
#endif
        fflush(stdout);
        buf_free(raw, maplen); free(perm);
    }
    return 0;
}
