/* gpubench - fixed native GPU compute kernels through OpenCL, one source for Linux, Windows and macOS. Version 1.
 *
 * usage: gpubench list
 *        gpubench compute   <seconds 1-60>  <device index | -1>
 *        gpubench memory    <seconds 1-60>  <device index | -1> <array MiB, 0 = automatic>
 *        gpubench sustained <seconds 5-300> <device index | -1>
 *
 * This measures GPU *compute*. It draws nothing: rendering performance is measured in a browser (the BenchLab GPU
 * page), and the two are never combined into one figure.
 *
 * OpenCL is loaded at run time (libOpenCL.so.1, OpenCL.dll from System32, or the macOS framework). Nothing is linked at
 * build time and no SDK is needed to build. A machine without an OpenCL runtime, or without a GPU device in it, gets a
 * result with "status":"unavailable" and a reason, and exit code 0. The declarations below are the subset of the
 * Khronos OpenCL 1.1 API this file uses, with the constants checked against CL/cl.h.
 *
 * Devices: `list` prints every device of every platform in enumeration order. That position is the device index. A
 * device is marked software when it is a CPU device or its names contain a known software renderer (llvmpipe, pocl,
 * SwiftShader, ...). With index -1 the first GPU device that is not software is used, preferring one with its own memory
 * over one that shares host memory. A software device is never chosen automatically, only by its index, and the result
 * says so. On Linux, Mesa's OpenCL (rusticl) lists a GPU only when RUSTICL_ENABLE names its driver, so this process
 * sets it for itself when it is unset; nothing on the host is changed.
 *
 * Kernels (identical source on every device):
 *   int   xorshift32 per work item, `iters` rounds. Checked exactly against the host for 16 items.
 *   fp    four FP32 multiply-add chains per work item (x = x*a + b), contraction requested off. They converge to
 *         b/(1-a); the sum is checked. Counted as two floating-point operations per step.
 *   triad a[i] = b[i] + s*c[i] over three arrays (STREAM convention: 12 bytes moved per element); the result is checked.
 * `compute` and `sustained` run 2^20 work items per dispatch and calibrate `iters` so one dispatch takes about 150 ms,
 * well inside every driver's watchdog. Two warm-up dispatches are discarded. Every dispatch ends with clFinish and is
 * timed on the host's monotonic clock (on macOS the clock that stops during sleep).
 * `memory`: device copy (clEnqueueCopyBuffer, 8 bytes moved per element), triad, then host-to-device
 * (clEnqueueWriteBuffer) and device-to-host (clEnqueueReadBuffer) transfers of one array from pageable host memory;
 * the bytes read back are compared with the bytes written.
 *
 * Output: one JSON object on the last line.
 */
#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#define CLAPI __stdcall
#else
#ifndef __APPLE__
#define _POSIX_C_SOURCE 200809L   /* not _GNU_SOURCE: that binds strtol to a glibc 2.38 symbol */
#endif
#include <dlfcn.h>
#include <time.h>
#define CLAPI
#endif
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define GPUBENCH_VERSION 1
#define MAXDEV 32
#define MAXSAMP 8192
#define ITEMS ((size_t)1 << 20)

typedef int32_t cl_int;
typedef uint32_t cl_uint;
typedef uint64_t cl_ulong;
typedef struct cl_platform_ *cl_platform_id;
typedef struct cl_device_ *cl_device_id;
typedef struct cl_context_ *cl_context;
typedef struct cl_queue_ *cl_command_queue;
typedef struct cl_mem_ *cl_mem;
typedef struct cl_program_ *cl_program;
typedef struct cl_kernel_ *cl_kernel;
typedef struct cl_event_ *cl_event;

