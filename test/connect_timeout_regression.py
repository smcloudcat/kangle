#!/usr/bin/env python3
"""`<timeout connect>` moves the deadline, and exactly once.

Run: python3 test/connect_timeout_regression.py /path/to/kangle

docs/limits.md used to record this knob as "no test", and the first attempt to
write one measured a factor of three that nobody could explain: with
`connect='2'` a request to a blackholed upstream took 6 s, with `=3` it took
9 s, and with the attribute absent (rw=8) it took 24 s.  A single connect
cannot take three timeouts, so something was dialing three times.

It was.  `getaddrinfo()` is called with a zeroed `struct addrinfo` at three
sites (kfiber.c, kaddr.c, ksocket.c), which glibc answers with *one entry per
socket type* - SOCK_STREAM, SOCK_DGRAM and SOCK_RAW - for the same numeric
address.  KSockPoolHelper::get_upstream() walks that chain and calls
kfiber_net_connect() for each entry, and ksocket_half_connect() hardcodes
SOCK_STREAM, so all three entries produce the same TCP dial.  Three identical
dials, three timeouts.  Windows' getaddrinfo() returns a single type=0 entry,
so the same build without the fix answers in 2 s there and 6 s on Linux - a
platform-divergent wall clock for the same configuration.

Setting `ai_socktype = SOCK_STREAM` in the hints fixes it.  Measured after the
fix on Linux (GCC 13.3, glibc): rw=8/connect=2 -> 2.01 s, connect=3 -> 3.01 s,
connect=5 -> 5.01 s, rw=8 alone -> 8.02 s, rw=20 alone -> 20.04 s.

The `<timeout>` parser had a second defect, visible in the same table: the
`connect` attribute was read only when `rw` was also present, so
`<timeout connect='3'/>` silently fell back to rw.  And `rw` with no attribute
and no text fell back to 0 -> raised to 5, so that config measured 3 x 5 = 15 s
instead of 3 s.  `<connect_timeout>` as a standalone tag only wrote the config
variable and never reached the selector, so it changed nothing at all.

What is proven here (each case is a full request through a proxy vhost whose
upstream address is the TEST-NET-1 blackhole 192.0.2.1, so connect() never
completes):

  * connect=2 with rw=8 answers 504 in about 2 s - once, not three times;
  * connect=5 answers in about 5 s, so the value is honoured literally;
  * `<timeout connect='3'/>` alone answers in about 3 s, so the attribute no
    longer needs `rw` next to it;
  * connect absent with rw=8 answers in about 8 s, so it really does fall back
    to rw;
  * legacy `<connect_timeout>` before/after `<timeout>`, including text rw,
    honours 3 s independently of element order;
  * explicit connect=0 falls back to rw, while connect=1 is raised to 2 s;
  * when both syntaxes specify connect, legacy 5 beats modern 2 in either
    document order (startup lookup traversal, not last-written wins);
  * duplicate timeout bodies read the first body's rw=8; this client-side
    observation does not claim that the second body's connect is applied;
  * a static file on the same server is still served 200 afterwards, so the
    refusals came from the upstream, not from a broken process.

Negative controls: reverting only the `ai_socktype` line takes the first case
back to ~6 s and the test fails on the upper bound; reverting only the parser
change (keeping SOCK_STREAM) takes the third case from 3 s to 5 s: connect is
ignored and the empty rw text is raised to 5.
"""
import http.client
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from runtime_fixture import copy_server, stop_server

BLACKHOLE = '192.0.2.1'      # TEST-NET-1; requires a route that drops SYNs
BLACKHOLE_PORT = 80

CASES = (
    # (label, <timeout> attribute text, expected seconds)
    ("connect=2, rw=8", "rw='8' connect='2'", 2),
    ("connect=5, rw=8", "rw='8' connect='5'", 5),
    ("connect=3 only", "connect='3'", 3),
    ("rw=8 only", "rw='8'", 8),
    ("legacy tag after rw", "<timeout rw='8'/><connect_timeout>3</connect_timeout>", 3),
    ("legacy tag before rw", "<connect_timeout>3</connect_timeout><timeout rw='8'/>", 3),
    ("legacy text plus tag", "<timeout>8</timeout><connect_timeout>3</connect_timeout>", 3),
    ("connect zero", "rw='8' connect='0'", 8),
    ("connect floor", "rw='8' connect='1'", 2),
    ("legacy precedence A", "<connect_timeout>5</connect_timeout><timeout rw='8' connect='2'/>", 5),
    ("legacy precedence B", "<timeout rw='8' connect='2'/><connect_timeout>5</connect_timeout>", 5),
)

