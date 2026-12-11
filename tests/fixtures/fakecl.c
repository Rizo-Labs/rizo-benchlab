/* Test double for the OpenCL runtime: enough of the API for benchcore/native/gpubench.c, executing its four kernels on
 * the CPU. Built as libOpenCL.so.1 and found through LD_LIBRARY_PATH, so the helper's device selection, calibration,
 * verification and failure paths are tested on machines with no GPU. Never shipped.
 *
 * FAKECL_DEVICES is a comma-separated list, one device each, in enumeration order:
 *   discrete  a GPU with its own memory          unified  a GPU sharing host memory
 *   cpu       an OpenCL CPU device               llvmpipe a "GPU" whose name is a software rasteriser
 *   wrong     a GPU whose kernels return wrong results      nobuild  a GPU whose compiler rejects the program
 *   badcopy   a GPU whose device copy returns zeros         tiny     a device with very little memory
 */
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

struct dev { const char *kind; };
struct mem { unsigned char *p; size_t n; };
struct kern { char name[16]; unsigned char arg[4][8]; struct dev *d; };
static struct dev devs[16];
static int ndev = -1;
static struct dev *cur;

static void init(void) {
    if (ndev >= 0) return;
    ndev = 0;
    const char *e = getenv("FAKECL_DEVICES");
    static char buf[256];
    strncpy(buf, e ? e : "", sizeof buf - 1);
    for (char *t = strtok(buf, ","); t && ndev < 16; t = strtok(NULL, ",")) devs[ndev++].kind = t;
}

static int32_t put(const void *src, size_t n, size_t cap, void *dst, size_t *ret) {
    if (ret) *ret = n;
    if (dst) memcpy(dst, src, n < cap ? n : cap);
    return 0;
}
static int32_t puts_(const char *s, size_t cap, void *dst, size_t *ret) { return put(s, strlen(s) + 1, cap, dst, ret); }

int32_t clGetPlatformIDs(uint32_t n, void **p, uint32_t *np) { init(); if (np) *np = 1; if (p && n) p[0] = (void *)devs; return 0; }
int32_t clGetPlatformInfo(void *p, uint32_t what, size_t cap, void *dst, size_t *ret) {
    (void)p;
    return puts_(what == 0x0902 ? "FakeCL" : "OpenCL 3.0 FakeCL", cap, dst, ret);
}
int32_t clGetDeviceIDs(void *p, uint64_t type, uint32_t n, void **d, uint32_t *nd) {
    (void)p; (void)type;
    init();
    if (nd) *nd = (uint32_t)ndev;
    for (int i = 0; d && i < ndev && i < (int)n; i++) d[i] = &devs[i];
    return ndev ? 0 : -1;
}
int32_t clGetDeviceInfo(void *dv, uint32_t what, size_t cap, void *dst, size_t *ret) {
    struct dev *d = dv;
    int cpu = !strcmp(d->kind, "cpu"), uni = !strcmp(d->kind, "unified"), soft = !strcmp(d->kind, "llvmpipe");
    uint64_t u64;
    uint32_t u32;
    switch (what) {
    case 0x1000: u64 = cpu ? 2 : 4; return put(&u64, 8, cap, dst, ret);
    case 0x1001: u32 = 0x10de; return put(&u32, 4, cap, dst, ret);
    case 0x1002: u32 = 8; return put(&u32, 4, cap, dst, ret);
    case 0x1010: u64 = (!strcmp(d->kind, "tiny") ? 16ull : 256ull) << 20; return put(&u64, 8, cap, dst, ret);
    case 0x101F: u64 = !strcmp(d->kind, "tiny") ? 64ull << 20 : uni ? 8ull << 30 : 1ull << 30; return put(&u64, 8, cap, dst, ret);
    case 0x1035: u32 = uni || cpu; return put(&u32, 4, cap, dst, ret);
    case 0x102B: return puts_(cpu ? "Fake CPU" : soft ? "llvmpipe (LLVM 19, 256 bits)" : uni ? "Fake \"Integrated\" GPU" : !strcmp(d->kind, "discrete") ? "Fake Discrete GPU" : d->kind, cap, dst, ret);
    case 0x102C: return puts_("Fake Vendor", cap, dst, ret);
    case 0x102D: return puts_("1.2.3", cap, dst, ret);
    case 0x102F: return puts_("OpenCL 3.0 Fake", cap, dst, ret);
    }
    return -30;
}
void *clCreateContext(const intptr_t *pr, uint32_t n, void **d, void *cb, void *ud, int32_t *e) { (void)pr; (void)n; (void)cb; (void)ud; cur = d[0]; if (e) *e = 0; return cur; }
int32_t clReleaseContext(void *c) { (void)c; return 0; }
void *clCreateCommandQueue(void *c, void *d, uint64_t pr, int32_t *e) { (void)c; (void)pr; if (e) *e = 0; return d; }
int32_t clReleaseCommandQueue(void *q) { (void)q; return 0; }
void *clCreateBuffer(void *c, uint64_t fl, size_t n, void *hp, int32_t *e) {
    (void)c; (void)fl; (void)hp;
    struct mem *m = malloc(sizeof *m);
    m->p = calloc(1, n); m->n = n;
    if (e) *e = m->p ? 0 : -4;
    return m->p ? m : NULL;
}
int32_t clReleaseMemObject(void *m) { free(((struct mem *)m)->p); free(m); return 0; }
void *clCreateProgramWithSource(void *c, uint32_t n, const char **s, const size_t *l, int32_t *e) { (void)n; (void)s; (void)l; if (e) *e = 0; return c; }
int32_t clBuildProgram(void *p, uint32_t n, void **d, const char *o, void *cb, void *ud) { (void)p; (void)n; (void)d; (void)o; (void)cb; (void)ud; return strcmp(cur->kind, "nobuild") ? 0 : -11; }
int32_t clGetProgramBuildInfo(void *p, void *d, uint32_t w, size_t cap, void *dst, size_t *ret) { (void)p; (void)d; (void)w; return puts_("fake compiler: error on line 1", cap, dst, ret); }
int32_t clReleaseProgram(void *p) { (void)p; return 0; }
void *clCreateKernel(void *p, const char *name, int32_t *e) {
    (void)p;
    struct kern *k = calloc(1, sizeof *k);
    strncpy(k->name, name, sizeof k->name - 1);
    k->d = cur;
    if (e) *e = 0;
    return k;
}
int32_t clReleaseKernel(void *k) { free(k); return 0; }
int32_t clSetKernelArg(void *kv, uint32_t i, size_t n, const void *v) { struct kern *k = kv; if (i > 3 || n > 8) return -51; memcpy(k->arg[i], v, n); return 0; }