#define CL_PLATFORM_VERSION 0x0901
#define CL_PLATFORM_NAME 0x0902
#define CL_DEVICE_TYPE_CPU (1 << 1)
#define CL_DEVICE_TYPE_GPU (1 << 2)
#define CL_DEVICE_TYPE_ACCELERATOR (1 << 3)
#define CL_DEVICE_TYPE_ALL 0xFFFFFFFFu
#define CL_DEVICE_TYPE 0x1000
#define CL_DEVICE_VENDOR_ID 0x1001
#define CL_DEVICE_MAX_COMPUTE_UNITS 0x1002
#define CL_DEVICE_MAX_MEM_ALLOC_SIZE 0x1010
#define CL_DEVICE_GLOBAL_MEM_SIZE 0x101F
#define CL_DEVICE_NAME 0x102B
#define CL_DEVICE_VENDOR 0x102C
#define CL_DRIVER_VERSION 0x102D
#define CL_DEVICE_VERSION 0x102F
#define CL_DEVICE_HOST_UNIFIED_MEMORY 0x1035
#define CL_MEM_READ_WRITE (1 << 0)
#define CL_PROGRAM_BUILD_LOG 0x1183

#define CLFUNCS(X) \
    X(cl_int, clGetPlatformIDs, (cl_uint, cl_platform_id *, cl_uint *)) \
    X(cl_int, clGetPlatformInfo, (cl_platform_id, cl_uint, size_t, void *, size_t *)) \
    X(cl_int, clGetDeviceIDs, (cl_platform_id, cl_ulong, cl_uint, cl_device_id *, cl_uint *)) \
    X(cl_int, clGetDeviceInfo, (cl_device_id, cl_uint, size_t, void *, size_t *)) \
    X(cl_context, clCreateContext, (const intptr_t *, cl_uint, const cl_device_id *, void *, void *, cl_int *)) \
    X(cl_int, clReleaseContext, (cl_context)) \
    X(cl_command_queue, clCreateCommandQueue, (cl_context, cl_device_id, cl_ulong, cl_int *)) \
    X(cl_int, clReleaseCommandQueue, (cl_command_queue)) \
    X(cl_mem, clCreateBuffer, (cl_context, cl_ulong, size_t, void *, cl_int *)) \
    X(cl_int, clReleaseMemObject, (cl_mem)) \
    X(cl_program, clCreateProgramWithSource, (cl_context, cl_uint, const char **, const size_t *, cl_int *)) \
    X(cl_int, clBuildProgram, (cl_program, cl_uint, const cl_device_id *, const char *, void *, void *)) \
    X(cl_int, clGetProgramBuildInfo, (cl_program, cl_device_id, cl_uint, size_t, void *, size_t *)) \
    X(cl_int, clReleaseProgram, (cl_program)) \
    X(cl_kernel, clCreateKernel, (cl_program, const char *, cl_int *)) \
    X(cl_int, clReleaseKernel, (cl_kernel)) \
    X(cl_int, clSetKernelArg, (cl_kernel, cl_uint, size_t, const void *)) \
    X(cl_int, clEnqueueNDRangeKernel, (cl_command_queue, cl_kernel, cl_uint, const size_t *, const size_t *, const size_t *, cl_uint, const cl_event *, cl_event *)) \
    X(cl_int, clEnqueueReadBuffer, (cl_command_queue, cl_mem, cl_uint, size_t, size_t, void *, cl_uint, const cl_event *, cl_event *)) \
    X(cl_int, clEnqueueWriteBuffer, (cl_command_queue, cl_mem, cl_uint, size_t, size_t, const void *, cl_uint, const cl_event *, cl_event *)) \
    X(cl_int, clEnqueueCopyBuffer, (cl_command_queue, cl_mem, cl_mem, size_t, size_t, size_t, cl_uint, const cl_event *, cl_event *)) \
    X(cl_int, clFinish, (cl_command_queue))

#define X(ret, name, args) static ret (CLAPI *name) args;
CLFUNCS(X)
#undef X