SETUP_COST = 1.2            # accepted slack over the configured timeout


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def build_config(port, timeout_attr):
    cfg = "<config><worker_thread>2</worker_thread>"
    # Cases may supply complete legacy tags to test their ordering as well as
    # attributes on the modern timeout element.
    cfg += timeout_attr if timeout_attr.startswith('<') else "<timeout %s/>" % timeout_attr
    cfg += "<listen ip='127.0.0.1' port='%d' type='http'/>" % port
    cfg += "<request action='vhs'><table name='BEGIN'><chain action='continue'>"
    cfg += "<acl module='host' split='|' v='dead.test'/>"
    cfg += ("<mark host='%s' module='host' port='%d' proxy='1'/>"
            % (BLACKHOLE, BLACKHOLE_PORT))
    cfg += "</chain></table></request><response action='allow'/>"
    cfg += "<cache default='0' memory='0' disk='0'/>"
    cfg += "<vhs><mime_type ext='*' type='text/plain'/></vhs>"
    cfg += "<vh name='dead' doc_root='www' inherit='on'><host>dead.test</host></vh>"
    # never proxied: only used to wait for the request table to be published
    cfg += "<vh name='ready' doc_root='www2' inherit='on'><host>ready.test</host></vh>"
    cfg += "</config>"
    return cfg


class Instance:
    def __init__(self, binary, timeout_attr):
        self.root = tempfile.mkdtemp(prefix='kangle-ctmo-')
        for name in ('etc', 'ext', 'bin', 'var', 'tmp', 'log', 'www', 'www2'):
            os.makedirs(os.path.join(self.root, name))
        with open(os.path.join(self.root, 'www', 'index.html'), 'w') as f:
            f.write('ok')
        with open(os.path.join(self.root, 'www2', 'ok.txt'), 'w') as f:
            f.write('ready')
        self.port = free_port()
        with open(os.path.join(self.root, 'etc', 'config.xml'), 'w') as f:
            f.write(build_config(self.port, timeout_attr))
        self.executable = copy_server(binary, os.path.join(self.root, 'bin'))
        self.log_path = os.path.join(self.root, 'console.log')
        self.log = open(self.log_path, 'wb')
        self.proc = subprocess.Popen([self.executable, '-n', '-g'],
                                     stdout=self.log, stderr=self.log)

    def tail(self):
        try:
            with open(self.log_path, 'rb') as f:
                return f.read()[-1500:].decode('utf-8', 'replace')
        except OSError:
            return ''

    def get(self, host, path='/index.html', timeout=120):
        begin = time.monotonic()
        conn = http.client.HTTPConnection('127.0.0.1', self.port,
                                          timeout=timeout)
        try:
            conn.request('GET', path, headers={'Host': host})
            response = conn.getresponse()
            body = response.read()
            status = response.status
            return time.monotonic() - begin, status, body
        except (OSError, http.client.HTTPException) as error:
            return time.monotonic() - begin, None, repr(error).encode()
        finally:
            conn.close()

    def wait_ready(self):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise AssertionError('server exited before readiness: %s'
                                     % self.tail())
            elapsed, status, body = self.get('ready.test', '/ok.txt', timeout=1)
            if status == 200 and body == b'ready':
                return
            time.sleep(.05)
        raise AssertionError('listener did not become ready: %s' % self.tail())

    def close(self):
        try:
            stop_server(self.proc, self.executable)
        finally:
            try:
                self.log.close()
            finally:
                shutil.rmtree(self.root, ignore_errors=True)


def expect(condition, message):
    global passed
    if not condition:
        raise AssertionError(message)
    passed += 1


passed = 0


def run_case(binary, label, timeout_attr, expected, instance_factory=Instance):
    instance = instance_factory(binary, timeout_attr)
    try:
        instance.wait_ready()
        low = expected - max(0.5, expected * 0.1)
        high = expected + SETUP_COST
        # The blackhole is on the real network: now and then an intermediate
        # router answers the SYN with ICMP unreachable after a few seconds and
        # the connect ends early, which would look like a pass on the upper
        # bound while telling us nothing.  Only an attempt that really spent the
        # full timeout counts; the server keeps accepting requests, so a retry
        # costs one more wait and no new process.
        for attempt in range(4):
            elapsed, status, body = instance.get('dead.test', timeout=high + 2)
            expect(status == 504,
                   '%s: the blackholed upstream is reported as a gateway'
                   ' timeout, got %r (%r)' % (label, status, body[:120]))
            if elapsed >= low:
                break
            print('  %-18s %.2f s was cut short by the network, retrying'
                  % (label, elapsed))
        else:
            raise AssertionError(
                '%s: four attempts all ended before %.1f s, so the environment'
                ' refuses the blackhole early and the deadline cannot be'
                ' measured here' % (label, low))
        expect(elapsed <= high,
               '%s: one connect attempt costs the configured %d s, not a'
               ' multiple of it (a factor of three meant getaddrinfo returned'
               ' STREAM/DGRAM/RAW for the same address); measured %.2f s,'
               ' wanted at most %.1f s' % (label, expected, elapsed, high))
        connect_elapsed = elapsed
        # The very same server still serves static content: the 504 above came
        # from the connect deadline, not from a process that fell over.
        elapsed, status, body = instance.get('ready.test', '/ok.txt', timeout=5)
        expect(status == 200 and body == b'ready',
               '%s: the server is still healthy after the failed connect,'
               ' got %r %r' % (label, status, body[:80]))
        print('  %-18s %6.2f s (expected %d)' % (label, connect_elapsed, expected))
    finally:
        instance.close()


