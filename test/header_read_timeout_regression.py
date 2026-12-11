#!/usr/bin/env python3
"""Measure what actually bounds the HTTP/1 header read.

docs/limits.md listed a 60-second header read deadline enforced in
KHttpSink::parse. There is no such constant: the only bound is the per-read
idle timeout (<timeout rw>, default 60 s), and every received byte restarts it.
That makes a slow header, sent one byte at a time, unbounded.

The test asks for timeout rw=1 so it needs seconds, not a minute. The floor is
5 seconds (KConfig::set_time_out clamps anything smaller), which is itself part
of the measured behaviour:

  * control: a connection that sends nothing is closed after ~5 s
  * a client that dribbles one byte a second stays open well past 5 s, and the
    request still completes once the header is finished
  * control: the same dribbling client that pauses mid-header is closed, so
    the survival above is the reset-on-activity, not a broken timeout

Run: python test/header_read_timeout_regression.py build/kangle
"""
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

RW_TIMEOUT = 5          # seconds; <timeout rw="1"/> is clamped to this floor
DRIP = 0.5              # one byte every 500 ms: 10x margin over the 5 s floor
DRIP_FOR = 12.0         # more than 2 x RW_TIMEOUT, so survival is meaningful


class Server:
    def __init__(self, binary, rw_timeout):
        self.tmp = tempfile.mkdtemp(prefix='kangle-header-timeout-')
        self.root = pathlib.Path(self.tmp)
        for name in ('etc', 'ext', 'bin', 'var', 'tmp', 'log', 'www', 'webadmin'):
            (self.root / name).mkdir()
        (self.root / 'www' / 'index.html').write_text('ok\n', encoding='utf-8')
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
                                     stdout=self.log, stderr=self.log)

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
            shutil.rmtree(self.tmp, ignore_errors=True)


def wait_closed(sock, seconds):
    """Return True if the peer closed (or reset) within `seconds`."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        readable, _, _ = select.select([sock], [], [], max(0, deadline - time.monotonic()))
        if not readable:
            return False
        try:
            data = sock.recv(4096)
        except OSError:
            return True
        if not data:
            return True
    return False


def checks(binary, rw_timeout):
    server = Server(binary, rw_timeout)
    passed = 0
    try:
        server.wait_ready()

        def expect(condition, message):
            nonlocal passed
            assert condition, message
            passed += 1

        # Control 1: no bytes at all is closed by the configured idle timeout.
        idle = server.connect()
        closed = wait_closed(idle, rw_timeout + 3)
        expect(closed, 'an idle connection is closed by <timeout rw=%d> within %d s'
                       % (rw_timeout, rw_timeout + 3))
        idle.close()

        # A slow header is not cancelled: every byte restarts the idle timer, so
        # there is no deadline for the header block as a whole.
        slow = server.connect()
        slow.sendall(b'GET /index.html HTTP/1.1\r\nHost: localhost\r\nX-Pad: ')
        sent = 0
        last_error = None
        deadline = time.monotonic() + DRIP_FOR
        while time.monotonic() < deadline:
            try:
                slow.sendall(b'a')
            except OSError as error:
                last_error = error
                break
            sent += 1
            time.sleep(DRIP)
        alive = not wait_closed(slow, .2)
        expect(sent * DRIP > RW_TIMEOUT * 2,
               'the dribble outlasted the idle timeout (%d bytes over %.1f s, last error %r)'
               % (sent, sent * DRIP, last_error))
        expect(alive, 'a header dribbled one byte at a time is not closed '
                      '(the idle timer resets on every byte)')
        slow.sendall(b'\r\n\r\n')
        slow.settimeout(5)
        try:
            response = slow.recv(4096)
        except OSError:
            response = b''
        expect(response.startswith(b'HTTP/1.1 200'),
               'the dribbled request still completes normally: %r' % response[:40])
        slow.close()

        # Control 2: the same client, but pausing mid-header, is closed. So the
        # survival above really is reset-on-activity, not a disabled timeout.
        stalled = server.connect()
        stalled.sendall(b'GET /index.html HTTP/1.1\r\nHost: localhost\r\nX-Pad: aa')
        closed = wait_closed(stalled, rw_timeout + 3)
        expect(closed, 'a mid-header pause longer than <timeout rw=%d> closes the '
                       'connection' % rw_timeout)
        stalled.close()

        return passed
    finally:
        server.close()


def main():
    if len(sys.argv) < 2:
        print('usage: header_read_timeout_regression.py <path-to-kangle> [rw-seconds]')
        return 2
    binary = os.path.abspath(sys.argv[1])
    if not os.path.exists(binary):
        print('no such binary: %s' % binary)
        return 2
    # An explicit value is only used for the negative control: with the
    # shipped default of 60 s the idle assertions must fail.
    rw_timeout = int(sys.argv[2]) if len(sys.argv) > 2 else RW_TIMEOUT
    passed = checks(binary, rw_timeout)
    print('header read timeout: %d checks passed' % passed)
    return 0


if __name__ == '__main__':
    sys.exit(main())