int32_t clEnqueueNDRangeKernel(void *q, void *kv, uint32_t dim, const size_t *off, const size_t *gws, const size_t *lws, uint32_t ne, void *ev, void *out) {
    (void)q; (void)dim; (void)off; (void)lws; (void)ne; (void)ev; (void)out;
    struct kern *k = kv;
    size_t n = gws[0];
    struct mem *m0, *m1, *m2;
    memcpy(&m0, k->arg[0], sizeof m0);
    int wrong = !strcmp(k->d->kind, "wrong");
    if (!strcmp(k->name, "k_int")) {
        uint32_t iters, seed, *o = (uint32_t *)m0->p;
        memcpy(&iters, k->arg[1], 4); memcpy(&seed, k->arg[2], 4);
        for (size_t g = 0; g < n; g++) {
            uint32_t x = ((uint32_t)g * 2654435761u + seed) | 1u;
            for (uint32_t i = 0; i < iters; i++) { x ^= x << 13; x ^= x >> 17; x ^= x << 5; }
            o[g] = x + (uint32_t)wrong;
        }
    } else if (!strcmp(k->name, "k_fp")) {
        uint32_t iters;
        float a, b, *o = (float *)m0->p;
        memcpy(&iters, k->arg[1], 4); memcpy(&a, k->arg[2], 4); memcpy(&b, k->arg[3], 4);
        for (size_t g = 0; g < n; g++) {
            float s = (float)(g & 1023u) * 0.0009765625f, x0 = s, x1 = s + 0.25f, x2 = s + 0.5f, x3 = s + 0.75f;
            for (uint32_t i = 0; i < iters; i++) { x0 = x0 * a + b; x1 = x1 * a + b; x2 = x2 * a + b; x3 = x3 * a + b; }
            o[g] = x0 + x1 + x2 + x3;
        }
    } else if (!strcmp(k->name, "k_fill")) {
        memcpy(&m1, k->arg[1], sizeof m1);
        float *b = (float *)m0->p, *c = (float *)m1->p;
        for (size_t i = 0; i < n; i++) { b[i] = (float)(i & 65535u); c[i] = 1.0f; }
    } else if (!strcmp(k->name, "k_triad")) {
        memcpy(&m1, k->arg[1], sizeof m1); memcpy(&m2, k->arg[2], sizeof m2);
        float s, *a = (float *)m0->p, *b = (float *)m1->p, *c = (float *)m2->p;
        memcpy(&s, k->arg[3], 4);
        for (size_t i = 0; i < n; i++) a[i] = b[i] + s * c[i] + (float)wrong;
    } else return -46;
    return 0;
}
int32_t clEnqueueReadBuffer(void *q, void *m, uint32_t bl, size_t off, size_t n, void *dst, uint32_t ne, void *ev, void *out) { (void)q; (void)bl; (void)ne; (void)ev; (void)out; memcpy(dst, ((struct mem *)m)->p + off, n); return 0; }
int32_t clEnqueueWriteBuffer(void *q, void *m, uint32_t bl, size_t off, size_t n, const void *src, uint32_t ne, void *ev, void *out) { (void)q; (void)bl; (void)ne; (void)ev; (void)out; memcpy(((struct mem *)m)->p + off, src, n); return 0; }
int32_t clEnqueueCopyBuffer(void *q, void *s, void *d, size_t so, size_t dof, size_t n, uint32_t ne, void *ev, void *out) { (void)q; (void)ne; (void)ev; (void)out; if (!strcmp(cur->kind, "badcopy")) memset(((struct mem *)d)->p + dof, 0, n); else memcpy(((struct mem *)d)->p + dof, ((struct mem *)s)->p + so, n); return 0; }
int32_t clFinish(void *q) { (void)q; return 0; }
