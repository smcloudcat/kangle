#!/usr/bin/env python3
"""`<per_queue>` bounds the queue, but the "wait in queue" timeout is not one.

Run: python3 test/queue_budget_regression.py /path/to/kangle

docs/limits.md described the upstream request queue as "reaching max_queue
answers 503 at once; waiting longer than <timeout rw> answers 503".  Both
statements are true, but the second hides the part that matters: the wait
itself has no deadline.

kfiber_mutex_try_lock() returns -1 immediately when count >= max_queue, so a
request arriving at a full queue is refused at once.  Otherwise it increments
count and *then* parks the fiber until a worker slot frees up, without any
timeout.  HttpFiber.cpp measures the elapsed time only after that wait and
answers 503 "Wait in queue time out." if it exceeded `timeout rw`.  So with
max_queue larger than max_worker, a request can block for as long as the
occupant runs and only then be told it "timed out".

The test drives a slow origin through a proxy vhost so the first request holds
the single worker for a fixed time:

  * A starts a request whose body the origin trickles for HOLD seconds;
  * B arrives 0.3 s later, fits in the queue (max_queue=2) and must answer 503
    "Wait in queue time out." after roughly HOLD seconds - not at `rw`;
  * C arrives while A and B occupy both queue slots and must be refused at
    once with "Server is busy." (that one really is immediate);
  * A itself must still be a 200.

Negative control: raise max_queue to 3 and C is no longer "Server is busy." but
waits like B did; lower it to 1 and B is refused at once instead of waiting.
"""
import http.client
import http.server
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from runtime_fixture import copy_server, stop_server

HOLD = 12           # seconds the origin keeps the worker busy (1 byte per second)
RW = 5              # <timeout rw>; kangle raises anything below 5 to 5
SETTLE = 0.3        # gap between A and B, so B is queued while A runs


class SlowOrigin(http.server.BaseHTTPRequestHandler):
    """Answers one byte per second, so the request holds the worker longer than
    `timeout rw` while never leaving the socket idle for that long (which would
    make the proxy answer 504 instead of keeping the slot occupied)."""

    def do_GET(self):
        self.send_response(200)
        self.send_header('Content-Length', str(HOLD))
        self.end_headers()
        for _ in range(HOLD):
            self.wfile.write(b'x')
            self.wfile.flush()
            time.sleep(1.0)

    def log_message(self, *args):
        pass


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def build_config(port, origin_port, max_queue):
    cfg = "<config><worker_thread>8</worker_thread>"
    cfg += "<timeout rw='%d' connect='2'/>" % RW
    cfg += "<listen ip='127.0.0.1' port='%d' type='http'/>" % port
    cfg += "<request action='vhs'><table name='BEGIN'><chain action='continue'>"
    cfg += "<acl module='host' split='|' v='slow.test'/>"
    cfg += "<mark module='queue' max_worker='1' max_queue='%d'/>" % max_queue
    cfg += "<mark host='127.0.0.2' module='host' port='%d' proxy='1'/>" % origin_port
    cfg += "</chain></table></request><response action='allow'/>"
    cfg += "<cache default='0' memory='0' disk='0'/>"
    cfg += "<vhs><mime_type ext='*' type='text/plain'/></vhs>"
    cfg += "<vh name='slow' doc_root='www' inherit='on'><host>slow.test</host></vh>"
    # A vhost that is never proxied, used only to wait for the table to be
    # published: a 400 from a not-yet-loaded table must not count as ready.
    cfg += "<vh name='ready' doc_root='www2' inherit='on'><host>ready.test</host></vh>"
    cfg += "</config>"
    return cfg


class Instance:
    def __init__(self, binary, max_queue):
        self.root = tempfile.mkdtemp(prefix='kangle-queue-')
        for name in ('etc', 'ext', 'bin', 'var', 'tmp', 'log', 'www', 'www2'):
            os.makedirs(self.root + '/' + name)
        with open(self.root + '/www/index.html', 'w') as f:
            f.write('ok')
        with open(self.root + '/www2/ok.txt', 'w') as f:
            f.write('ready')
        self.origin = http.server.ThreadingHTTPServer(('127.0.0.2', 0), SlowOrigin)
        self.origin.daemon_threads = True
        threading.Thread(target=self.origin.serve_forever, daemon=True).start()
        self.port = free_port()
        cfg = build_config(self.port, self.origin.server_port, max_queue)
        with open(self.root + '/etc/config.xml', 'w') as f:
            f.write(cfg)
        self.executable = copy_server(binary, self.root + '/bin')
        self.log = open(self.root + '/console.log', 'wb')
        self.proc = subprocess.Popen([self.executable, '-n', '-g'],
                                     stdout=self.log, stderr=self.log)

    def tail(self):
        try:
            with open(self.root + '/console.log', 'rb') as f:
                return f.read()[-1500:].decode('utf-8', 'replace')
        except OSError:
            return ''

    def request(self, results, key):
        begin = time.monotonic()
        status, body = None, b''
        try:
            conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=60)
            conn.request('GET', '/index.html', headers={'Host': 'slow.test'})
            response = conn.getresponse()
            body = response.read()
            status = response.status
            conn.close()
        except Exception as error:
            # Recorded, not swallowed: a thread that died on a non-OSError (a
            # malformed status line, say) used to leave `results` without the
            # key and show up only as a KeyError far from the real cause.
            body = repr(error).encode()
        results[key] = (status, body, time.monotonic() - begin)

    def wait_ready(self):
        deadline = time.monotonic() + 15
        while True:
            if self.proc.poll() is not None:
                raise AssertionError('server exited before readiness: %s' % self.tail())
            try:
                conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=1)
                conn.request('GET', '/ok.txt', headers={'Host': 'ready.test'})
                response = conn.getresponse()
                body = response.read()
                status = response.status
                conn.close()
                if status == 200 and body == b'ready':
                    return
            except OSError:
                pass
            if time.monotonic() >= deadline:
                raise AssertionError('listener did not become ready: %s' % self.tail())
            time.sleep(.05)

    def close(self):
        stop_server(self.proc, self.executable)
        try:
            self.log.close()
        except OSError:
            pass
        self.origin.shutdown()
        shutil.rmtree(self.root, ignore_errors=True)


