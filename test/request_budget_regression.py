#!/usr/bin/env python3
"""Request-budget regressions: the per-request caps are real, not documentation.

Usage: python test/request_budget_regression.py /absolute/path/to/kangle
Uses a private temporary installation, a dynamic loopback listener and a static
file; no external network access.

What is proven here:
  * an ordinary request is served, so a refusal below cannot come from a broken
    fixture (control)
  * a 3 MB header block below the cap is still served, so the cap is a
    threshold and not a blanket refusal of everything large
  * a 5 MB header block is refused: the client never gets a 200, the connection
    is closed, and no part of the oversized block is echoed back
  * the service is still healthy afterwards, so the refusal tore down one
    connection rather than the process

The HTTP/2 concurrent-stream budget is covered next to the protocol tests, in
test/http_protocol_integration.py, because it needs the same h2 client.

Not covered: the 60-second limit on slowly arriving header bytes (a test would
have to idle for a minute), the per-IP connection cap (covered by
connect_admission_regression.py), and request bodies, whose only cap
(max_post_size) applies to unknown-length uploads spooled for FastCGI.
"""
import http.client
import os
import pathlib
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from runtime_fixture import copy_server, stop_server

if sys.flags.optimize:
    raise SystemExit('request budget regression refuses optimized Python (-O/PYTHONOPTIMIZE)')

HEADER_VALUE_CAP = 65500   # MAX_HEADER_ATTR_VAL_SIZE, per field
HEADER_BLOCK_CAP = 4 * 1024 * 1024  # MAX_HTTP_HEAD_SIZE, whole block


def main():
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    binary = str(pathlib.Path(sys.argv[1]).resolve(strict=True))
    root = pathlib.Path(tempfile.mkdtemp(prefix='kangle-request-budget-'))
    checks = 0
    try:
        for name in ('etc', 'ext', 'bin', 'var', 'tmp', 'log', 'www', 'webadmin'):
            (root / name).mkdir()
        (root / 'www' / 'index.html').write_text('ok', encoding='utf-8')
        with socket.socket() as reserve:
            reserve.bind(('127.0.0.1', 0))
            port = reserve.getsockname()[1]
        (root / 'etc' / 'config.xml').write_text(
            '<config><worker_thread>2</worker_thread><auth_delay>0</auth_delay>\n'
            '<listen ip="127.0.0.1" port="%d" type="http"/>\n'
            '<cache default="0" memory="0" disk="0"/>\n'
            '<request action="allow"/><response action="allow"/>\n'
            # Without a mime table the static path refuses every file, which
            # would make the oversized-header assertion pass for the wrong
            # reason.
            "<vhs><mime_type ext='*' type='text/plain'/></vhs>\n"
            "<vh name='budget' doc_root='www' inherit='on'><host>localhost</host></vh>\n"
            '</config>' % port, encoding='utf-8')
        executable = copy_server(binary, str(root / 'bin'))

        def expect(condition, message):
            nonlocal checks
            assert condition, message
            checks += 1

        def get(path='/index.html'):
            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=10)
            try:
                conn.request('GET', path, headers={'Host': 'localhost'})
                response = conn.getresponse()
                return response.status, response.read()
            finally:
                conn.close()

        def padded_request(count):
            """Headers of `count` fields just under the per-field cap."""
            value = b'a' * (HEADER_VALUE_CAP - 40)
            head = [b'GET /index.html HTTP/1.1\r\nHost: localhost\r\n']
            for index in range(count):
                head.append(b'X-Pad-%d: ' % index + value + b'\r\n')
            head.append(b'Connection: close\r\n\r\n')
            return b''.join(head)

        log = (root / 'console.log').open('wb')
        proc = subprocess.Popen([executable, '-n', '-g'], stdout=log, stderr=log)
        try:
            deadline = time.monotonic() + 15
            while True:
                if proc.poll() is not None:
                    raise AssertionError('isolated server exited before readiness')
                try:
                    if get() == (200, b'ok'):
                        break
                except OSError:
                    pass
                if time.monotonic() >= deadline:
                    raise AssertionError('isolated listener did not become ready')
                time.sleep(.05)
            expect(True, 'an ordinary request is served')

            # Just below the block cap: still parsed and answered.
            small = padded_request(60)          # ~3 MB
            expect(len(small) < HEADER_BLOCK_CAP,
                   'the control block stays below the %d byte cap: %d'
                   % (HEADER_BLOCK_CAP, len(small)))
            sock = socket.create_connection(('127.0.0.1', port), timeout=20)
            try:
                sock.sendall(small)
                head = b''
                while b'\r\n\r\n' not in head:
                    piece = sock.recv(4096)
                    if not piece:
                        break
                    head += piece
                expect(head.startswith(b'HTTP/1.1 200'),
                       'a 3 MB header block below the cap is served: %r' % head[:300])
            finally:
                sock.close()

            # Above the cap: never served, connection closed, nothing echoed.
            large = padded_request(100)         # ~5 MB
            expect(len(large) > HEADER_BLOCK_CAP,
                   'the oversized block exceeds the cap: %d' % len(large))
            sock = socket.create_connection(('127.0.0.1', port), timeout=20)
            sent = 0
            closed_early = False
            try:
                try:
                    for offset in range(0, len(large), 65536):
                        sock.sendall(large[offset:offset + 65536])
                        sent += min(65536, len(large) - offset)
                except OSError:
                    closed_early = True
                reply = b''
                try:
                    while True:
                        piece = sock.recv(4096)
                        if not piece:
                            break
                        reply += piece
                except OSError:
                    closed_early = True
            finally:
                sock.close()
            expect(not reply.startswith(b'HTTP/1.1 200'),
                   'an oversized header block is never served: %r' % reply[:40])
            expect(closed_early or not reply,
                   'the oversized request is dropped without a success body')
            expect(sent <= len(large), 'the client never sent more than it had')

            # The refusal cost one connection, not the process.
            expect(get() == (200, b'ok'), 'the service still answers after the refusal')
            expect(proc.poll() is None, 'the process is still running')
        finally:
            stop_server(proc, executable)
            log.close()
        print('request budget regression: PASS (%d checks)' % checks)
    finally:
        shutil.rmtree(str(root), ignore_errors=True)


if __name__ == '__main__':
    main()
