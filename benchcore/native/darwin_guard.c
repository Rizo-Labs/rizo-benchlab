/* Keep a benchmark in its own process group. The pipe closes when the agent
 * exits, even on SIGKILL. Avoid signalling saved PIDs after a restart. */
#include <errno.h>
#include <limits.h>
#include <poll.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

static long number(const char *arg, long low, long high)
{
    char *end;
    errno = 0;
    long n = strtol(arg, &end, 10);
    if (errno || end == arg || *end || n < low || n > high)
        exit(125);
    return n;
}

static void limit(int resource, rlim_t value)
{
    struct rlimit bounds = {value, value};
    if (setrlimit(resource, &bounds) < 0) {
        perror("benchmark setrlimit");
        _exit(125);
    }
}

int main(int argc, char **argv)
{
    if (argc < 6 || getpid() != getpgrp() || argv[5][0] != '/')
        return 125;
    int pipe_fd = (int)number(argv[1], 3, INT_MAX);
    pid_t owner = (pid_t)number(argv[2], 2, INT_MAX);
    long cpu_seconds = number(argv[3], 1, 86400);
    long file_mb = number(argv[4], 1, 65536);
    struct stat buf;
    if (getppid() != owner || fstat(pipe_fd, &buf) < 0 || !S_ISFIFO(buf.st_mode))
        return 125;

    struct pollfd watcher = {pipe_fd, POLLIN, 0};
    if (poll(&watcher, 1, 0) != 0)
        return 125;
    pid_t child = fork();
    if (child < 0)
        return 125;
    if (child == 0) {
        close(pipe_fd);
        limit(RLIMIT_CORE, 0);
        limit(RLIMIT_CPU, (rlim_t)cpu_seconds);
        limit(RLIMIT_FSIZE, (rlim_t)file_mb * 1048576);
        if (getpriority(PRIO_PROCESS, 0) < 5)
            (void)setpriority(PRIO_PROCESS, 0, 5);
        execv(argv[5], argv + 5);
        perror("benchmark exec");
        _exit(126);
    }

    for (;;) {
        int status;
        pid_t result = waitpid(child, &status, WNOHANG);
        if (result == child)
            return WIFEXITED(status) ? WEXITSTATUS(status) : 128 + WTERMSIG(status);
        if (result < 0 && errno != EINTR)
            break;
        int ready = poll(&watcher, 1, 100);
        if (ready > 0 || (ready < 0 && errno != EINTR))
            break;
    }

    /* Includes this supervisor and all descendants that kept the benchmark group. */
    kill(0, SIGKILL);
    return 125;
}