def run_queue(binary, checks):
    instance = Instance(binary, 2)
    try:
        instance.wait_ready()
        results = {}
        threads = []
        first = threading.Thread(target=instance.request, args=(results, 'A'))
        first.start()
        time.sleep(SETTLE)
        second = threading.Thread(target=instance.request, args=(results, 'B'))
        second.start()
        time.sleep(SETTLE)
        third = threading.Thread(target=instance.request, args=(results, 'C'))
        third.start()
        for thread in (first, second, third):
            thread.join(120)

        status_a, body_a, elapsed_a = results['A']
        status_b, body_b, elapsed_b = results['B']
        status_c, body_c, elapsed_c = results['C']

        checks.append('A served after %.2fs with %s' % (elapsed_a, status_a))
        assert status_a == 200 and body_a == b'x' * HOLD, \
            'the request that owns the worker must succeed: %s %r' % (status_a, body_a[:200])

        checks.append('B 503 "wait in queue" after %.2fs' % elapsed_b)
        assert status_b == 503, 'the queued request must be refused, got %s %r' \
            % (status_b, body_b[:200])
        assert b'Wait in queue time out' in body_b, \
            'expected the queue-timeout refusal, got %r' % body_b[:200]
        # The point of the test: the refusal is decided after the wait, so it
        # cannot arrive at rw.  Anything near RW would mean a real deadline.
        assert elapsed_b > RW + 1.5, \
            ('the queued request was refused after %.2fs, i.e. it was cut off at ' \
             'timeout rw=%d - that is not what the code does' % (elapsed_b, RW))
        assert elapsed_b > 2 * RW - 1.0, \
            ('the queued request was refused after %.2fs; a real deadline at rw=%d ' \
             'would have cut it at %ds, and the origin holds the worker for %ds'
             % (elapsed_b, RW, RW, HOLD))

        checks.append('C 503 "Server is busy." after %.2fs' % elapsed_c)
        assert status_c == 503 and b'Server is busy' in body_c, \
            'a full queue must be refused immediately, got %s %r' % (status_c, body_c[:200])
        assert elapsed_c < 1.0, \
            'the full-queue refusal took %.2fs - max_queue is compared before waiting' % elapsed_c
        assert instance.proc.poll() is None, 'the process is still running'
    finally:
        instance.close()


def run_wide_queue(binary, checks):
    """max_queue=3 leaves room for C, so C waits too instead of being refused."""
    instance = Instance(binary, 3)
    try:
        instance.wait_ready()
        results = {}
        threads = []
        for index, key in enumerate(('A', 'B', 'C')):
            thread = threading.Thread(target=instance.request, args=(results, key))
            thread.start()
            threads.append(thread)
            time.sleep(SETTLE)
        for thread in threads:
            thread.join(120)
        status_c, body_c, elapsed_c = results['C']
        checks.append('max_queue=3: C 503 "wait in queue" after %.2fs' % elapsed_c)
        assert status_c == 503, 'C should still be refused, got %s %r' % (status_c, body_c[:200])
        assert b'Wait in queue time out' in body_c, \
            'with room in the queue C must wait and then time out, got %r' % body_c[:200]
        assert elapsed_c > RW + 1.5, \
            'C was refused after %.2fs - it was not queued' % elapsed_c
    finally:
        instance.close()


def main():
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    binary = os.path.abspath(sys.argv[1])
    checks = []
    run_queue(binary, checks)
    run_wide_queue(binary, checks)
    print('queue budget regression: PASS (%d checks)' % len(checks))
    for line in checks:
        print('  ' + line)
    return 0


if __name__ == '__main__':
    sys.exit(main())