static const char *KSRC =
    "#pragma OPENCL FP_CONTRACT OFF\n"
    "__kernel void k_int(__global uint *out, const uint iters, const uint seed) {\n"
    "  uint g = (uint)get_global_id(0);\n"
    "  uint x = (g * 2654435761u + seed) | 1u;\n"
    "  for (uint i = 0; i < iters; i++) { x ^= x << 13; x ^= x >> 17; x ^= x << 5; }\n"
    "  out[g] = x;\n"
    "}\n"
    "__kernel void k_fp(__global float *out, const uint iters, const float a, const float b) {\n"
    "  uint g = (uint)get_global_id(0);\n"
    "  float s = (float)(g & 1023u) * 0.0009765625f;\n"
    "  float x0 = s, x1 = s + 0.25f, x2 = s + 0.5f, x3 = s + 0.75f;\n"
    "  for (uint i = 0; i < iters; i++) { x0 = x0 * a + b; x1 = x1 * a + b; x2 = x2 * a + b; x3 = x3 * a + b; }\n"
    "  out[g] = x0 + x1 + x2 + x3;\n"
    "}\n"
    "__kernel void k_fill(__global float *b, __global float *c) {\n"
    "  size_t i = get_global_id(0);\n"
    "  b[i] = (float)(i & 65535u); c[i] = 1.0f;\n"
    "}\n"
    "__kernel void k_triad(__global float *a, __global const float *b, __global const float *c, const float s) {\n"
    "  size_t i = get_global_id(0);\n"
    "  a[i] = b[i] + s * c[i];\n"
    "}\n";

struct dev {
    cl_device_id id;
    char name[160], vendor[96], version[96], driver[96], platform[96], platform_version[96];
    cl_ulong type, global_mem, max_alloc;
    cl_uint vendor_id, units, unified;
    int software;
    const char *software_reason;
};
static struct dev devs[MAXDEV];
static int ndev;
static const char *mode = "list";

static double now_s(void) {
#ifdef _WIN32
    static LARGE_INTEGER f;
    LARGE_INTEGER c;
    if (!f.QuadPart) QueryPerformanceFrequency(&f);
    QueryPerformanceCounter(&c);
    return (double)c.QuadPart / (double)f.QuadPart;
#else
    struct timespec t;
#ifdef __APPLE__
    clock_gettime(CLOCK_UPTIME_RAW, &t);    /* does not advance while the Mac sleeps */
#else
    clock_gettime(CLOCK_MONOTONIC, &t);
#endif
    return (double)t.tv_sec + (double)t.tv_nsec * 1e-9;
#endif
}

static void jstr(const char *s) {
    putchar('"');
    for (const unsigned char *p = (const unsigned char *)s; *p; p++) {
        if (*p == '"' || *p == '\\') printf("\\%c", *p);
        else if (*p < 0x20) printf("\\u%04x", *p);
        else putchar(*p);
    }
    putchar('"');
}

static void head(const char *status) {
    printf("{\"gpubench\":%d,\"mode\":", GPUBENCH_VERSION);
    jstr(mode);
    printf(",\"api\":\"OpenCL\",\"status\":\"%s\"", status);
}

/* A machine that cannot run the test is a result, not a failure: exit 0 and say why. */
static void unavailable(const char *reason) {
    head("unavailable");
    printf(",\"reason\":");
    jstr(reason);
    printf(",\"devices_seen\":%d}\n", ndev);
    exit(0);
}

static void fail(const char *what, cl_int err) {
    head("error");
    printf(",\"reason\":");
    jstr(what);
    printf(",\"cl_error\":%d}\n", (int)err);
    exit(1);
}

static int load_opencl(void) {
#ifdef _WIN32
    HMODULE h = LoadLibraryExA("OpenCL.dll", NULL, 0x00000800 /* LOAD_LIBRARY_SEARCH_SYSTEM32 */);
    if (!h) return 0;
#define X(ret, name, args) if (!(name = (ret (CLAPI *) args)(void *)GetProcAddress(h, #name))) return 0;
#else
#ifdef __APPLE__
    void *h = dlopen("/System/Library/Frameworks/OpenCL.framework/OpenCL", RTLD_NOW | RTLD_LOCAL);
#else
    setenv("RUSTICL_ENABLE", "iris,radeonsi", 0);
    void *h = dlopen("libOpenCL.so.1", RTLD_NOW | RTLD_LOCAL);
    if (!h) h = dlopen("libOpenCL.so", RTLD_NOW | RTLD_LOCAL);
#endif
    if (!h) return 0;
#define X(ret, name, args) if (!(name = (ret (CLAPI *) args)dlsym(h, #name))) return 0;
#endif
    CLFUNCS(X)
#undef X
    return 1;
}

