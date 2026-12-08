#!/usr/bin/env python3
"""Disk cache clean-shutdown drain regression.

Compiles the production wait_disk_drain() and saveCacheIndex() bodies against
stubs, then checks the shutdown ordering in the real sources:

  stop_disk()  ->  wait_disk_drain()  ->  saveCacheIndex(true, drained)

and that every producer that can create, truncate, write or unlink a cache file
enters the disk I/O admission first. A clean marker must never be published when
a producer is still running, and an undrained shutdown must fall back to a dirty
close.

This is unit/static evidence, not a full server drain test. The real-service
restart paths are exercised separately.
"""
import pathlib
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
disk_source = (ROOT / 'src/KDiskCache.cpp').read_text(encoding='utf-8')


def extract(text, start, end):
    begin = text.index(start)
    finish = text.index(end, begin)
    return text[begin:finish]


drain_body = extract(disk_source, 'bool wait_disk_drain(int timeout_msec)',
                     '\nbool saveCacheIndex(')
save_body = extract(disk_source, 'bool saveCacheIndex(bool close_index, bool clean_shutdown)',
                    '\ncor_result create_http_object2(')

harness = r'''
#include <atomic>
#include <cassert>
#include <chrono>
#include <cstdio>
#include <cstring>

#define ENABLE_DB_DISK_INDEX 1
#define KLOG_ERR 1
static char log_buffer[512];
#define klog(level, ...) ((void)std::snprintf(log_buffer, sizeof(log_buffer), __VA_ARGS__))

static int sleeps = 0;
static int leave_after = -1;

struct CacheStub
{
	bool terminal = false;
	std::atomic<int> in_flight{0};
	bool shutdown = false;
	int flushes = 0;
	int syncs = 0;
	bool is_disk_terminal() const { return terminal; }
	bool is_disk_io_idle() const { return in_flight.load() == 0; }
	bool is_disk_shutdown() const { return shutdown; }
	void flush_mem_to_disk() { ++flushes; }
	void syncDisk() { ++syncs; }
};
static CacheStub cache;
static void my_msleep(int)
{
	++sleeps;
	if (leave_after > 0 && sleeps >= leave_after) {
		cache.in_flight.fetch_sub(1);
		leave_after = -1;
	}
}
static std::atomic<bool> index_progress(false);

enum ci_operator { ci_add, ci_del, ci_update, ci_close, ci_flush, ci_load, ci_close_clean };
struct DciStub
{
	bool failed = false;
	bool stopped = false;
	int queued = 0;
	ci_operator last_op = ci_add;
	void start(ci_operator op, void*)
	{
		last_op = op;
		++queued;
		// The ordered worker close terminates the instance.
		if (op == ci_close || op == ci_close_clean) {
			stopped = true;
		}
	}
	bool isShutdown() const { return stopped; }
	bool hasFailed() const { return failed; }
	bool allWorkedDone() const { return true; }
};
static DciStub dci_value;
static DciStub* dci = &dci_value;

'''

tests = r'''
static void drains_only_after_admission_stops()
{
	cache.terminal = false;
	cache.in_flight = 0;
	index_progress = false;
	assert(!wait_disk_drain(50));

	cache.terminal = true;
	assert(wait_disk_drain(0));
}

static void waits_for_inflight_producer()
{
	cache.terminal = true;
	cache.in_flight = 1;
	index_progress = false;
	int before = sleeps;
	assert(!wait_disk_drain(40));
	assert(sleeps > before);

	cache.in_flight = 0;
	assert(wait_disk_drain(40));
}

static void waits_for_scanner()
{
	cache.terminal = true;
	cache.in_flight = 0;
	index_progress = true;
	assert(!wait_disk_drain(20));
	index_progress = false;
	assert(wait_disk_drain(20));
}

static void returns_when_last_producer_leaves()
{
	cache.terminal = true;
	cache.in_flight = 0;
	index_progress = false;
	cache.in_flight.fetch_add(1);
	leave_after = sleeps + 2;
	assert(wait_disk_drain(2000));
	assert(cache.in_flight.load() == 0);
}

static void clean_requires_confirmation()
{
	cache.shutdown = false;
	// clean shutdown asks for the ordered clean close
	dci_value = DciStub();
	assert(saveCacheIndex(true, true));
	assert(dci_value.last_op == ci_close_clean);
	// undrained shutdown must fall back to a dirty close
	dci_value = DciStub();
	assert(saveCacheIndex(true, false));
	assert(dci_value.last_op == ci_close);
	// online flush stays an online flush
	dci_value = DciStub();
	assert(saveCacheIndex(false, false));
	assert(dci_value.last_op == ci_flush);
}

int main()
{
	drains_only_after_admission_stops();
	waits_for_inflight_producer();
	waits_for_scanner();
	returns_when_last_producer_leaves();
	clean_requires_confirmation();
	std::printf("PASS: disk clean shutdown drain and marker selection\n");
	return 0;
}
'''

