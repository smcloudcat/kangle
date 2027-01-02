/* Linked only by test/settings_faults. Exercise the actual service's file
 * transitions without exposing a fault switch in the production executable. */
#include <errno.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

int __real_rename(const char *, const char *);
int __real_unlink(const char *);

static int ends_with(const char *path, const char *suffix) {
    size_t n = strlen(path), m = strlen(suffix);
    return n >= m && !memcmp(path + n - m, suffix, m);
}

int __wrap_rename(const char *from, const char *to) {
    static unsigned replaces;
    const char *fault = getenv("KANGLE_TEST_SETTINGS_FAULT");
    if (!fault || !ends_with(from, ".xml.tmp") ||
        !(ends_with(to, "/etc/config.xml") || ends_with(to, "/ext/io.xml"))) {
        return __real_rename(from, to);
    }
    ++replaces;
    if (!strcmp(fault, "replace")) {
        errno = EIO;
        return -1;
    }
    if (replaces >= 2 && !strcmp(fault, "undo")) {
        errno = EIO;
        return -1;
    }
    int result = __real_rename(from, to);
    if (result == 0 && replaces == 1 && !strcmp(fault, "first")) _exit(81);
    if (result == 0 && replaces == 2 && !strcmp(fault, "last")) _exit(82);
    return result;
}

int __wrap_unlink(const char *path) {
    static int failed;
    const char *fault = getenv("KANGLE_TEST_SETTINGS_FAULT");
    if (fault && !strcmp(fault, "commit") && ends_with(path, "/etc/config.xml.settings-txn") && !failed) {
        failed = 1;
        errno = EIO;
        return -1;
    }
    return __real_unlink(path);
}