static int has(const char *hay, const char *needle) {
    size_t n = strlen(needle);
    for (; *hay; hay++) {
        size_t i = 0;
        while (i < n && hay[i] && (hay[i] | 0x20) == (needle[i] | 0x20)) i++;
        if (i == n) return 1;
    }
    return 0;
}

static void dstr(cl_device_id d, cl_uint what, char *buf, size_t cap) {
    buf[0] = 0;
    if (clGetDeviceInfo(d, what, cap - 1, buf, NULL) != 0) buf[0] = 0;
    buf[cap - 1] = 0;
    size_t n = strlen(buf);
    while (n && (buf[n - 1] == ' ' || buf[n - 1] == '\n')) buf[--n] = 0;
}

static void enumerate(void) {
    static const char *SOFT[] = {"llvmpipe", "softpipe", "swiftshader", "pocl", "portable computing language", "oclgrind",
                                 "software", "basic render", "swrast", NULL};
    cl_platform_id plats[8];
    cl_uint np = 0;
    if (clGetPlatformIDs(8, plats, &np) != 0) np = 0;
    if (np > 8) np = 8;
    for (cl_uint p = 0; p < np; p++) {
        cl_device_id ids[16];
        cl_uint nd = 0;
        if (clGetDeviceIDs(plats[p], CL_DEVICE_TYPE_ALL, 16, ids, &nd) != 0) continue;
        if (nd > 16) nd = 16;
        for (cl_uint i = 0; i < nd && ndev < MAXDEV; i++) {
            struct dev *d = &devs[ndev++];
            memset(d, 0, sizeof *d);
            d->id = ids[i];
            clGetPlatformInfo(plats[p], CL_PLATFORM_NAME, sizeof d->platform - 1, d->platform, NULL);
            clGetPlatformInfo(plats[p], CL_PLATFORM_VERSION, sizeof d->platform_version - 1, d->platform_version, NULL);
            dstr(ids[i], CL_DEVICE_NAME, d->name, sizeof d->name);
            dstr(ids[i], CL_DEVICE_VENDOR, d->vendor, sizeof d->vendor);
            dstr(ids[i], CL_DEVICE_VERSION, d->version, sizeof d->version);
            dstr(ids[i], CL_DRIVER_VERSION, d->driver, sizeof d->driver);
            clGetDeviceInfo(ids[i], CL_DEVICE_TYPE, sizeof d->type, &d->type, NULL);
            clGetDeviceInfo(ids[i], CL_DEVICE_GLOBAL_MEM_SIZE, sizeof d->global_mem, &d->global_mem, NULL);
            clGetDeviceInfo(ids[i], CL_DEVICE_MAX_MEM_ALLOC_SIZE, sizeof d->max_alloc, &d->max_alloc, NULL);
            clGetDeviceInfo(ids[i], CL_DEVICE_VENDOR_ID, sizeof d->vendor_id, &d->vendor_id, NULL);
            clGetDeviceInfo(ids[i], CL_DEVICE_MAX_COMPUTE_UNITS, sizeof d->units, &d->units, NULL);
            clGetDeviceInfo(ids[i], CL_DEVICE_HOST_UNIFIED_MEMORY, sizeof d->unified, &d->unified, NULL);
            if (d->type & CL_DEVICE_TYPE_CPU) {
                d->software = 1;
                d->software_reason = "OpenCL CPU device";
            }
            for (int k = 0; SOFT[k] && !d->software; k++)
                if (has(d->name, SOFT[k]) || has(d->platform, SOFT[k])) {
                    d->software = 1;
                    d->software_reason = SOFT[k];
                }
        }
    }
}

