#!/usr/bin/env python3
"""Request-budget regressions: the per-request caps are real, not documentation.

Usage: python test/request_budget_regression.py /absolute/path/to/kangle
Uses a private temporary installation, a dynamic loopback listener and a static
file; no external network access.

What is proven here:
  * an ordinary request is served, so a refusal below cannot come from a broken
    fixture (control)
  * a header block of **exactly** MAX_HTTP_HEAD_SIZE (4 MiB) is still served,
    so the cap is a threshold at that value and not a blanket refusal of large
    headers -- nor is it lower than the documented number
  * a block one byte above it is refused: the client never gets a 200 and
    nothing from the oversized block is echoed back.  Raising the constant
    would make this case succeed, lowering it would break the case above, so
    the pair pins the value from both sides
  * the service is still healthy afterwards, so the refusal tore down one
    connection rather than the process

The boundary is exact because the receive buffer doubles from MAX_HTTP_CHUNK_SIZE
(8192) and 8192 * 2**9 == 4194304, so the last stop is precisely the cap; the
empirically largest served block is 4194304 bytes.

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

        def header_block(total):
            """A GET whose header block (request line through final CRLF) is
            exactly `total` bytes, however the cap happens to be set."""
            prefix = b'GET /index.html HTTP/1.1\r\nHost: localhost\r\n'
            suffix = b'Connection: close\r\n\r\n'
            middle = total - len(prefix) - len(suffix)
            assert middle > 0, 'a %d byte block is smaller than its own frame' % total
            fields = []
            index = 0
            while middle > 66000:
                line = b'X-Pad-%d: ' % index + b'a' * 65000 + b'\r\n'
                fields.append(line)
                middle -= len(line)
                index += 1
            shim = b'X-Pad-%d: \r\n' % index
            value = middle - len(shim)
            assert value > 0, 'a %d byte block leaves no room for a value' % total
            fields.append(b'X-Pad-%d: ' % index + b'a' * value + b'\r\n')
            block = prefix + b''.join(fields) + suffix
            assert len(block) == total, (len(block), total)
            return block

        def reply_of(raw):
            """Send one raw request on its own connection, return the status line."""
            sock = socket.create_connection(('127.0.0.1', port), timeout=20)
            try:
                try:
                    sock.sendall(raw)
                except OSError:
                    return b''
                head = b''
                try:
                    while b'\r\n\r\n' not in head:
                        piece = sock.recv(4096)
                        if not piece:
                            break
                        head += piece
                except OSError:
                    return b''
                return head
            finally:
                sock.close()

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

            # Exactly at the cap: the largest block the receive buffer can hold
            # is still parsed and answered.  This is the upper side of the
            # boundary; if the constant were lower this case would be dropped.
            at_cap = header_block(HEADER_BLOCK_CAP)
            expect(len(at_cap) == HEADER_BLOCK_CAP,
                   'the control block is exactly the %d byte cap: %d'
                   % (HEADER_BLOCK_CAP, len(at_cap)))
            head = reply_of(at_cap)
            expect(head.startswith(b'HTTP/1.1 200'),
                   'a header block of exactly %d bytes is served: %r'
                   % (HEADER_BLOCK_CAP, head[:300]))

            # One byte above it: never served, connection closed, nothing
            # echoed.  If the constant were higher this case would succeed.
            over = header_block(HEADER_BLOCK_CAP + 1)
            expect(len(over) == HEADER_BLOCK_CAP + 1,
                   'the oversized block is one byte past the cap: %d' % len(over))
            sock = socket.create_connection(('127.0.0.1', port), timeout=20)
            closed_early = False
            try:
                try:
                    for offset in range(0, len(over), 65536):
                        sock.sendall(over[offset:offset + 65536])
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
                   'a header block one byte over the cap is never served: %r'
                   % reply[:40])
            expect(closed_early or not reply,
                   'the oversized request is dropped without a success body')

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
