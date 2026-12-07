#!/usr/bin/env python3
"""Compile actual rotation/name/no-replace bodies without optional submodules.
Run on Windows and POSIX: python test/log_rotate_regression.py [C++ compiler].
"""
from pathlib import Path
import os
import subprocess
import sys
import tempfile

root = Path(__file__).resolve().parents[1]
source = (root / 'src/KLogElement.cpp').read_text(encoding='utf-8')

def body(start, end):
    return source[source.index(start):source.index(end, source.index(start))]

names = body('std::string klog_rotation_name(', '\nKLogElement::KLogElement()')
matcher = body('bool klog_is_rotated_name(', '\n// linkat never')
move = body('int klog_renameat_noreplace(', '\nstatic bool split_dir_base(')
rotate = body('void KLogElement::rotateLog()', '\nvoid KLogElement::setPath(')
harness = r'''
#include <cassert>
#include <cerrno>
#include <cctype>
#include <cstdio>
#include <cstring>
#include <ctime>
#include <string>
#include <vector>
#ifndef _WIN32
#include <fcntl.h>
#include <unistd.h>
#include <sys/stat.h>
#ifdef __linux__
#include <sys/syscall.h>
#endif
#else
#define localtime_r(t, out) (*(out) = *localtime(t))
#endif
#define CTIME_R(t, out, size) snprintf(out, size, "%.24s", ctime(t))
NAMES
MATCHER
#ifndef _WIN32
MOVE
#endif
struct File {
    FILE* f = NULL;
    bool opened() { return f != NULL; }
};
class KLogElement {
public:
    std::string path;
    File fp;
#ifndef _WIN32
    unsigned uid = 0, gid = 0;
    int rename_site_log(const char* to) {
        return klog_renameat_noreplace(AT_FDCWD, path.c_str(), AT_FDCWD, to);
    }
#endif
    void close() { if (fp.f) fclose(fp.f); fp.f = NULL; }
    void open() { fp.f = fopen(path.c_str(), "ab"); assert(fp.f); }
    void rotateLog();
};
struct Logger { void log(const char*, ...) {} } errorLogger;
std::string read_file(const std::string& name) {
    FILE* f = fopen(name.c_str(), "rb"); assert(f);
    std::string result;
    char buffer[128]; size_t n;
    while ((n = fread(buffer, 1, sizeof(buffer), f))) result.append(buffer, n);
    fclose(f); return result;
}
struct Handler {
    std::vector<std::string> names;
    std::vector<std::string> contents;
    void handle(KLogElement*, const char* name) {
        names.push_back(name); contents.push_back(read_file(name));
    }
} logHandle;
time_t fixed_time(time_t*) { return 1700000000; }
#define time fixed_time
ROTATE
#undef time
int main() {
    struct tm tm;
    time_t now = fixed_time(NULL);
    localtime_r(&now, &tm);
    assert(klog_rotation_name("parent.with.dot/access", tm, 0).find("parent.with.dot/access") == 0);
    assert(klog_is_rotated_name("access1114_221320.log", "access", "log"));
    assert(klog_is_rotated_name("access1114_221320_42.log", "access", "log"));
    assert(klog_is_rotated_name("access1114_221320_1", "access", ""));
    for (const char* bad : {"access1114_221320_.log", "access1114_221320_0.log", "access1114_221320_1x.log", "access1114_221320_1.log.bak"})
        assert(!klog_is_rotated_name(bad, "access", "log"));
    KLogElement logger;
    logger.path = "access.log";
    const std::string existing = klog_rotation_name(logger.path.c_str(), tm, 0);
    FILE* sentinel = fopen(existing.c_str(), "wb"); assert(sentinel);
    fputs("must survive restart", sentinel); fclose(sentinel);
    for (int i = 0; i < 50; ++i) {
        // New instance each time simulates process-local counter reset/restart.
        KLogElement restarted;
        restarted.path = logger.path;
        restarted.open();
        std::string payload = "rotation " + std::to_string(i);
        fputs(payload.c_str(), restarted.fp.f);
        restarted.rotateLog();
        restarted.close();
        assert(logHandle.names.size() == (size_t)i + 1);
        assert(logHandle.contents.back() == payload);
        assert(logHandle.names.back() == klog_rotation_name(logger.path.c_str(), tm, i + 1));
        assert(read_file(existing) == "must survive restart");
        assert(read_file(logger.path).empty());
    }
    // Non-collision failures must not dispatch a stale/guessed archive name.
    KLogElement failed;
    failed.path = "removed.log";
    failed.open();
    failed.close();
    assert(remove(failed.path.c_str()) == 0);
    // Keep a handle open on another file so rotateLog attempts the missing path.
    failed.fp.f = fopen("unrelated", "ab"); assert(failed.fp.f);
    const size_t handled = logHandle.names.size();
    failed.rotateLog();
    assert(logHandle.names.size() == handled);
    failed.close();
#ifndef _WIN32
    // Existing symlinks must not be followed or replaced by no-replace moves.
    assert(symlink("missing-target", "occupied") == 0);
    assert(klog_renameat_noreplace(AT_FDCWD, logger.path.c_str(), AT_FDCWD, "occupied") == -1);
    assert(errno == EEXIST);
    struct stat st; assert(lstat("occupied", &st) == 0 && S_ISLNK(st.st_mode));
#endif
    puts("Real rotateLog: 50 same-second restart collisions, retained contents and handler names passed");
}
'''
for key, value in [('NAMES', names), ('MATCHER', matcher), ('MOVE', move), ('ROTATE', rotate)]:
    harness = harness.replace(key, value)
with tempfile.TemporaryDirectory(prefix='kangle-rotate-') as directory:
    cpp = Path(directory) / 'rotate.cpp'
    exe = Path(directory) / ('rotate.exe' if os.name == 'nt' else 'rotate')
    cpp.write_text(harness, encoding='utf-8')
    subprocess.run([sys.argv[1] if len(sys.argv) > 1 else 'g++', '-std=c++17',
                    '-Wall', '-Wextra', '-Werror', str(cpp), '-o', str(exe)], check=True)
    subprocess.run([str(exe)], cwd=directory, check=True)
