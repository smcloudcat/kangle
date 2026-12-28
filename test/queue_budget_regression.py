#!/usr/bin/env python3
"""Legacy queue policy when the optional timeout@queue deadline is absent.

Run: python3 test/queue_budget_regression.py /path/to/kangle

docs/limits.md described the upstream request queue as "reaching max_queue
answers 503 at once; waiting longer than <timeout rw> answers 503".  Both
statements are true, but the second hides the part that matters: the wait
itself has no deadline in this mode. See queue_wait_regression.py for opt-in waits.

KRequestQueue::start() returns Busy immediately at a nonzero max_queue, so a
request arriving at a full queue is refused at once.  Otherwise it increments
count and *then* parks the fiber until a worker slot frees up, without any
timeout.  HttpFiber.cpp measures the elapsed time only after that wait and
answers 503 "Wait in queue time out." if it exceeded `timeout rw`.  So with
max_queue larger than max_worker, a request can block for as long as the
occupant runs and only then be told it "timed out".

The test drives a slow origin through a proxy vhost so the first request holds
the single worker for a fixed time:

  * A starts a request whose body the origin trickles for HOLD seconds;
  * after the origin confirms A owns the worker, B and C race for the queue;
  * with max_queue=2, exactly one waits and answers 503 "Wait in queue time
    out." after roughly HOLD seconds, not at `rw`; the other is refused at
    once with "Server is busy.";
  * A itself must still be a 200.

B/C identities intentionally do not matter: separate selectors can schedule
requests in either order. Thread creation order and a fixed sleep are not a
server-side enqueue acknowledgement.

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

if sys.flags.optimize:
    raise SystemExit('queue regression requires Python assertions')

HOLD = 12           # seconds the origin keeps the worker busy (1 byte per second)
RW = 5              # <timeout rw>; kangle raises anything below 5 to 5


class SlowOrigin(http.server.BaseHTTPRequestHandler):
    """Answers one byte per second, so the request holds the worker longer than
    `timeout rw` while never leaving the socket idle for that long (which would
    make the proxy answer 504 instead of keeping the slot occupied)."""

    def do_GET(self):
        self.server.record('origin accepted request')
        self.server.started.set()
        self.send_response(200)
        self.send_header('Content-Length', str(HOLD))
        self.end_headers()
        for index in range(HOLD):
            try:
                self.wfile.write(b'x')
                self.wfile.flush()
            except OSError as error:
                self.server.record('origin write failed: %r' % error)
                return
            self.server.record('origin sent %d/%d' % (index + 1, HOLD))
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
        self.begin = time.monotonic()
        self.timeline = []
        self.record('max_queue=%d rw=%d' % (max_queue, RW))
        self.root = tempfile.mkdtemp(prefix='kangle-queue-')
        for name in ('etc', 'ext', 'bin', 'var', 'tmp', 'log', 'www', 'www2'):
            os.makedirs(self.root + '/' + name)
        with open(self.root + '/www/index.html', 'w') as f:
            f.write('ok')
        with open(self.root + '/www2/ok.txt', 'w') as f:
            f.write('ready')
        self.origin = http.server.ThreadingHTTPServer(('127.0.0.2', 0), SlowOrigin)
        self.origin.daemon_threads = True
        self.origin.started = threading.Event()
        self.origin.record = self.record
        threading.Thread(target=self.origin.serve_forever, daemon=True).start()
        self.port = free_port()
        cfg = build_config(self.port, self.origin.server_port, max_queue)
        with open(self.root + '/etc/config.xml', 'w') as f:
            f.write(cfg)
        self.executable = copy_server(binary, self.root + '/bin')
        self.log = open(self.root + '/console.log', 'wb')
        self.proc = subprocess.Popen([self.executable, '-n', '-g'],
                                     stdout=self.log, stderr=self.log)

    def record(self, message):
        self.timeline.append('%.3fs %s' % (time.monotonic() - self.begin, message))

    def tail(self):
        try:
            with open(self.root + '/console.log', 'rb') as f:
                return f.read()[-1500:].decode('utf-8', 'replace')
        except OSError:
            return ''

    def request(self, results, key):
        begin = time.monotonic()
        wall_begin = time.time()
        status, body = None, b''
        conn = None
        try:
            self.record('%s start' % key)
            conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=60)
            conn.request('GET', '/index.html', headers={'Host': 'slow.test'})
            response = conn.getresponse()
            status = response.status
            self.record('%s status=%d expected=%s' % (key, status, response.length))
            body = response.read()
            self.record('%s received=%d' % (key, len(body)))
        except Exception as error:
            self.record('%s error=%r partial=%d' %
                        (key, error, len(getattr(error, 'partial', b''))))
            # Recorded, not swallowed: a thread that died on a non-OSError (a
            # malformed status line, say) used to leave `results` without the
            # key and show up only as a KeyError far from the real cause.
            body = ('%r; monotonic=%.2fs realtime=%.2fs' %
                    (error, time.monotonic() - begin,
                     time.time() - wall_begin)).encode()
        finally:
            if conn is not None:
                conn.close()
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
        if sys.exc_info()[0] is not None:
            # CTest retains this transcript even after the temporary installation is gone.
            print('Queue timeline (monotonic):', *self.timeline,
                  'Server exit: %r' % self.proc.poll(), self.tail(), sep='\n', file=sys.stderr)
        stop_server(self.proc, self.executable)
        try:
            self.log.close()
        except OSError:
            pass
        self.origin.shutdown()
        self.origin.server_close()
        shutil.rmtree(self.root, ignore_errors=True)


def start_requests(instance, results):
    """Confirm the worker owner at the origin, then release both contenders."""
    first = threading.Thread(target=instance.request, args=(results, 'A'), daemon=True)
    first.start()
    assert instance.origin.started.wait(10), \
        'A never reached the origin: %r; %s' % (results, instance.tail())
    gate = threading.Barrier(3)

    def contender(key):
        gate.wait(timeout=10)
        instance.request(results, key)

    contenders = [threading.Thread(target=contender, args=(key,), daemon=True)
                  for key in ('B', 'C')]
    for thread in contenders:
        thread.start()
    gate.wait(timeout=10)
    deadline = time.monotonic() + 65
    for thread in [first] + contenders:
        thread.join(max(0, deadline - time.monotonic()))
    assert all(not thread.is_alive() for thread in [first] + contenders), \
        'requests failed to finish: %r; %s' % (results, instance.tail())
    assert set(results) == {'A', 'B', 'C'}, 'missing request results: %r' % results


def run_queue(binary, checks):
    instance = Instance(binary, 2)
    try:
        instance.wait_ready()
        results = {}
        start_requests(instance, results)
        status_a, body_a, elapsed_a = results['A']
        # The enqueue order of B and C is unspecified across selectors. Pin
        # the multiset of outcomes, rather than assuming Python's start order.
        waiting = [result for key, result in results.items()
                   if key != 'A' and b'Wait in queue time out' in result[1]]
        busy = [result for key, result in results.items()
                if key != 'A' and b'Server is busy' in result[1]]
        assert len(waiting) == len(busy) == 1, \
            'expected one queued and one full-queue refusal: %r' % results
        status_b, body_b, elapsed_b = waiting[0]
        status_c, body_c, elapsed_c = busy[0]

        checks.append('A served after %.2fs with %s' % (elapsed_a, status_a))
        assert status_a == 200 and body_a == b'x' * HOLD, \
            'the request that owns the worker must succeed: %s %r' % (status_a, body_a[:200])

        checks.append('queued contender 503 "wait in queue" after %.2fs' % elapsed_b)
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

        checks.append('full-queue contender 503 "Server is busy." after %.2fs' % elapsed_c)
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
        start_requests(instance, results)
        for key in ('B', 'C'):
            status_c, body_c, elapsed_c = results[key]
            checks.append('max_queue=3: %s 503 "wait in queue" after %.2fs'
                          % (key, elapsed_c))
            assert status_c == 503, '%s should be refused: %r' % (key, results)
            assert b'Wait in queue time out' in body_c, \
                'with room both contenders must wait: %r' % results
            assert elapsed_c > RW + 1.5, \
                '%s was refused after %.2fs - it was not queued' % (key, elapsed_c)
        assert results['A'][0:2] == (200, b'x' * HOLD), \
            'wide queue worker owner must succeed: %r' % (results['A'],)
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