static void jdev(int i) {
    struct dev *d = &devs[i];
    printf("{\"index\":%d,\"name\":", i);
    jstr(d->name);
    printf(",\"vendor\":");
    jstr(d->vendor);
    printf(",\"vendor_id\":%u,\"type\":\"%s\",\"software\":%s,\"software_reason\":", d->vendor_id,
           d->type & CL_DEVICE_TYPE_GPU ? "gpu" : d->type & CL_DEVICE_TYPE_CPU ? "cpu" : d->type & CL_DEVICE_TYPE_ACCELERATOR ? "accelerator" : "other",
           d->software ? "true" : "false");
    jstr(d->software_reason ? d->software_reason : "");
    printf(",\"device_version\":");
    jstr(d->version);
    printf(",\"driver\":");
    jstr(d->driver);
    printf(",\"platform\":");
    jstr(d->platform);
    printf(",\"platform_version\":");
    jstr(d->platform_version);
    printf(",\"memory_bytes\":%llu,\"max_alloc_bytes\":%llu,\"compute_units\":%u,\"unified_memory\":%s}",
           (unsigned long long)d->global_mem, (unsigned long long)d->max_alloc, d->units, d->unified ? "true" : "false");
}

static const char *selection;
static int choose(int want) {
    if (want >= 0) {
        if (want >= ndev) unavailable("the selected GPU device index does not exist on this machine");
        selection = "selected by index";
        return want;
    }
    int pick = -1;
    for (int i = 0; i < ndev; i++) {
        if (devs[i].software || !(devs[i].type & CL_DEVICE_TYPE_GPU)) continue;
        if (!devs[i].unified) {
            selection = "automatic: first GPU with its own memory";
            return i;
        }
        if (pick < 0) pick = i;
    }
    if (pick < 0) unavailable(ndev ? "OpenCL lists no hardware GPU device (software or CPU devices only)"
                                   : "the OpenCL runtime lists no device");
    selection = "automatic: first GPU (shares host memory)";
    return pick;
}

static cl_context ctx;
static cl_command_queue q;
static cl_program prog;
static struct dev *D;

static void setup(int di) {
    cl_int e = 0;
    D = &devs[di];
    ctx = clCreateContext(NULL, 1, &D->id, NULL, NULL, &e);
    if (!ctx || e) fail("clCreateContext", e);
    q = clCreateCommandQueue(ctx, D->id, 0, &e);
    if (!q || e) fail("clCreateCommandQueue", e);
    prog = clCreateProgramWithSource(ctx, 1, &KSRC, NULL, &e);
    if (!prog || e) fail("clCreateProgramWithSource", e);
    e = clBuildProgram(prog, 1, &D->id, "", NULL, NULL);
    if (e) {
        static char log[600], msg[700];
        log[0] = 0;
        clGetProgramBuildInfo(prog, D->id, CL_PROGRAM_BUILD_LOG, sizeof log - 1, log, NULL);
        snprintf(msg, sizeof msg, "clBuildProgram: %s", log);
        fail(msg, e);
    }
}

static cl_kernel kern(const char *name) {
    cl_int e = 0;
    cl_kernel k = clCreateKernel(prog, name, &e);
    if (!k || e) fail(name, e);
    return k;
}

static cl_mem buffer(size_t bytes) {
    cl_int e = 0;
    cl_mem m = clCreateBuffer(ctx, CL_MEM_READ_WRITE, bytes, NULL, &e);
    if (!m || e) fail("clCreateBuffer", e);
    return m;
}

static double dispatch(cl_kernel k, size_t n) {
    double t = now_s();
    cl_int e = clEnqueueNDRangeKernel(q, k, 1, NULL, &n, NULL, 0, NULL, NULL);
    if (e) fail("clEnqueueNDRangeKernel", e);
    e = clFinish(q);
    if (e) fail("clFinish", e);
    return now_s() - t;
}

static int cmpd(const void *a, const void *b) {
    double x = *(const double *)a, y = *(const double *)b;
    return x < y ? -1 : x > y;
}

struct summ { double median, best, worst, cv; int n; };
static struct summ stats(double *v, int n) {
    struct summ s = {0, 0, 0, 0, n};
    if (!n) return s;
    double sum = 0, sq = 0;
    for (int i = 0; i < n; i++) sum += v[i];
    double mean = sum / n;
    for (int i = 0; i < n; i++) sq += (v[i] - mean) * (v[i] - mean);
    qsort(v, n, sizeof *v, cmpd);
    s.median = n & 1 ? v[n / 2] : (v[n / 2 - 1] + v[n / 2]) / 2;
    s.best = v[n - 1];
    s.worst = v[0];
    s.cv = mean > 0 ? sqrt(sq / n) / mean : 0;
    return s;
}

