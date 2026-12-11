#!/usr/bin/env python3
"""Pin the two per-header limits the ledger describes.

Both were recorded with the wrong scope or the wrong outcome:

  * MAX_HEADER_ATTR_VAL_SIZE (65500) was listed as "the field is dropped or the
    request is rejected". For HTTP/1 an over-wide field makes add_header return
    NULL and KSink::parse_header returns that NULL as false, so the request
    fails to parse and the connection is dropped without a response.
  * KHTTP_MAX_FIELD_COUNT (1024) was listed as HTTP/2 and HTTP/3 only. HTTP/1
    goes through the same KHttpHeaderValidation::field() (KSink::parse_header
    calls it with multiplex=false), so the count applies there too, and the
    outcome is a dropped connection rather than a rejected stream.

Each limit is measured on both sides: just under must be served, just over must
not be, and the service must still answer afterwards.

Run: python test/header_field_limits_regression.py build/kangle
"""
import os
import pathlib
import socket
import sys
import tempfile
import subprocess
import shutil

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from runtime_fixture import copy_server, stop_server  # noqa: E402

WIDTH_LIMIT = 65500     # MAX_HEADER_ATTR_VAL_SIZE
FIELD_LIMIT = 1024      # KHTTP_MAX_FIELD_COUNT


class Server:
    def __init__(self, binary):
        self.tmp = tempfile.mkdtemp(prefix='kangle-field-limits-')
        self.root = pathlib.Path(self.tmp)
        for name in ('etc', 'ext', 'bin', 'var', 'tmp', 'log', 'www', 'webadmin'):
            (self.root / name).mkdir()
        (self.root / 'www' / 'index.html').write_text('ok\n', encoding='utf-8')
        with socket.socket() as reserve:
            reserve.bind(('127.0.0.1', 0))
            self.port = reserve.getsockname()[1]
        (self.root / 'etc' / 'config.xml').write_text(
            '<config><worker_thread>2</worker_thread><auth_delay>0</auth_delay>\n'
            '<listen ip="127.0.0.1" port="%d" type="http"/>\n'
            '<cache default="0" memory="0" disk="0"/>\n'
            '<request action="allow"/><response action="allow"/>\n'
            "<vhs><mime_type ext='*' type='text/plain'/></vhs>\n"
            "<vh name='t' doc_root='www' inherit='on'><host>localhost</host></vh>\n"
            '</config>' % self.port, encoding='utf-8')
        self.executable = copy_server(binary, str(self.root / 'bin'))
        self.log = (self.root / 'console.log').open('ab')
        self.proc = subprocess.Popen([self.executable, '-n', '-g'],
                                     stdout=self.log, stderr=self.log)

    def wait_ready(self):
        import time
        deadline = time.monotonic() + 15
        while True:
            if self.proc.poll() is not None:
                raise AssertionError('server exited before readiness')
            try:
                with socket.create_connection(('127.0.0.1', self.port), timeout=.2) as probe:
                    probe.sendall(b'GET /index.html HTTP/1.1\r\nHost: localhost\r\n\r\n')
                    if probe.recv(64).startswith(b'HTTP/1.1 200'):
                        return
            except OSError:
                pass
            if time.monotonic() >= deadline:
                raise AssertionError('listener never served a complete request')
            time.sleep(.1)

    def exchange(self, payload, read_until_close=False):
        """Send a raw request and return (response-bytes, closed-by-peer)."""
        sock = socket.create_connection(('127.0.0.1', self.port), timeout=20)
        try:
            sock.sendall(payload)
            chunks = b''
            while True:
                try:
                    data = sock.recv(65536)
                except OSError:
                    return chunks, True
                if not data:
                    return chunks, True
                chunks += data
                if not read_until_close and b'\r\n\r\n' in chunks:
                    return chunks, False
        finally:
            sock.close()

    def close(self):
        try:
            stop_server(self.proc, self.executable)
        finally:
            self.log.close()
            shutil.rmtree(self.tmp, ignore_errors=True)


def request_with_value(size):
    return (b'GET /index.html HTTP/1.1\r\nHost: localhost\r\n'
            b'X-Pad: ' + b'a' * size + b'\r\n\r\n')


def request_with_fields(count):
    lines = [b'GET /index.html HTTP/1.1', b'Host: localhost']
    for index in range(count):
        lines.append(b'X-Pad-%d: v' % index)
    return b'\r\n'.join(lines) + b'\r\n\r\n'


def checks(binary):
    server = Server(binary)
    passed = 0
    try:
        server.wait_ready()

        def expect(condition, message):
            nonlocal passed
            assert condition, message
            passed += 1

        # --- MAX_HEADER_ATTR_VAL_SIZE -------------------------------------
        below, closed = server.exchange(request_with_value(WIDTH_LIMIT - 500))
        expect(b'HTTP/1.1 200' in below,
               'a %d-byte header value is served (below MAX_HEADER_ATTR_VAL_SIZE)'
               % (WIDTH_LIMIT - 500))

        above, closed = server.exchange(request_with_value(WIDTH_LIMIT + 500), read_until_close=True)
        expect(b'HTTP/1.1 200' not in above,
               'A-19: a %d-byte header value is never served' % (WIDTH_LIMIT + 500))
        expect(closed,
               'A-19: the connection is dropped instead of answered (%r)'
               % above[:120])

        # --- KHTTP_MAX_FIELD_COUNT ----------------------------------------
        below, closed = server.exchange(request_with_fields(FIELD_LIMIT - 24))
        expect(b'HTTP/1.1 200' in below,
               'a request with %d header fields is served (below KHTTP_MAX_FIELD_COUNT)'
               % (FIELD_LIMIT - 24))

        above, closed = server.exchange(request_with_fields(FIELD_LIMIT + 76), read_until_close=True)
        expect(b'HTTP/1.1 200' not in above,
               'A-21: a request with %d header fields is never served' % (FIELD_LIMIT + 76))
        expect(closed,
               'A-21: HTTP/1 drops the connection on too many fields (%r)'
               % above[:120])

        # The process must still be healthy: the limits are per connection.
        after, _ = server.exchange(b'GET /index.html HTTP/1.1\r\nHost: localhost\r\n\r\n')
        expect(b'HTTP/1.1 200' in after, 'the service still answers normal requests')
        expect(server.proc.poll() is None, 'the process is still running')

        return passed
    finally:
        server.close()


def main():
    if len(sys.argv) < 2:
        print('usage: header_field_limits_regression.py <path-to-kangle>')
        return 2
    binary = os.path.abspath(sys.argv[1])
    if not os.path.exists(binary):
        print('no such binary: %s' % binary)
        return 2
    passed = checks(binary)
    print('header field limits: %d checks passed' % passed)
    return 0


if __name__ == '__main__':
    sys.exit(main())
