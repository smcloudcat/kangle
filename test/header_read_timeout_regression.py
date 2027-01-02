#!/usr/bin/env python3
"""Short HTTP/1 read-idle checks, not a test of the whole-header deadline.

KHttpSink::parse also checks a hard-coded 60000 ms monotonic age when parsing
needs more data. Twelve seconds of activity cannot establish that headers can
remain incomplete indefinitely. The separate header_read_deadline_regression
exercises that longer check and keep-alive request transitions.

Here rw=1 must be clamped to 5 seconds: an idle or stalled header closes, while
one byte every 500 ms keeps a 12-second header alive and able to complete.

Run: python test/header_read_timeout_regression.py build/kangle
"""
import argparse
import errno
import http.client
import os
import pathlib
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from runtime_fixture import copy_server, stop_server  # noqa: E402

if sys.flags.optimize:
    raise SystemExit('header timeout regressions require assertions; disable Python optimization')

RW_TIMEOUT = 5          # seconds; <timeout rw="1"/> is clamped to this floor
DRIP = 0.5              # one byte every 500 ms: 10x margin over the 5 s floor
DRIP_FOR = 12.0         # more than 2 x RW_TIMEOUT, so survival is meaningful


class Server:
    def __init__(self, binary, rw_timeout, env=None):
        self.tmp = tempfile.mkdtemp(prefix='kangle-header-timeout-')
        self.root = pathlib.Path(self.tmp)
        for name in ('etc', 'ext', 'bin', 'var', 'tmp', 'log', 'www', 'webadmin'):
            (self.root / name).mkdir()
        (self.root / 'www' / 'index.html').write_bytes(b'ok\n')
        with socket.socket() as reserve:
            reserve.bind(('127.0.0.1', 0))
            self.port = reserve.getsockname()[1]
        (self.root / 'etc' / 'config.xml').write_text(
            '<config><worker_thread>2</worker_thread><auth_delay>0</auth_delay>\n'
            '<timeout rw="%d" connect="%d"/>\n'
            '<listen ip="127.0.0.1" port="%d" type="http"/>\n'
            '<cache default="0" memory="0" disk="0"/>\n'
            '<request action="allow"/><response action="allow"/>\n'
            "<vhs><mime_type ext='*' type='text/plain'/></vhs>\n"
            "<vh name='t' doc_root='www' inherit='on'><host>localhost</host></vh>\n"
            '</config>' % (rw_timeout, rw_timeout, self.port), encoding='utf-8')
        self.executable = copy_server(binary, str(self.root / 'bin'))
        self.log = (self.root / 'console.log').open('ab')
        self.proc = subprocess.Popen([self.executable, '-n', '-g'],
                                     stdout=self.log, stderr=self.log, env=env)

    def connect(self):
        sock = socket.create_connection(('127.0.0.1', self.port), timeout=5)
        sock.settimeout(0)
        return sock

    def wait_ready(self):
        """A full request must succeed before any timing is measured: a server
        that is still starting looks exactly like a slow one."""
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise AssertionError('server exited before readiness')
            try:
                sock = self.connect()
            except OSError:
                time.sleep(.1)
                continue
            try:
                sock.settimeout(2)
                sock.sendall(b'GET /index.html HTTP/1.1\r\nHost: localhost\r\n\r\n')
                data = sock.recv(4096)
                if data.startswith(b'HTTP/1.1 200'):
                    return
            except OSError:
                pass
            finally:
                sock.close()
            time.sleep(.1)
        raise AssertionError('listener never served a complete request')

    def close(self):
        try:
            stop_server(self.proc, self.executable)
        finally:
            self.log.close()
            shutil.rmtree(self.tmp)


def connection_reset(error):
    return error.errno in (errno.ECONNRESET, errno.ECONNABORTED) or getattr(
        error, 'winerror', None) in (10053, 10054)