static void jstat(const char *key, struct summ s) {
    printf(",\"%s\":{\"median\":%.6g,\"best\":%.6g,\"worst\":%.6g,\"cv\":%.5f,\"samples\":%d}", key, s.median, s.best, s.worst, s.cv, s.n);
}

/* One compute kernel: calibrate iters, warm up, then time dispatches for `seconds`. ops_per_iter is the operations one
 * work item performs per round. Returns the calibrated iters; rates[] holds operations per second for each dispatch. */
static double rates[MAXSAMP], ends[MAXSAMP];
static cl_uint timed(cl_kernel k, double seconds, double ops_per_iter, int *n) {
    cl_uint iters = 16;
    double dt;
    for (;;) {
        clSetKernelArg(k, 1, sizeof iters, &iters);
        dt = dispatch(k, ITEMS);
        if (dt >= 0.05 || iters >= (1u << 22)) break;
        iters *= dt < 0.005 ? 8 : 2;
    }
    double scaled = (double)iters * 0.15 / (dt > 1e-6 ? dt : 1e-6);
    iters = scaled < 4 ? 4 : scaled > (double)(1u << 24) ? (1u << 24) : (cl_uint)scaled;
    clSetKernelArg(k, 1, sizeof iters, &iters);
    dispatch(k, ITEMS);
    dispatch(k, ITEMS);
    double t0 = now_s();
    *n = 0;
    do {
        dt = dispatch(k, ITEMS);
        ends[*n] = now_s() - t0;
        rates[(*n)++] = (double)ITEMS * (double)iters * ops_per_iter / dt;
    } while (ends[*n - 1] < seconds && *n < MAXSAMP);
    return iters;
}

static uint32_t host_int(uint32_t g, uint32_t iters, uint32_t seed) {
    uint32_t x = (g * 2654435761u + seed) | 1u;
    for (uint32_t i = 0; i < iters; i++) { x ^= x << 13; x ^= x >> 17; x ^= x << 5; }
    return x;
}

static void read_back(cl_mem m, size_t off, size_t bytes, void *dst) {
    cl_int e = clEnqueueReadBuffer(q, m, 1, off, bytes, dst, 0, NULL, NULL);
    if (e) fail("clEnqueueReadBuffer", e);
}

static cl_kernel fp_kernel(cl_mem out) {
    const float a = 0.5f, b = 1.0f;
    cl_kernel k = kern("k_fp");
    clSetKernelArg(k, 0, sizeof out, &out);
    clSetKernelArg(k, 2, sizeof a, &a);
    clSetKernelArg(k, 3, sizeof b, &b);
    return k;
}

static int fp_ok(cl_mem out) {
    static const size_t pick[4] = {0, 1023, ITEMS / 2 + 7, ITEMS - 1};
    for (int i = 0; i < 4; i++) {
        float v = 0;
        read_back(out, pick[i] * 4, 4, &v);
        if (!(fabsf(v - 8.0f) < 1e-3f)) return 0;       /* four chains, each converged to b/(1-a) = 2 */
    }
    return 1;
}

static void tail(int di) {
    printf(",\"selection\":");
    jstr(selection);
    printf(",\"devices_seen\":%d,\"device\":", ndev);
    jdev(di);
    printf("}\n");
}

static void run_compute(int di, double seconds) {
    const cl_uint seed = 0x9E3779B9u;
    int ni, nf, ok = 1;
    cl_mem out = buffer(ITEMS * 4);
    cl_kernel ki = kern("k_int");
    clSetKernelArg(ki, 0, sizeof out, &out);
    clSetKernelArg(ki, 2, sizeof seed, &seed);
    cl_uint ii = timed(ki, seconds, 1.0, &ni);
    for (int s = 0; s < 16; s++) {
        uint32_t g = (uint32_t)((ITEMS - 1) / 15 * (size_t)s), v = 0;
        read_back(out, (size_t)g * 4, 4, &v);
        if (v != host_int(g, ii, seed)) ok = 0;
    }
    struct summ si = stats(rates, ni);
    cl_kernel kf = fp_kernel(out);
    cl_uint fi = timed(kf, seconds, 8.0, &nf);
    if (!fp_ok(out)) ok = 0;
    struct summ sf = stats(rates, nf);
    if (!ok) fail("the device returned wrong results for the fixed kernels", 0);
    head("ok");
    printf(",\"items\":%llu,\"int_iters\":%u,\"fp_iters\":%u,\"verified\":true", (unsigned long long)ITEMS, ii, fi);
    jstat("int_ops", si);
    jstat("fp_flops", sf);
    tail(di);
}

