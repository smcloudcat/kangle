#!/usr/bin/env python3
"""Real-server checks for the first-install password rotation gate.

Usage: python test/initial_password_regression.py /absolute/path/to/kangle
Uses a private temporary installation, a dynamic loopback listener and throwaway
credentials. Validates that a browser session holding the generated
installation-time password cannot perform other management writes until the
password is changed, while headerless automation and reads keep working.

Scope: the gate is a rotation reminder, not an authentication boundary. It never
applies to requests without browser metadata, so scripted provisioning is not
broken. It only proves this management-port behavior, not the console UI.
"""
import base64
import http.client
import pathlib
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlencode
from runtime_fixture import copy_server, stop_server

if sys.flags.optimize:
    raise SystemExit('initial password regression refuses optimized Python (-O/PYTHONOPTIMIZE)')


def request(port, method, path, host, headers=None, body=None):
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
    try:
        conn.putrequest(method, path, skip_host=True)
        conn.putheader('Host', host)
        conn.putheader('Connection', 'close')
        for key, value in (headers or {}).items():
            conn.putheader(key, value)
        if body is not None:
            conn.putheader('Content-Length', str(len(body)))
        conn.endheaders(body)
        response = conn.getresponse()
        payload = response.read()
        return response.status, payload, dict((k.lower(), v) for k, v in response.getheaders())
    finally:
        conn.close()


def main():
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    binary = str(pathlib.Path(sys.argv[1]).resolve(strict=True))
    tmp = tempfile.mkdtemp(prefix='kangle-initial-password-')
    try:
        root = pathlib.Path(tmp)
        for name in ('etc', 'ext', 'bin', 'var', 'tmp', 'log', 'www', 'webadmin'):
            (root / name).mkdir()
        with socket.socket() as reserve:
            reserve.bind(('127.0.0.1', 0))
            port = reserve.getsockname()[1]
        user = 'rotation_probe'
        password = secrets.token_hex(32)  # same shape as the bootstrap helper
        config = root / 'etc' / 'config.xml'
        config.write_text('''<config><worker_thread>2</worker_thread><auth_delay>0</auth_delay>
<listen ip="127.0.0.1" port="%d" type="manage"/>
<admin user="%s" password="%s" auth_type="basic" crypt="plain" admin_ips="127.0.0.1"/>
<cache default="0" memory="0" disk="0"/>
<request action="allow"/><response action="allow"/>
</config>''' % (port, user, password), encoding='utf-8')
        # The bootstrap helper records the generated password next to the config.
        pending = pathlib.Path(str(config) + '.bootstrap-pending')
        pending.write_text(password, encoding='utf-8')
        executable = copy_server(binary, str(root / 'bin'))
        proc = None
        checks = 0
        authority = 'localhost:%d' % port
        origin = 'http://localhost:%d' % port
        credential = 'Basic ' + base64.b64encode(
            (user + ':' + password).encode('ascii')).decode('ascii')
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
                        raise AssertionError('isolated management listener did not start')

            def expect(condition, message):
                nonlocal checks
                assert condition, message
                checks += 1

            def browser_headers(extra=None):
                headers = {'Origin': origin, 'Authorization': credential}
                headers.update(extra or {})
                return headers

            # Reads stay available: the operator must reach the password form.
            status, body, _ = request(port, 'GET', '/config', authority, browser_headers())
            expect(status == 200, 'read while pending: %d' % status)
            # Every browser POST needs the page token, including the rotation form.
            match = re.search(rb"var t='([^']+)'", body)
            expect(match is not None, 'password page must embed a form token')
            page_token = match.group(1).decode('ascii')
            # A browser-originated write is refused while the initial password is
            # still in use.
            status, body, _ = request(port, 'POST', '/clean_all_cache?_csrf=' + page_token,
                                      authority, browser_headers())
            expect(status == 403, 'browser write while pending: %d' % status)
            expect(b'generated at installation' in body, 'refusal must explain the rotation')
            # A browser write without any token is refused by the CSRF gate first.
            status, _, _ = request(port, 'POST', '/clean_all_cache', authority,
                                   browser_headers())
            expect(status == 403, 'untokened browser write: %d' % status)
            # Headerless automation is deliberately exempt.
            status, _, _ = request(port, 'POST', '/clean_all_cache', authority,
                                   {'Authorization': credential})
            expect(status not in (401, 403), 'headerless write while pending: %d' % status)
            # Rotating through the real native form is allowed and clears the gate.
            replacement = secrets.token_hex(32)
            payload = urlencode({'item': '6', 'user': user, 'password': replacement,
                                 'auth_type': 'basic', 'crypt': 'plain',
                                 'admin_ips': '127.0.0.1'}).encode('ascii')
            status, _, _ = request(port, 'POST', '/configsubmit?_csrf=' + page_token,
                                   authority,
                                   browser_headers({'Content-Type':
                                                    'application/x-www-form-urlencoded'}),
                                   payload)
            expect(status in (302, 303), 'password rotation redirect: %d' % status)
            expect(not pending.exists(), 'rotation must clear the reminder file')
            credential = 'Basic ' + base64.b64encode(
                (user + ':' + replacement).encode('ascii')).decode('ascii')
            # Tokens are bound to the credential snapshot: the page token issued
            # before the rotation must be reissued by reloading the page.
            status, _, _ = request(port, 'POST', '/clean_all_cache?_csrf=' + page_token,
                                   authority, browser_headers())
            expect(status == 403, 'pre-rotation token must not survive: %d' % status)
            status, body, _ = request(port, 'GET', '/config', authority, browser_headers())
            expect(status == 200, 'read after rotation: %d' % status)
            fresh = re.search(rb"var t='([^']+)'", body)
            expect(fresh is not None, 'rotated page must embed a new token')
            page_token = fresh.group(1).decode('ascii')
            status, _, _ = request(port, 'POST', '/clean_all_cache?_csrf=' + page_token,
                                   authority, browser_headers())
            expect(status == 200, 'browser write after rotation: %d' % status)
            # A stale reminder (password changed outside the form) must neither
            # block nor linger.
            pending.write_text(password, encoding='utf-8')
            status, _, _ = request(port, 'POST', '/clean_all_cache?_csrf=' + page_token,
                                   authority, browser_headers())
            expect(status == 200, 'stale reminder must not block: %d' % status)
            expect(not pending.exists(), 'stale reminder must be dropped')
            # The stale value must not have been treated as the live credential.
            status, _, _ = request(port, 'GET', '/config', authority,
                                   {'Authorization': 'Basic ' + base64.b64encode(
                                       (user + ':' + password).encode('ascii')).decode('ascii')})
            expect(status == 401, 'initial password must no longer authenticate: %d' % status)
            print('initial password regression: PASS (%d real HTTP checks)' % checks)
        finally:
            if proc is not None:
                stop_server(proc, executable)
    finally:
        # Windows may keep the copied executable locked for a moment after exit;
        # retry the removal instead of failing an otherwise passing run.
        for _ in range(20):
            try:
                shutil.rmtree(tmp)
                break
            except OSError:
                time.sleep(0.25)
        else:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == '__main__':
    main()
