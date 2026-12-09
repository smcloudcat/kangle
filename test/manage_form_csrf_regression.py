#!/usr/bin/env python3
"""Real-server checks for CSRF tokens on the native management forms.

Usage: python test/manage_form_csrf_regression.py /absolute/path/to/kangle
Uses a private temporary installation, a dynamic loopback listener, throwaway
basic credentials and no external network access.

What is proven here:
  * a native management page embeds the shared helper and a token
  * a browser-originated POST without a token, or with a forged one, is refused
    before dispatch and carries the replay marker header
  * the same POST with the page token in the action query succeeds
  * the console header token still works
  * headerless automation (no Origin/Referer/Sec-Fetch-Site) is unaffected
  * reads are unaffected
  * the token field never reaches the stored configuration

Not proven: browser behaviour, script-disabled clients, and console UI flows.
The helper rewrites form actions in script, so a browser with scripts disabled
cannot submit these forms by design (fail closed).
"""
import base64
import http.client
import pathlib
import re
import secrets
import socket
import sys
import tempfile
from urllib.parse import urlencode
from runtime_fixture import copy_server, stop_server

if sys.flags.optimize:
    raise SystemExit('manage form CSRF regression refuses optimized Python (-O/PYTHONOPTIMIZE)')


def request(port, method, path, host, headers=None, body=None):
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=10)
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
    tmp = tempfile.mkdtemp(prefix='kangle-form-csrf-')
    proc = None
    try:
        root = pathlib.Path(tmp)
        for name in ('etc', 'ext', 'bin', 'var', 'tmp', 'log', 'www', 'webadmin'):
            (root / name).mkdir()
        with socket.socket() as reserve:
            reserve.bind(('127.0.0.1', 0))
            port = reserve.getsockname()[1]
        user = 'csrf_probe'
        password = secrets.token_hex(24)
        config = root / 'etc' / 'config.xml'
        config.write_text('''<config><worker_thread>2</worker_thread><auth_delay>0</auth_delay>
<listen ip="127.0.0.1" port="%d" type="manage"/>
<admin user="%s" password="%s" auth_type="basic" crypt="plain" admin_ips="127.0.0.1"/>
<lang>cn</lang>
<cache default="0" memory="0" disk="0"/>
<request action="allow"/><response action="allow"/>
</config>''' % (port, user, password), encoding='utf-8')
        executable = copy_server(binary, str(root / 'bin'))
        authority = 'localhost:%d' % port
        origin = 'http://localhost:%d' % port
        credential = 'Basic ' + base64.b64encode(
            (user + ':' + password).encode('ascii')).decode('ascii')
        auth = {'Authorization': credential}
        checks = 0

        def check(condition, label, detail=''):
            nonlocal checks
            if not condition:
                raise AssertionError('%s%s' % (label, (': ' + str(detail)) if detail != '' else ''))
            checks += 1

        proc = start_server(executable, root)
        wait_for_port(port)

        status, page, _ = request(port, 'GET', '/config', authority, dict(auth))
        check(status == 200, 'GET /config', status)
        text = page.decode('utf-8', 'replace')
        check('_csrf=' in text and 'HTMLFormElement' in text, 'page helper emitted')
        match = re.search(r"var t='([^']+)'", text)
        check(match is not None, 'page token present')
        token = match.group(1)
        check(re.fullmatch(r'\d+\.[0-9a-f]+\.[0-9a-f]+', token) is not None,
              'page token shape', token)

        body = urlencode({'lang': 'en'}).encode('ascii')
        post_headers = dict(auth)
        post_headers['Origin'] = origin
        post_headers['Content-Type'] = 'application/x-www-form-urlencoded'

        status, _, headers = request(port, 'POST', '/changelang', authority,
                                    post_headers, body)
        check(status == 403, 'browser POST without token refused', status)
        check(headers.get('x-kangle-csrf-rejected') == '1', 'replay marker', headers)

        status, _, _ = request(port, 'POST', '/changelang?_csrf=forged', authority,
                               post_headers, body)
        check(status == 403, 'forged token refused', status)
        check('<lang>en</lang>' not in config.read_text(encoding='utf-8'),
              'refused request did not write configuration')

        status, _, _ = request(port, 'POST', '/changelang?_csrf=' + token, authority,
                               post_headers, body)
        check(status in (200, 302), 'page token accepted', status)
        stored = config.read_text(encoding='utf-8')
        check('<lang>en</lang>' in stored, 'token-bound write applied', stored[:400])
        check('_csrf' not in stored, 'token never persisted', stored[:400])

        # The console path: header token, no query field.
        body2 = urlencode({'lang': 'cn'}).encode('ascii')
        header_headers = dict(post_headers)
        header_headers['X-CSRF-Token'] = token
        status, _, _ = request(port, 'POST', '/changelang', authority,
                               header_headers, body2)
        check(status in (200, 302), 'header token accepted', status)
        check('<lang>cn</lang>' in config.read_text(encoding='utf-8'),
              'header-token write applied')

        # Headerless automation keeps working without any token.
        auto_headers = {'Authorization': credential,
                        'Content-Type': 'application/x-www-form-urlencoded'}
        status, _, _ = request(port, 'POST', '/changelang', authority, auto_headers, body)
        check(status in (200, 302), 'headerless automation unaffected', status)

        # Cross-origin is still refused before any token consideration.
        cross = dict(auth)
        cross['Origin'] = 'http://localhost:1'
        status, _, _ = request(port, 'POST', '/changelang?_csrf=' + token, authority,
                               cross, body)
        check(status == 403, 'cross-origin refused even with token', status)

        # Reads are not token-bound.
        status, _, _ = request(port, 'GET', '/config', authority,
                              {'Authorization': credential, 'Origin': origin})
        check(status == 200, 'same-origin read unaffected', status)

        # Real browsers label address-bar/bookmark navigation as "none".
        status, _, _ = request(port, 'GET', '/config', authority,
                               dict(auth, **{'Sec-Fetch-Site': 'none'}))
        check(status == 200, 'direct configuration navigation allowed', status)
        status, _, _ = request(port, 'GET', '/config', authority,
                               dict(auth, **{'Sec-Fetch-Site': 'none',
                                             'Origin': 'http://localhost:1'}))
        check(status == 403, 'direct navigation cannot mask hostile origin', status)
        status, _, _ = request(port, 'POST', '/changelang?_csrf=' + token, authority,
                               dict(auth, **{'Sec-Fetch-Site': 'none',
                                             'Content-Type': 'application/x-www-form-urlencoded'}), body)
        check(status == 403, 'none metadata never exempts writes', status)

        # /reboot renders an immediate inline submit to /reboot_submit; merely
        # fetching it does not reboot the server. The helper must precede it.
        status, reboot_page, _ = request(port, 'POST', '/reboot?_csrf=' + token,
                                        authority, post_headers, b'')
        check(status == 200, 'reboot confirmation page rendered', status)
        reboot_text = reboot_page.decode('utf-8', 'replace')
        helper_pos = reboot_text.find('HTMLFormElement.prototype')
        submit_pos = reboot_text.find("document.getElementById('reboot_submit').submit()")
        check(0 <= helper_pos < submit_pos,
              'CSRF helper installed before parser-time submit')

        print('manage form CSRF: %d checks passed' % checks)
        return 0
    finally:
        if proc is not None:
            stop_server(proc, executable)
            log = getattr(proc, '_kangle_log', None)
            if log is not None:
                log.close()
        import shutil
        import time
        for _ in range(20):
            try:
                shutil.rmtree(tmp)
                break
            except OSError:
                time.sleep(0.25)
        else:
            shutil.rmtree(tmp, ignore_errors=True)


def start_server(executable, root):
    import subprocess
    log = open(str(root / 'console.log'), 'wb')
    proc = subprocess.Popen([str(executable), '-n', '-g'], cwd=str(root),
                            stdout=log, stderr=log)
    proc._kangle_log = log  # closed by stop_server's caller
    return proc


def wait_for_port(port):
    import time
    deadline = time.time() + 20
    while time.time() < deadline:
        try:
            with socket.create_connection(('127.0.0.1', port), timeout=0.5):
                return
        except OSError:
            time.sleep(0.1)
    raise AssertionError('management port did not open')


if __name__ == '__main__':
    raise SystemExit(main())
