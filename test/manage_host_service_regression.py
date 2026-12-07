#!/usr/bin/env python3
"""Real HTTP management passwordless-Host acceptance checks.

Usage: python test/manage_host_service_regression.py /absolute/path/to/kangle
Run against a freshly built server containing the Host policy fix. Uses a
private temporary installation, a dynamic loopback-only listener and random
throwaway credentials; never modifies an existing installation. This checks
IPv6 authority parsing over an IPv4 transport, not an IPv6 listener. It does
not claim general DNS rebinding, proxy identity or CSRF-token coverage.
"""
import base64
import http.client
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from runtime_fixture import copy_server, stop_server


def request(port, host, path='/config', authorization=None, target=None):
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
    try:
        # Keep the connection destination independent from the test authority.
        conn.putrequest('GET', target or path, skip_host=True)
        conn.putheader('Host', host)
        conn.putheader('Connection', 'close')
        if authorization:
            conn.putheader('Authorization', authorization)
        conn.endheaders()
        response = conn.getresponse()
        response.read()
        return response.status
    finally:
        conn.close()


def main():
    # Assertions are the acceptance oracle: optimization must never turn a
    # failing security probe into a successful run, even with an invalid binary.
    if sys.flags.optimize:
        raise SystemExit('management Host service regression refuses optimized Python (-O/PYTHONOPTIMIZE)')
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    binary = str(Path(sys.argv[1]).resolve(strict=True))
    with tempfile.TemporaryDirectory(prefix='kangle-manage-host-') as tmp:
        root = Path(tmp)
        for name in ('etc', 'ext', 'bin', 'var', 'tmp', 'log', 'www', 'webadmin'):
            (root / name).mkdir()
        with socket.socket() as reserve:
            reserve.bind(('127.0.0.1', 0))
            port = reserve.getsockname()[1]
        user, password = 'host_probe', secrets.token_hex(24)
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
        try:
            with (root / 'console.log').open('wb') as log:
                proc = subprocess.Popen([executable, '-n', '-g'], stdout=log, stderr=log)
            # Bounded readiness checks, not a retry of failing security cases.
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

            def expect(host, status, path='/config', auth=None, target=None):
                nonlocal checks
                actual = request(port, host, path, auth, target)
                # Never include headers/config/body (which may contain secrets).
                assert actual == status, 'host=%r path=%r: status %d expected %d' % (
                    host, path, actual, status)
                checks += 1

            for host in ('localhost', 'LOCALHOST', '127.0.0.1', '[::1]'):
                authority = '%s:%d' % (host, port)
                expect(authority, 200)
                expect(authority, 404, '/missing-management-route')
            for host in ('evil.test', 'admin.proxy.test', 'localhost.evil.test',
                         'localhost.', '127.0.0.1.evil.test', '127.1',
                         '2130706433', '0x7f000001', '[::ffff:127.0.0.1]'):
                authority = '%s:%d' % (host, port)
                expect(authority, 401)
                expect(authority, 200, auth=credential)
                expect(authority, 404, '/missing-management-route', credential)
            # Absolute-form's authority must not be hidden by a local Host.
            local = 'localhost:%d' % port
            evil = 'evil.test:%d' % port
            expect(evil, 401, target='http://%s/config' % evil)
            expect(evil, 200, auth=credential, target='http://%s/config' % evil)
            # The real parser rejects inconsistent authorities by closing the
            # connection (some transports may emit 400). Never count auth/routing
            # success as a valid rejection of an inconsistent request.
            try:
                status = request(port, local, target='http://%s/config' % evil)
            except http.client.RemoteDisconnected:
                status = 400
            assert status == 400, 'inconsistent absolute authority was not rejected'
            checks += 1
            print('management Host service regression: PASS (%d real HTTP checks)' % checks)
        finally:
            if proc is not None:
                stop_server(proc, executable)


if __name__ == '__main__':
    main()