def check_duplicate_timeout_rw(binary):
    """Pin the observed rw from the first body of duplicate timeout nodes.

    This does NOT prove that the second body's connect attribute is applied;
    it measures only the client-side read timeout. Avoid duplicate singleton
    settings in production configuration.
    """
    import select
    instance = Instance(binary, "<timeout rw='8'/><timeout connect='2'/>")
    try:
        instance.wait_ready()
        with socket.create_connection(('127.0.0.1', instance.port), timeout=5) as sock:
            sock.sendall(b'GET /ok.txt HTTP/1.1\r\nHost: ready.test\r\nX-Pad: ')
            started = time.monotonic()
            wall_started = time.time()
            readable, _, _ = select.select([sock], [], [], 6.5)
            expect(not readable,
                   'inactive header became readable before rw=8: monotonic=%.2fs'
                   ' realtime=%.2fs; %s'
                   % (time.monotonic() - started, time.time() - wall_started,
                      instance.tail()))
            readable, _, _ = select.select([sock], [], [], 4)
            expect(bool(readable), 'rw=8 no longer closes an inactive header')
            try:
                closed = not sock.recv(1)
            except OSError:
                closed = True
            expect(closed, 'inactive header received unexpected response bytes')
            print('  independent rw     %.2f s (expected 8)' %
                  (time.monotonic() - started))
    finally:
        instance.close()


def fixture_self_check():
    """Exercise real run_case control flow without a server or external route."""
    import contextlib
    import io

    class FakeInstance:
        def __init__(self, replies, ready_error=False):
            self.replies = iter(replies)
            self.calls = 0
            self.closed = False
            self.ready_error = ready_error

        def wait_ready(self):
            if self.ready_error:
                raise AssertionError('synthetic readiness failure')

        def get(self, host, path='/index.html', timeout=120):
            if host == 'ready.test':
                return 0, 200, b'ready'
            assert timeout == 5.2, 'per-request deadline was not bounded'
            self.calls += 1
            return next(self.replies)

        def close(self):
            self.closed = True

    scenarios = (
        ([(2, 504, b'')], False, None, 1),
        ([(0.1, 504, b''), (2, 504, b'')], False, None, 2),
        ([(0.1, 504, b'')] * 4, False, 'four attempts', 4),
        ([(6, 504, b'')], False, 'wanted at most', 1),
        ([(2, 200, b'wrong')], False, 'gateway timeout', 1),
        ([], True, 'synthetic readiness', 0),
    )
    global passed
    saved_passed = passed
    try:
        for replies, readiness, failure, calls in scenarios:
            fake = FakeInstance(replies, readiness)
            caught = None
            with contextlib.redirect_stdout(io.StringIO()):
                try:
                    run_case('', 'self-check', '', 2,
                             instance_factory=lambda *_: fake)
                except AssertionError as error:
                    caught = str(error)
            assert (caught is None if failure is None else
                    caught is not None and failure in caught), (failure, caught)
            assert fake.calls == calls, (fake.calls, calls)
            assert fake.closed, 'run_case leaked fixture on exit'
    finally:
        passed = saved_passed
    print('connect timeout fixture: 6 deterministic scenarios passed')


def main(binary):
    fixture_self_check()
    check_duplicate_timeout_rw(binary)
    for label, timeout_attr, expected in CASES:
        run_case(binary, label, timeout_attr, expected)
    print('connect timeout: %d checks passed' % passed)
    return passed


if __name__ == '__main__':
    if len(sys.argv) != 2:
        sys.stderr.write(__doc__)
        sys.stderr.write('\nusage: %s /path/to/kangle\n' % sys.argv[0])
        sys.exit(2)
    main(sys.argv[1])