static void run_sustained(int di, double seconds) {
    int n;
    cl_mem out = buffer(ITEMS * 4);
    cl_kernel kf = fp_kernel(out);
    cl_uint fi = timed(kf, seconds, 8.0, &n);
    if (!fp_ok(out)) fail("the device returned wrong results for the fixed kernels", 0);
    /* Windows of at least one second, at most 60 of them: the mean rate of the dispatches that ended in each. */
    double win = seconds / 60 > 1 ? seconds / 60 : 1;
    head("ok");
    printf(",\"items\":%llu,\"fp_iters\":%u,\"verified\":true,\"window_s\":%.3f,\"dispatches\":%d,\"points\":[",
           (unsigned long long)ITEMS, fi, win, n);
    int first = 1, i = 0;
    for (double edge = win; i < n; edge += win) {
        double sum = 0;
        int c = 0;
        while (i < n && ends[i] <= edge) { sum += rates[i++]; c++; }
        if (!c) continue;
        printf("%s{\"t\":%.2f,\"flops\":%.6g}", first ? "" : ",", edge, sum / c);
        first = 0;
    }
    printf("]");
    tail(di);
}

static void run_memory(int di, double seconds, long want_mb) {
    cl_ulong cap = 128ull << 20;
    if (D->max_alloc && D->max_alloc / 2 < cap) cap = D->max_alloc / 2;
    if (D->global_mem && D->global_mem / 8 < cap) cap = D->global_mem / 8;
    if (want_mb > 0 && ((cl_ulong)want_mb << 20) < cap) cap = (cl_ulong)want_mb << 20;
    size_t bytes = (size_t)(cap >> 24) << 24;                 /* whole multiples of 16 MiB */
    if (bytes < ((size_t)16 << 20)) unavailable("device memory limits are too small for the GPU memory test");
    size_t n = bytes / 4;
    double per = seconds / 2 > 1 ? seconds / 2 : 1, dt, t0;
    const float s = 3.0f;
    cl_int e;
    cl_mem a = buffer(bytes), b = buffer(bytes), c = buffer(bytes);
    cl_kernel kfill = kern("k_fill"), kt = kern("k_triad");
    clSetKernelArg(kfill, 0, sizeof b, &b);
    clSetKernelArg(kfill, 1, sizeof c, &c);
    dispatch(kfill, n);
    clSetKernelArg(kt, 0, sizeof a, &a);
    clSetKernelArg(kt, 1, sizeof b, &b);
    clSetKernelArg(kt, 2, sizeof c, &c);
    clSetKernelArg(kt, 3, sizeof s, &s);
    dispatch(kt, n);
    int nt = 0, nc = 0, nw = 0, nr = 0, ok = 1;
    static double rt[MAXSAMP], rc[MAXSAMP], rw[MAXSAMP], rr[MAXSAMP];
    for (t0 = now_s(); (now_s() - t0 < per || nt < 3) && nt < MAXSAMP;) rt[nt++] = 3.0 * (double)bytes / dispatch(kt, n);
    for (size_t i = 0; i < 4; i++) {
        size_t at = (n - 1) / 3 * i;
        float v = 0;
        read_back(a, at * 4, 4, &v);
        if (v != (float)(at & 65535u) + 3.0f) ok = 0;
    }
    for (t0 = now_s(); (now_s() - t0 < per || nc < 3) && nc < MAXSAMP;) {
        dt = now_s();
        if ((e = clEnqueueCopyBuffer(q, b, a, 0, 0, bytes, 0, NULL, NULL))) fail("clEnqueueCopyBuffer", e);
        if ((e = clFinish(q))) fail("clFinish", e);
        rc[nc++] = 2.0 * (double)bytes / (now_s() - dt);
    }
    /* Validate the copy before the destination is overwritten by the transfer test. */
    for (size_t i = 0; i < 4; i++) {
        size_t at = (n - 1) / 3 * i;
        float v = 0;
        read_back(a, at * 4, 4, &v);
        if (v != (float)(at & 65535u)) ok = 0;
    }
    unsigned char *h = malloc(bytes), *h2 = malloc(bytes);
    if (!h || !h2) fail("host memory for the transfer test", 0);
    uint32_t x = 0x2545F491u;
    for (size_t i = 0; i + 4 <= bytes; i += 4) { x ^= x << 13; x ^= x >> 17; x ^= x << 5; memcpy(h + i, &x, 4); }
    memset(h2, 0, bytes);
    if ((e = clEnqueueWriteBuffer(q, a, 1, 0, bytes, h, 0, NULL, NULL))) fail("clEnqueueWriteBuffer", e);
    if ((e = clFinish(q))) fail("clFinish", e);
    for (t0 = now_s(); (now_s() - t0 < per || nw < 3) && nw < MAXSAMP;) {
        dt = now_s();
        if ((e = clEnqueueWriteBuffer(q, a, 1, 0, bytes, h, 0, NULL, NULL))) fail("clEnqueueWriteBuffer", e);
        if ((e = clFinish(q))) fail("clFinish", e);
        rw[nw++] = (double)bytes / (now_s() - dt);
    }
    for (t0 = now_s(); (now_s() - t0 < per || nr < 3) && nr < MAXSAMP;) {
        dt = now_s();
        read_back(a, 0, bytes, h2);
        if ((e = clFinish(q))) fail("clFinish", e);
        rr[nr++] = (double)bytes / (now_s() - dt);
    }
    if (memcmp(h, h2, bytes)) ok = 0;
    if (!ok) fail("the device returned wrong data in the memory test", 0);
    head("ok");
    printf(",\"array_bytes\":%llu,\"verified\":true", (unsigned long long)bytes);
    jstat("triad_bps", stats(rt, nt));
    jstat("copy_bps", stats(rc, nc));
    jstat("write_bps", stats(rw, nw));
    jstat("read_bps", stats(rr, nr));
    tail(di);
}

