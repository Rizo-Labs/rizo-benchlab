/* Small fixed-workload helper for Apple Silicon. This is intentionally not a command interpreter. */
#define _DARWIN_C_SOURCE
#include <CommonCrypto/CommonCryptor.h>
#include <CommonCrypto/CommonDigest.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <zlib.h>
#include <fcntl.h>
#include <unistd.h>
#include <sys/stat.h>

static double now_s(void) { struct timespec t; clock_gettime(CLOCK_MONOTONIC, &t); return t.tv_sec + t.tv_nsec * 1e-9; }
static uint64_t sink;
typedef struct { int sec; double result; } work_t;
static void *cpu_worker(void *p) { work_t *w=p; double end=now_s()+w->sec; uint64_t n=0, x=0x123456789abcdefULL;
    do { for(int i=0;i<2048;i++){x ^= x<<13; x ^= x>>7; x ^= x<<17; n++;} } while(now_s()<end);
    __atomic_fetch_xor(&sink,x,__ATOMIC_RELAXED); w->result=n/(double)w->sec; return NULL; }
typedef struct { int sec; double mib_s; } zip_t;
static void *zip_worker(void *p) { zip_t *w=p; const size_t n=1<<20; unsigned char *src=malloc(n), *dst=malloc(compressBound(n));
    if(!src||!dst){w->mib_s=0;free(src);free(dst);return NULL;} for(size_t i=0;i<n;i++)src[i]=(unsigned char)((i*131u+i/17u)&255);
    double end=now_s()+w->sec; uint64_t bytes=0; while(now_s()<end){uLongf d=compressBound(n); if(compress2(dst,&d,src,n,6)!=Z_OK)break; bytes+=n; __atomic_fetch_add(&sink,dst[bytes%d],__ATOMIC_RELAXED);}
    w->mib_s=bytes/(double)w->sec/1048576.0; free(src);free(dst);return NULL; }
#define MAXW 64   /* worker ceiling of the binary; the agent's local policy (default 2 on macOS) sets the real one */
static int run_workers(int n, int sec, int zip, double *out) { pthread_t th[MAXW]; work_t cw[MAXW]; zip_t zw[MAXW];
    if(n<1||n>MAXW||sec<1||sec>60)return 2; for(int i=0;i<n;i++){if(zip){zw[i]=(zip_t){sec,0}; if(pthread_create(&th[i],0,zip_worker,&zw[i]))return 3;}else{cw[i]=(work_t){sec,0}; if(pthread_create(&th[i],0,cpu_worker,&cw[i]))return 3;}}
    for(int i=0;i<n;i++){pthread_join(th[i],0);out[i]=zip?zw[i].mib_s:cw[i].result;}return 0; }
/* One pass with a single worker, then one with n workers whose rates are summed (aggregate throughput). */
static int passes(int sec,int n,int zip,double *single,double *multi) { double s[1], m[MAXW];
    if(run_workers(1,sec,zip,s)||run_workers(n,sec,zip,m))return 2; *single=s[0]; *multi=0; for(int i=0;i<n;i++)*multi+=m[i]; return 0; }
static int cpu(int sec,int n) { double one, all; if(passes(sec,n,0,&one,&all))return 2;
    printf("{\"method\":\"xorshift64 integer loop\",\"threads\":%d,\"single_ops\":%.2f,\"multi_ops\":%.2f}\n",n,one,all);return 0; }
static int compress_test(int sec,int n) { double one, all; if(passes(sec,n,1,&one,&all))return 2;
    printf("{\"threads\":%d,\"single_mib_s\":%.3f,\"multi_mib_s\":%.3f}\n",n,one,all);return 0; }
static int crypto(int sec) { const size_t n=8192; uint8_t key[32]={0},iv[16]={0},in[8192]={0},out[8208],hash[CC_SHA256_DIGEST_LENGTH];
    uint64_t aes=0,sha=0; double e=now_s()+sec; while(now_s()<e){size_t moved=0;CCCryptorStatus s=CCCrypt(kCCEncrypt,kCCAlgorithmAES,kCCOptionPKCS7Padding,key,32,iv,in,n,out,sizeof(out),&moved); if(s!=kCCSuccess)return 3;aes+=n;}
    e=now_s()+sec; while(now_s()<e){CC_SHA256(in,(CC_LONG)n,hash);sha+=n;__atomic_fetch_add(&sink,hash[0],__ATOMIC_RELAXED);}
    printf("{\"aes_mib_s\":%.3f,\"sha256_mib_s\":%.3f}\n",aes/(double)sec/1048576.0,sha/(double)sec/1048576.0);return 0; }
static int full_io(int fd,void *buf,size_t n,off_t off,int writeit){size_t d=0;while(d<n){ssize_t k=writeit?pwrite(fd,(char*)buf+d,n-d,off+d):pread(fd,(char*)buf+d,n-d,off+d);if(k<=0)return -1;d+=(size_t)k;}return 0;}
static int storage(const char *path,int mib,int sec){if(mib<64||mib>8192||sec<1||sec>60)return 2;int fd=open(path,O_CREAT|O_EXCL|O_RDWR,0600);if(fd<0){perror("open");return 3;}
    size_t total=(size_t)mib*1048576,chunk=1<<20;char *buf=malloc(chunk);if(!buf){close(fd);unlink(path);return 3;}for(size_t i=0;i<chunk;i++)buf[i]=(char)(i*31u);
    double t=now_s();for(size_t off=0;off<total;off+=chunk)if(full_io(fd,buf,chunk,off,1)){free(buf);close(fd);unlink(path);return 4;}fsync(fd);double wt=now_s()-t;
    t=now_s();for(size_t off=0;off<total;off+=chunk)if(full_io(fd,buf,chunk,off,0)){free(buf);close(fd);unlink(path);return 4;}double rt=now_s()-t;
    uint64_t ops=0;double end=now_s()+sec;while(now_s()<end){off_t off=(off_t)((ops*7919u)%(total/4096))*4096;if(full_io(fd,buf,4096,off,0))break;ops++;}
    close(fd);unlink(path);free(buf);printf("{\"write_mib_s\":%.3f,\"read_mib_s\":%.3f,\"random_iops\":%.2f}\n",mib/wt,mib/rt,ops/(double)sec);return 0;}
int main(int argc,char **argv){if(argc<4)return 2;int sec=atoi(argv[2]),n=atoi(argv[3]);if(!strcmp(argv[1],"cpu"))return cpu(sec,n);if(!strcmp(argv[1],"compress"))return compress_test(sec,n);if(!strcmp(argv[1],"crypto"))return crypto(sec);
    if(!strcmp(argv[1],"storage")&&argc==6)return storage(argv[4],atoi(argv[5]),sec);fprintf(stderr,"unsupported fixed operation\n");return 2;}
