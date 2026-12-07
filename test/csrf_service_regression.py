#!/usr/bin/env python3
"""Real-server CSRF enforcement checks for the management JSON/WHM API.

Usage: python test/csrf_service_regression.py /absolute/path/to/kangle
Uses a private temporary installation, a dynamic loopback listener and random
throwaway credentials. Validates that browser-originated POSTs to /core.whm need
a signed token, while headerless automation and reads stay allowed.

Scope: this covers the JSON/WHM API path only. Native legacy HTML forms keep the
existing POST + same-origin policy and are not token-bound.
"""
import base64
import http.client
import json
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from runtime_fixture import copy_server, stop_server

if sys.flags.optimize:
    raise SystemExit('CSRF service regression refuses optimized Python (-O/PYTHONOPTIMIZE)')


def request(port, method, path, host, headers=None):
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
    try:
        conn.putrequest(method, path, skip_host=True)
        conn.putheader('Host', host)
        conn.putheader('Connection', 'close')
        for key, value in (headers or {}).items():
            conn.putheader(key, value)
        conn.endheaders()
        response = conn.getresponse()
        body = response.read()
        return response.status, body, dict((k.lower(), v) for k, v in response.getheaders())
    finally:
        conn.close()


def main():
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    binary = str(Path(sys.argv[1]).resolve(strict=True))
    with tempfile.TemporaryDirectory(prefix='kangle-csrf-service-') as tmp:
        root = Path(tmp)
        for name in ('etc', 'ext', 'bin', 'var', 'tmp', 'log', 'www', 'webadmin'):
            (root / name).mkdir()
        with socket.socket() as reserve:
            reserve.bind(('127.0.0.1', 0))
            port = reserve.getsockname()[1]
        user, password = 'csrf_probe', secrets.token_hex(24)
        credential = 'Basic ' + base64.b64encode(
            (user + ':' + password).encode('ascii')).decode('ascii')
        config = '''<config><worker_thread>2</worker_thread>
<listen ip="127.0.0.1" port="%d" type="manage"/>
<admin user="%s" password="%s" auth_type="basic" admin_ips="~127.0.0.1"/>
<cache default="0" memory="0" disk="0"/>
<request action="allow"/><response action="allow"/>
</config>''' % (port, user, password)
        (root / 'etc/config.xml').write_text(config, encoding='utf-8')
        executable = copy_server(binary, str(root / 'bin'))
        proc = None
        checks = 0
        authority = 'localhost:%d' % port
        origin = 'http://localhost:%d' % port
        try:
            with (root / 'console.log').open('wb') as log:
                proc = subprocess.Popen([executable, '-n', '-g'], stdout=log, stderr=log)
            deadline = time.monotonic() + 15
            while True:
                if proc.poll() is not None:
                    raise AssertionError('isolated server exited before readiness')
                try:
                    with socket.create_connection(('127.0.0.1', port), timeout=.2):
                        break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise AssertionError('isolated CSRF listener did not start')

            def expect(condition, message):
                nonlocal checks
                assert condition, message
                checks += 1

            status, body, response_headers = request(port, 'GET', '/csrf_token', authority)
            expect(status == 200, 'token endpoint status %d' % status)
            expect('no-store' in response_headers.get('cache-control', '').lower(),
                   'token endpoint must prohibit caching')
            token = json.loads(body.decode('utf-8'))['token']
            expect(isinstance(token, str) and len(token) > 20, 'token shape')
            secret = root / '.csrf_secret'
            expect(secret.is_file() and secret.stat().st_size == 32, 'shared secret file')

            whm = '/core.whm?whm_call=info&format=json'
            # Browser-originated write without a token is refused.
            status, _, response_headers = request(port, 'POST', whm, authority,
                                {'Origin': origin, 'Authorization': credential})
            expect(status == 403, 'browser POST without token: %d' % status)
            expect(response_headers.get('x-kangle-csrf-rejected') == '1',
                   'missing-token rejection must explicitly allow one safe retry')
            # A forged token is refused.
            status, _, response_headers = request(port, 'POST', whm, authority,
                                {'Origin': origin, 'Authorization': credential,
                                 'X-CSRF-Token': '1.00.00'})
            expect(status == 403, 'browser POST with forged token: %d' % status)
            expect(response_headers.get('x-kangle-csrf-rejected') == '1',
                   'forged-token rejection must carry pre-dispatch marker')
            # A real token is accepted (the call itself may still fail).
            status, _, response_headers = request(port, 'POST', whm, authority,
                                {'Origin': origin, 'Authorization': credential,
                                 'X-CSRF-Token': token})
            expect(status != 403, 'browser POST with valid token: %d' % status)
            # Headerless automation keeps working without a token.
            status, _, response_headers = request(port, 'POST', whm, authority,
                                {'Authorization': credential})
            expect(status != 403, 'headerless POST: %d' % status)
            # Reads do not need a token even when a browser sends Origin.
            status, _, response_headers = request(port, 'GET', whm, authority,
                                {'Origin': origin, 'Authorization': credential})
            expect(status != 403, 'browser GET: %d' % status)
            # Cross-site origin is still rejected before the token check.
            status, _, response_headers = request(port, 'POST', whm, authority,
                                {'Origin': 'http://evil.test', 'Authorization': credential,
                                 'X-CSRF-Token': token})
            expect(status == 403, 'cross-site POST: %d' % status)
            expect('x-kangle-csrf-rejected' not in response_headers,
                   'cross-site/business denial must not advertise safe token retry')
            print('CSRF service regression: PASS (%d real HTTP checks)' % checks)
        finally:
            if proc is not None:
                stop_server(proc, executable)


if __name__ == '__main__':
    main()
