/* Linux-only fixture: exercise product queue/timeout code, never a replacement
 * timeout implementation. CHECK remains active in Release/NDEBUG builds. */
#define _GNU_SOURCE
#include <sys/socket.h>
#include <sys/syscall.h>
#include <sys/time.h>
#include <unistd.h>
#include <poll.h>
#include <time.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "kselectable.h"
#define CHECK(x) do { if (!(x)) { fprintf(stderr, "CHECK failed: %s:%d: %s\n", __FILE__, __LINE__, #x); exit(1); } } while (0)
#define TIMEOUT_MS 700
static kselector selector;
static kselectable a, b;
static int fa[2], fb[2], calls;
static long long arm, first, last;
static long long monotonic_ms(void)
{
    struct timespec ts;
    CHECK(clock_gettime(CLOCK_MONOTONIC, &ts) == 0);
    return (long long)ts.tv_sec * 1000 + ts.tv_nsec / 1000000;
}
/* The real manager broadcasts to selectors. This fixture has exactly one. */
void selector_manager_adjust_time(int64_t diff)
{
    kselector_adjust_time(&selector, diff);
}
/* No readiness is delivered in this fixture. READY below tests requeue only. */
kev_result selectable_read_event(kselectable *st) { (void)st; CHECK(0); return (kev_result)0; }
kev_result selectable_write_event(kselectable *st) { (void)st; CHECK(0); return (kev_result)0; }
static void check_order(void)
{
    kgl_list *p;
    int64_t previous = 0;
    klist_foreach(p, &selector.list[KGL_LIST_RW]) {
        kselectable *st = kgl_list_data(p, kselectable, base.queue);
        CHECK(st->active_msec >= previous);
        previous = st->active_msec;
    }
}
static kev_result timeout_callback(KOPAQUE data, void *arg, int got)
{
    (void)data; (void)arg;
    CHECK(got == ST_ERR_TIME_OUT);
    calls++;
    last = monotonic_ms();
    if (calls == 1) {
        first = last;
        /* A real user callback can take time then add another socket. Check
         * that refreshed socket timestamps preserve oldest-first ordering. */
        CHECK(poll(NULL, 0, 25) == 0);
        kselector_add_list(&selector, &b, KGL_LIST_RW);
        check_order();
    }
    return (kev_result)0;
}
static void init_socket(kselectable *st, int fd[2])
{
    CHECK(socketpair(AF_UNIX, SOCK_STREAM, 0, fd) == 0);
    memset(st, 0, sizeof(*st));
    st->fd = fd[0];
    st->base.selector = &selector;
    st->base.st_flags = STF_READ;
}
static int eof(int fd)
{
    struct pollfd p = { fd, POLLIN, 0 };
    int rc = poll(&p, 1, 0);
    CHECK(rc >= 0);
    if (rc) {
        char byte;
        CHECK(read(fd, &byte, 1) == 0);
        return 1;
    }
    return 0;
}
static void probe_hook(long long expected)
{
    struct timeval hooked, raw;
    CHECK(gettimeofday(&hooked, NULL) == 0);
    CHECK(syscall(SYS_gettimeofday, &raw, NULL) == 0);
    long long delta = ((long long)hooked.tv_sec - raw.tv_sec) * 1000000 + hooked.tv_usec - raw.tv_usec;
    CHECK(llabs(delta - expected) < 100000);
    printf("PROBE offset_us=%lld delta_us=%lld\n", expected, delta);
}
int main(int argc, char **argv)
{
    CHECK(argc == 3);
    const char *mode = argv[1];
    long long offset = atoll(argv[2]);
    int is_callback = !strcmp(mode, "callback"), is_tmo = !strcmp(mode, "tmo");
    CHECK(is_callback || is_tmo || !strcmp(mode, "rw") || !strcmp(mode, "ready"));
    setbuf(stdout, NULL);
    CHECK(pthread_key_create(&kgl_selector_key, NULL) == 0);
    CHECK(pthread_setspecific(kgl_selector_key, &selector) == 0);
    selector.thread_id = pthread_self();
    for (int i = 0; i < KGL_LIST_COUNT; i++) {
        klist_init(&selector.list[i]);
        selector.timeout[i] = TIMEOUT_MS;
    }
    klist_init(&selector.tick);
    init_socket(&a, fa);
    init_socket(&b, fb);
    probe_hook(0);
    kselector_update_time();
    arm = monotonic_ms();
    if (is_tmo) a.base.tmo = 1;
    if (is_callback) {
        a.base.st_flags |= STF_RTIME_OUT;
        a.e[OP_READ].result = timeout_callback;
    }
    if (!strcmp(mode, "ready")) {
#ifdef STF_ET
        a.base.st_flags |= STF_ET;
#endif
        kselector_add_list(&selector, &a, KGL_LIST_READY);
        kselector_check_timeout(&selector, 0);
        CHECK(selector.list[KGL_LIST_RW].next == &a.base.queue);
        CHECK(selector.count == 1);
    } else {
        kselector_add_list(&selector, &a, KGL_LIST_RW);
    }
    printf("ARM mode=%s mono=%lld timeout_ms=%d\n", mode, arm, TIMEOUT_MS);
    char go;
    CHECK(read(STDIN_FILENO, &go, 1) == 1 && go == 'G');
    probe_hook(offset);
    int reset = 0;
    long long reset_ms = 0, elapsed;
    for (;;) {
        kselector_update_time();
        kselector_check_timeout(&selector, 0);
        elapsed = monotonic_ms() - arm;
        if (is_tmo && !reset && a.base.tmo_left == 0) {
            reset = 1;
            reset_ms = elapsed;
            CHECK(!eof(fa[1]));
        }
        if (is_callback) {
            check_order();
            CHECK(!eof(fa[1]));
            if (calls >= 2) {
                CHECK(calls == 2);
                CHECK(first - arm >= TIMEOUT_MS - 60 && first - arm <= TIMEOUT_MS + 350);
                CHECK(last - first >= TIMEOUT_MS - 60 && last - first <= TIMEOUT_MS + 350);
                printf("CALLBACK first_ms=%lld gap_ms=%lld ordered=1\n", first - arm, last - first);
                break;
            }
        } else if (eof(fa[1])) {
            int periods = is_tmo ? 2 : 1;
            CHECK(selector.count == 0);
            CHECK(elapsed >= periods * TIMEOUT_MS - 60 && elapsed <= periods * TIMEOUT_MS + 450);
            if (is_tmo) CHECK(reset && reset_ms >= TIMEOUT_MS - 60 && reset_ms <= TIMEOUT_MS + 350);
            printf("EOF elapsed_ms=%lld reset_ms=%lld count=%d\n", elapsed, reset_ms, selector.count);
            break;
        }
        CHECK(elapsed < 4000);
        CHECK(poll(NULL, 0, 5) == 0);
    }
    close(fa[0]); close(fa[1]); close(fb[0]); close(fb[1]);
    CHECK(pthread_setspecific(kgl_selector_key, NULL) == 0);
    CHECK(pthread_key_delete(kgl_selector_key) == 0);
    return 0;
}
