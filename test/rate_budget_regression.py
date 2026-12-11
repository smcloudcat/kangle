#!/usr/bin/env python3
"""Per-IP request budget: the bucket is real, per address, and survives keep-alive.

Usage: python test/rate_budget_regression.py /absolute/path/to/kangle

What is proven here:
  * with `connect req_rate='1' req_burst='4'`, the first four requests from one
    address on ONE keep-alive connection are served, the fifth is 429 with
    Retry-After, and the connection stays usable (this is the gap that the
    connection limits leave: one socket can carry unbounded requests)
  * another source address still gets through while the first is exhausted, so
    the bucket is keyed by client address and not shared
  * after the bucket refills the same connection is served again
  * the readiness probe uses a third address, so it cannot consume the budget
    under test

With `req_rate` unset the check is skipped entirely; every other CTest case runs
without it, which is the default-off guarantee. The negative control for this
file is to make krate_allow_request always return true and rebuild: the fifth
request is then served and the test fails.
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
    raise SystemExit('rate budget regression refuses optimized Python (-O/PYTHONOPTIMIZE)')

RATE = 1          # requests per second
BURST = 4         # bucket size


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def main():
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    binary = str(pathlib.Path(sys.argv[1]).resolve(strict=True))
    root = pathlib.Path(tempfile.mkdtemp(prefix='kangle-rate-budget-'))
    checks = 0
    try:
        for name in ('etc', 'ext', 'bin', 'var', 'tmp', 'log', 'www'):
            (root / name).mkdir()
        (root / 'www' / 'index.html').write_text('ok', encoding='utf-8')
        port = free_port()
        (root / 'etc' / 'config.xml').write_text(
            '<config><worker_thread>2</worker_thread><auth_delay>0</auth_delay>\n'
            '<connect req_rate="%d" req_burst="%d"/>\n'
            '<listen ip="127.0.0.1" port="%d" type="http"/>\n'
            '<cache default="0" memory="0" disk="0"/>\n'
            '<request action="allow"/><response action="allow"/>\n'
            # Without a mime table the static path refuses every file, which
            # would make a refusal assertion pass for the wrong reason.
            "<vhs><mime_type ext='*' type='text/plain'/></vhs>\n"
            "<vh name='rate' doc_root='www' inherit='on'><host>localhost</host></vh>\n"
            '</config>' % (RATE, BURST, port), encoding='utf-8')
        executable = copy_server(binary, str(root / 'bin'))

        def expect(condition, message):
            nonlocal checks
            assert condition, message
            checks += 1

        def connection(source='127.0.0.1'):
            return http.client.HTTPConnection('127.0.0.1', port, timeout=15,
                                              source_address=(source, 0))

        def get(conn, path='/index.html'):
            conn.request('GET', path, headers={'Host': 'localhost'})
            response = conn.getresponse()
            body = response.read()
            return response.status, dict(response.getheaders()), body

        log = (root / 'console.log').open('wb')
        proc = subprocess.Popen([executable, '-n', '-g'], stdout=log, stderr=log)
        try:
            deadline = time.monotonic() + 15
            while True:
                if proc.poll() is not None:
                    raise AssertionError('isolated server exited before readiness')
                probe = connection('127.0.0.9')
                try:
                    if get(probe)[0] == 200:
                        probe.close()
                        break
                except OSError:
                    pass
                probe.close()
                if time.monotonic() >= deadline:
                    raise AssertionError('isolated listener did not become ready')
                time.sleep(.05)
            expect(True, 'the readiness probe (third address) is served')

            client = connection()
            statuses = []
            for _ in range(BURST):
                statuses.append(get(client)[0])
            expect(statuses == [200] * BURST,
                   'the first %d requests on one connection are served: %r' % (BURST, statuses))

            status, headers, body = get(client)
            expect(status == 429, 'the request after the burst is refused with 429: %d' % status)
            expect(headers.get('Retry-After') == '1',
                   'the refusal carries Retry-After: %r' % headers.get('Retry-After'))
            expect(b'rate limit' in body, 'the 429 names the limit: %r' % body[:200])
            for _ in range(2):
                expect(get(client)[0] == 429,
                       'further requests stay refused while the bucket is empty')

            other = connection('127.0.0.2')
            expect(get(other)[0] == 200,
                   'a second source address is unaffected by the first bucket')
            other.close()

            time.sleep(1.2 + 1.0 / RATE)
            expect(get(client)[0] == 200,
                   'the same keep-alive connection is served once the bucket refills')
            client.close()

            expect(proc.poll() is None, 'the process is still running')
        finally:
            stop_server(proc, executable)
            log.close()
        print('rate budget regression: PASS (%d checks)' % checks)
    finally:
        shutil.rmtree(str(root), ignore_errors=True)


if __name__ == '__main__':
    main()