def read_response(sock):
    """Consume exactly one response so the same socket can start another request."""
    sock.settimeout(5)
    response = http.client.HTTPResponse(sock)
    try:
        response.begin()
        assert response.status == 200, response.status
        assert response.getheader('Content-Length') == '3', response.getheaders()
        assert response.read() == b'ok\n', 'unexpected static response body'
    finally:
        response.close()
        sock.settimeout(0)


def wait_closed(sock, seconds):
    """Observe EOF/reset, never treat an unexpected response or local error as EOF."""
    deadline = time.monotonic() + seconds
    while True:
        readable, _, _ = select.select([sock], [], [], max(0, deadline - time.monotonic()))
        if not readable:
            return False
        try:
            data = sock.recv(4096)
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return False
            continue
        except OSError as error:
            if connection_reset(error):
                return True
            raise
        if not data:
            return True
        raise AssertionError('response arrived before the request header finished: %r' % data[:80])


def checks(binary, rw_timeout):
    server = Server(binary, rw_timeout)
    effective_rw = max(RW_TIMEOUT, rw_timeout)
    passed = 0
    try:
        server.wait_ready()

        def expect(condition, message):
            nonlocal passed
            assert condition, message
            passed += 1

        # Control 1: no bytes at all is closed by the configured idle timeout.
        with server.connect() as idle:
            started = time.monotonic()
            closed = wait_closed(idle, effective_rw + 3)
            elapsed = time.monotonic() - started
            expect(closed and elapsed >= effective_rw - 2,
                   'idle closure must reflect the effective %d s timeout, got %.2f s'
                   % (effective_rw, elapsed))
            print('PASS: configured rw=%d, effective idle closure %.2f s' % (rw_timeout, elapsed), flush=True)

        # Activity outlasts read-idle, but remains below the separate ~60 s check.
        with server.connect() as slow:
            slow.sendall(b'GET /index.html HTTP/1.1\r\nHost: localhost\r\nX-Pad: ')
            started = previous = time.monotonic()
            sent = 0
            max_gap = 0
            while time.monotonic() - started < DRIP_FOR:
                current = time.monotonic()
                max_gap = max(max_gap, current - previous)
                slow.sendall(b'a')
                previous = current
                sent += 1
                time.sleep(DRIP)
            elapsed = time.monotonic() - started
            expect(elapsed > effective_rw * 2 and sent >= 20 and max_gap < effective_rw / 2,
                   'continuous activity must outlast read-idle: %.2f s, %d bytes, max gap %.2f s'
                   % (elapsed, sent, max_gap))
            expect(not wait_closed(slow, .2), 'a 12-second active header should remain open')
            slow.sendall(b'\r\n\r\n')
            read_response(slow)
            expect(True, 'the short active header completes normally')
            print('PASS: %.2f s active header completes; this does not test the ~60 s check' % elapsed, flush=True)

        # Control 2: the same client, but pausing mid-header, is closed. So the
        # survival above really is reset-on-activity, not a disabled timeout.
        with server.connect() as stalled:
            stalled.sendall(b'GET /index.html HTTP/1.1\r\nHost: localhost\r\nX-Pad: aa')
            started = time.monotonic()
            closed = wait_closed(stalled, effective_rw + 3)
            elapsed = time.monotonic() - started
            expect(closed and elapsed >= effective_rw - 2,
                   'mid-header idle closure: %.2f s, effective rw=%d' % (elapsed, effective_rw))
            print('PASS: paused header closes after %.2f s' % elapsed, flush=True)

        server.wait_ready()
        expect(server.proc.poll() is None, 'service remains available after rejected connections')

        return passed
    finally:
        server.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('binary', type=pathlib.Path)
    parser.add_argument('rw_seconds', nargs='?', type=int, default=1)
    args = parser.parse_args()
    if not 0 <= args.rw_seconds <= RW_TIMEOUT:
        parser.error('the short activity control requires a configured rw between 0 and 5 seconds')
    passed = checks(str(args.binary.resolve(strict=True)), args.rw_seconds)
    print('header read timeout: %d checks passed' % passed)
    return 0


if __name__ == '__main__':
    sys.exit(main())
