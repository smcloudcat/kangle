#!/usr/bin/env python3
"""Real-service disk cache clean and interrupted restart acceptance.

Drives the production binary end to end:

  1. write a cacheable object through the streaming disk writer,
  2. stop the service gracefully (shutdown_fiber),
  3. read the SQLite index directly: the clean marker must be set and every
     row must reference an existing file,
  4. restart with the origin still counting requests and verify a real disk hit,
  5. terminate only that fixture, restart, and require origin fallback without
     relabeling the interrupted index as clean. This does not simulate power loss.

Run: python test/disk_clean_restart_integration.py /path/to/kangle[.exe]
"""
import http.client
import os
import socket
import socketserver
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from email.utils import formatdate

from runtime_fixture import copy_server, stop_server

PAYLOAD = bytes((i * 37 + 11) & 0xFF for i in range(65536))
CACHE_DISK_VERSION = 5


class Origin(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(5)
        line = self.rfile.readline()
        if not line:
            return
        path = line.split()[1].decode()
        while True:
            header = self.rfile.readline()
            if header in (b'\r\n', b''):
                break
        with self.server.lock:
            self.server.counts[path] = self.server.counts.get(path, 0) + 1
            count = self.server.counts[path]
        if path == '/ready':
            body, extra = b'ok', 'Cache-Control: no-store\r\n'
        else:
            body, extra = PAYLOAD, 'Cache-Control: public, max-age=600\r\n'
        head = ('HTTP/1.1 200 OK\r\nDate: %s\r\nContent-Type: application/octet-stream\r\n'
                '%sContent-Length: %d\r\nX-Origin-Count: %d\r\nConnection: close\r\n\r\n'
                % (formatdate(usegmt=True), extra, len(body), count))
        self.wfile.write(head.encode() + body)


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def cache_files(cache_dir):
    """Cache layout is <base>/<f1&0x7f>/<f2&0x7f>/<f1>_<f2>."""
    found = []
    if not os.path.isdir(cache_dir):
        return found
    for first in os.listdir(cache_dir):
        level1 = os.path.join(cache_dir, first)
        if not os.path.isdir(level1):
            continue
        for second in os.listdir(level1):
            level2 = os.path.join(level1, second)
            if not os.path.isdir(level2):
                continue
            for name in os.listdir(level2):
                path = os.path.join(level2, name)
                if os.path.isfile(path) and '_' in name:
                    found.append(path)
    return found


def read_clean_marker(db_path):
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute('select clean from cache_index_state where id=1').fetchone()
        rows = conn.execute('select f1,f2 from cache').fetchall()
        return (row[0] if row else None), rows
    finally:
        conn.close()


def run(binary):
    with tempfile.TemporaryDirectory(prefix='kangle-disk-restart-') as root:
        return run_in(binary, root)


def run_in(binary, root):
    cache_dir = os.path.join(root, 'cache')
    proc, origin = None, None
    log = None
    failures, checks = [], 0

    def check(condition, label):
        nonlocal checks
        checks += 1
        print(('%s: ' % ('PASS' if condition else 'FAIL')) + label, flush=True)
        if not condition:
            failures.append(label)

    def start_service(installed, front, origin_port):
        config = '''<config><worker_thread>2</worker_thread><timeout rw='5' connect='2'/>
<listen ip='127.0.0.1' port='%d' type='http'/>
<cache default='1' memory='16M' disk='64M' max_cache_size='1K' disk_dir='%s'/>
<server name='origin' host='127.0.0.1' port='%d' proto='http' life_time='0'/>
<request action='allow'><table name='BEGIN'><chain action='continue'>
<mark module='flag' x_cache='1'/></chain></table></request><response action='allow'/>
<vh name='disk' doc_root='www' inherit='on'><host>localhost</host>
<map path='/' extend='server:origin' confirm_file='0' allow_method='*'/></vh></config>''' % (
            front, cache_dir.replace('\\', '/'), origin_port)
        with open(os.path.join(root, 'etc', 'config.xml'), 'w') as out:
            out.write(config)
        handle = open(os.path.join(root, 'console.log'), 'ab')
        return subprocess.Popen([installed, '-n', '-g'], stdout=handle, stderr=handle), handle

    def get(front, path):
        conn = http.client.HTTPConnection('127.0.0.1', front, timeout=8)
        try:
            conn.request('GET', path, headers={'Host': 'localhost', 'Connection': 'close'})
            response = conn.getresponse()
            return response.status, dict((k.lower(), v) for k, v in response.getheaders()), response.read()
        finally:
            conn.close()

    def wait_ready(front, proc):
        for _ in range(120):
            if proc.poll() is not None:
                raise AssertionError('service exited during startup')
            try:
                if get(front, '/ready')[0] == 200:
                    return
            except OSError:
                pass
            time.sleep(.05)
        raise AssertionError('service startup timed out')

    try:
        for folder in ('bin', 'etc', 'ext', 'var', 'tmp', 'www', 'log'):
            os.makedirs(os.path.join(root, folder))
        installed = copy_server(binary, os.path.join(root, 'bin'))
        # The cache tree is 128 x 128 hex directories; let the product create it.
        subprocess.run([installed, '-z', cache_dir], check=True, timeout=120)
        check(os.path.isdir(os.path.join(cache_dir, '0', '0')), 'cache directory tree was created')

        origin = Server(('127.0.0.1', 0), Origin)
        origin.lock, origin.counts = threading.Lock(), {}
        threading.Thread(target=origin.serve_forever, daemon=True).start()
        origin_port = origin.server_address[1]
        front = free_port()

        proc, log = start_service(installed, front, origin_port)
        wait_ready(front, proc)

        statuses = []
        for _ in range(3):
            status, headers, body = get(front, '/payload.bin')
            statuses.append((status, body == PAYLOAD))
        check(all(s == 200 and ok for s, ok in statuses), 'object served from origin before shutdown')

        files = []
        for _ in range(200):
            files = cache_files(cache_dir)
            if files:
                break
            time.sleep(.05)
        check(len(files) > 0, 'streaming writer published a cache file')

        db_path = os.path.join(cache_dir, 'index.sqt%d' % CACHE_DISK_VERSION)
        check(os.path.isfile(db_path), 'index database exists')
        dirty_marker, _ = read_clean_marker(db_path)
        check(dirty_marker == 0, 'index is dirty while the service runs (clean=%r)' % dirty_marker)

        # Graceful stop: shutdown_fiber drains producers, then closes cleanly.
        stop_server(proc, installed)
        log.close()
        proc, log = None, None
        # The batched index transaction is only committed by the terminal close.
        clean_marker, rows = read_clean_marker(db_path)
        check(clean_marker == 1, 'graceful shutdown published the clean marker (clean=%r)' % clean_marker)
        check(len(rows) > 0, 'terminal close committed the cached object row')

        missing = [row for row in rows
                   if not any(name == '%x_%x' % (row[0], row[1]) for name in
                              [os.path.basename(p) for p in cache_files(cache_dir)])]
        check(not missing, 'every index row still references an existing cache file')

        # Keep the origin up and count its hits: after restart the object must be
        # served from disk, so the origin count must not move.
        with origin.lock:
            origin_count_before = origin.counts.get('/payload.bin', 0)
        before = os.path.getsize(os.path.join(root, 'console.log'))

        proc, log = start_service(installed, front, origin_port)
        wait_ready(front, proc)
        status, headers, body = get(front, '/payload.bin')
        with origin.lock:
            origin_count_after = origin.counts.get('/payload.bin', 0)
        check(status == 200 and body == PAYLOAD,
              'restart serves the object with the correct bytes (status=%s)' % status)
        check(origin_count_after == origin_count_before,
              'restarted cache hit did not reach the origin (%d -> %d)'
              % (origin_count_before, origin_count_after))

        with open(os.path.join(root, 'console.log'), 'rb') as handle:
            handle.seek(before)
            restarted_log = handle.read().decode('utf-8', 'replace')
        check('dirty, legacy or marker unavailable' not in restarted_log,
              'restart accepted the index instead of disabling it as dirty')
        marker, saved_rows = read_clean_marker(db_path)
        check(marker == 0 and bool(saved_rows), 'the restarted fixture claimed the existing index')
        proc.kill()
        proc.wait(timeout=10)
        log.close()
        proc, log = None, None
        marker, interrupted_rows = read_clean_marker(db_path)
        check(marker == 0, 'interrupted service left the index dirty')

        proc, log = start_service(installed, front, origin_port)
        wait_ready(front, proc)
        status, headers, body = get(front, '/payload.bin')
        with origin.lock:
            count = origin.counts.get('/payload.bin', 0)
        check(status == 200 and body == PAYLOAD and count == origin_count_after + 1,
              'dirty restart refetched the correct object instead of trusting the old row')
        stop_server(proc, installed)
        proc = None
        marker, preserved = read_clean_marker(db_path)
        check(marker == 0 and sorted(preserved) == sorted(interrupted_rows),
              'a later graceful stop did not republish the abandoned index as clean')

        if failures:
            for name in ('var/server.log', 'console.log'):
                path = os.path.join(root, name)
                if not os.path.isfile(path):
                    continue
                with open(path, 'rb') as handle:
                    print('--- %s ---' % name)
                    print(handle.read().decode('utf-8', 'replace')[-4000:])
    finally:
        if origin is not None:
            origin.shutdown()
            origin.server_close()
        if proc is not None:
            try:
                stop_server(proc, os.path.join(root, 'bin', 'kangle.exe' if os.name == 'nt' else 'kangle'))
            except Exception:
                proc.kill()
                proc.wait(timeout=10)
        if log is not None:
            log.close()

    if failures:
        print('FAILURES: %d' % len(failures))
        for label in failures:
            print('  - ' + label)
        return 1
    print('PASS: disk clean restart acceptance (%d checks)' % checks)
    return 0


if __name__ == '__main__':
    sys.exit(run(sys.argv[1] if len(sys.argv) > 1 else 'kangle'))
