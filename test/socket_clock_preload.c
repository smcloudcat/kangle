/* Loaded only into the fixture child, never the controller or host server. */
#define _GNU_SOURCE
#include <sys/time.h>
#include <sys/syscall.h>
#include <unistd.h>
#include <stdlib.h>
#include <stdint.h>
#include <fcntl.h>
#include <stdio.h>
static int control_fd = -1;
static unsigned long calls;
static int64_t previous;
__attribute__((constructor)) static void setup(void)
{
    const char *path = getenv("KANGLE_CLOCK_CONTROL");
    if (!path || (control_fd = open(path, O_RDONLY)) < 0) _exit(91);
}
__attribute__((destructor)) static void summary(void)
{
    fprintf(stderr, "HOOK_CALLS=%lu\n", calls);
    if (control_fd >= 0) close(control_fd);
}
int gettimeofday(struct timeval *tv, void *tz)
{
    int64_t offset;
    calls++;
    if (pread(control_fd, &offset, sizeof(offset), 0) != sizeof(offset)) _exit(92);
    int rc = syscall(SYS_gettimeofday, tv, tz);
    if (!rc && tv) {
        int64_t us = (int64_t)tv->tv_sec * 1000000 + tv->tv_usec + offset;
        tv->tv_sec = us / 1000000;
        tv->tv_usec = us % 1000000;
        if (offset != previous) {
            fprintf(stderr, "APPLIED offset_us=%lld\n", (long long)offset);
            previous = offset;
        }
    }
    return rc;
}