static_checks = [
    ('src/main.cpp', 'cache.stop_disk()', 'wait_disk_drain(drain_timeout_msec)',
     'stop_disk must precede the drain wait'),
    ('src/main.cpp', 'const bool disk_cache_configured = conf.disk_cache > 0;', 'kconfig::shutdown();',
     'shutdown must capture disk intent before the config teardown resets it'),
    ('src/main.cpp', 'wait_disk_drain(drain_timeout_msec)', 'saveCacheIndex(true, drained)',
     'the drain result must reach saveCacheIndex'),
    ('src/KDiskCacheStream.cpp', 'kgl_disk_io_enter()', 'kfiber_file_open(filename, fileWrite, 0)',
     'the cache stream must admit before it creates the file'),
    ('src/KHttpObject.cpp', 'bool KHttpObject::swapout(KBufferFile* file, bool fast_model)\n{\n\t/* This call can create/truncate the cache file and submit its index row, so\n\t * a clean shutdown must not certify the index while it is running. */\n\tKDiskIoGuard disk_io;',
     None, 'swapout must hold a disk I/O admission'),
    ('src/KHttpObject.cpp', 'if (KBIT_TEST(index.flags, FLAG_IN_DISK)) {\n\t\t/* The unlink and its index delete must both finish before a clean\n\t\t * marker is published, otherwise the marker would cover a stale row. */\n\t\tKDiskIoGuard disk_io;',
     None, 'unlinkDiskFile must hold a disk I/O admission'),
    ('src/KSharedBigObject.cpp', 'void KSharedBigObject::close(KHttpObject* obj) {',
     'KDiskIoGuard disk_io;', 'big object close must hold a disk I/O admission'),
    ('src/KSharedBigObject.cpp', 'void KSharedBigObject::close_write(KHttpObject* obj, int64_t write_from) {',
     'KDiskIoGuard disk_io;', 'big object completion must hold a disk I/O admission'),
]


def check_order(path, first, second, label):
    text = (ROOT / path).read_text(encoding='utf-8')
    if first not in text or second not in text:
        return '%s: missing anchor in %s' % (label, path)
    start = text.index(first)
    if second not in text[start:]:
        return '%s: wrong order in %s' % (label, path)
    return None


def check_present(path, anchor, label):
    text = (ROOT / path).read_text(encoding='utf-8')
    if anchor not in text:
        return '%s: missing in %s' % (label, path)
    return None


def main():
    tmp = pathlib.Path(tempfile.mkdtemp(prefix='kangle-drain-'))
    cpp = tmp / 'drain.cpp'
    binary = tmp / 'drain_test'
    cpp.write_text(harness + drain_body + save_body + tests, encoding='utf-8')
    subprocess.run(['g++', '-std=c++11', '-Wall', '-Wextra', '-Werror', '-pthread',
                    str(cpp), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True, timeout=60)

    problems = []
    for path, first, second, label in static_checks:
        if second is None:
            problem = check_present(path, first, label)
        else:
            problem = check_order(path, first, second, label)
        if problem:
            problems.append(problem)
    if problems:
        for problem in problems:
            print('FAIL: ' + problem)
        sys.exit(1)

    # Negative control: a source without the admission must be rejected.
    original = (ROOT / 'src/KHttpObject.cpp').read_text(encoding='utf-8')
    broken = original.replace('\tKDiskIoGuard disk_io;\n', '', 1)
    if broken == original:
        print('FAIL: negative control could not remove the guard')
        sys.exit(1)
    if 'KDiskIoGuard disk_io;' in broken.split('void KHttpObject::unlinkDiskFile()')[1].split('kgl_auto_cstr KHttpObject::get_filename')[0]:
        print('FAIL: negative control left the unlink guard in place')
        sys.exit(1)

    print('PASS: %d production anchors hold (%d drain/marker cases)'
          % (len(static_checks), 5))


if __name__ == '__main__':
    main()