int main(int argc, char **argv) {
    if (argc >= 2) mode = argv[1];
    int is_list = !strcmp(mode, "list"), is_c = !strcmp(mode, "compute"), is_m = !strcmp(mode, "memory"), is_s = !strcmp(mode, "sustained");
    if (!(is_list && argc == 2) && !((is_c || is_s) && argc == 4) && !(is_m && argc == 5)) {
        fprintf(stderr, "usage: gpubench list | compute <s> <device> | memory <s> <device> <MiB> | sustained <s> <device>\n");
        return 2;
    }
    long seconds = is_list ? 0 : atol(argv[2]), want = is_list ? -1 : atol(argv[3]), mb = is_m ? atol(argv[4]) : 0;
    if (!is_list && (seconds < (is_s ? 5 : 1) || seconds > (is_s ? 300 : 60) || want < -1 || want >= MAXDEV || mb < 0 || mb > 4096)) {
        fprintf(stderr, "gpubench: argument out of range\n");
        return 2;
    }
    if (!load_opencl()) {
        if (!is_list) unavailable("no OpenCL runtime is installed on this machine");
        head("unavailable");
        printf(",\"reason\":\"no OpenCL runtime is installed on this machine\",\"devices\":[]}\n");
        return 0;
    }
    enumerate();
    if (is_list) {
        head("ok");
        printf(",\"devices\":[");
        for (int i = 0; i < ndev; i++) {
            if (i) putchar(',');
            jdev(i);
        }
        printf("]}\n");
        return 0;
    }
    int di = choose((int)want);
    setup(di);
    if (is_c) run_compute(di, (double)seconds);
    else if (is_s) run_sustained(di, (double)seconds);
    else run_memory(di, (double)seconds, mb);
    return 0;
}
