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
import argparse
import base64
import http.client
import json
import pathlib
import re
import secrets
import select
import socket
import sys
import tempfile
import time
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


def split_rejection_probe(port, authority, credential, scenario, deadline_seconds=3.0):
    """One POST, never retried; a reset is a failure even after readable headers.

    Headers and body are separate socket writes. Delayed-body cases use an
    event wait, not a sleep/retry loop. Expect clients never send a body
    before a 100 response (and can receive a final refusal instead).
    """
    import io

    started = time.perf_counter()
    deadline = started + deadline_seconds
    framing, body, expect, body_delay = scenario
    lines = ['POST /changelang HTTP/1.1', 'Host: ' + authority,
             'Authorization: ' + credential, 'Origin: http://' + authority,
             'Content-Type: application/x-www-form-urlencoded', 'Connection: close']
    lines.extend(framing)
    if expect:
        lines.append('Expect: 100-continue')
    wire = ('\r\n'.join(lines) + '\r\n\r\n').encode('ascii')
    raw = bytearray()
    transport = 'deadline'
    body_sent = False
    error = None
    sock = None
    try:
        sock = socket.create_connection(('127.0.0.1', port), timeout=deadline_seconds)
        sock.settimeout(max(0.001, deadline - time.perf_counter()))
        sock.sendall(wire)
        send_at = time.perf_counter() + body_delay if body is not None and not expect else None
        while time.perf_counter() < deadline:
            now = time.perf_counter()
            if send_at is not None and now >= send_at:
                sock.settimeout(max(0.001, deadline - now))
                sock.sendall(body)
                body_sent = True
                send_at = None
            wait_until = min(deadline, send_at) if send_at is not None else deadline
            readable, _, _ = select.select([sock], [], [], max(0, wait_until - time.perf_counter()))
            if not readable:
                continue
            sock.settimeout(max(0.001, deadline - time.perf_counter()))
            block = sock.recv(65536)
            if not block:
                transport = 'EOF'
                break
            raw.extend(block)
            # An Expect client waits for the final rejection, not a timer-based
            # fallback upload. An actual interim 100 permits exactly one upload.
            if expect and not body_sent and b'HTTP/1.1 100 ' in raw and body is not None:
                sock.sendall(body)
                body_sent = True
    except ConnectionResetError as exc:
        transport, error = 'reset', str(exc)
    except (socket.timeout, TimeoutError) as exc:
        transport, error = 'deadline', str(exc)
    except OSError as exc:
        transport, error = 'socket-error', str(exc)
    finally:
        if sock is not None:
            sock.close()

    class BufferedSocket:
        def makefile(self, mode):
            return io.BytesIO(raw)

    status, headers, payload, complete = None, {}, b'', False
    try:
        response = http.client.HTTPResponse(BufferedSocket())
        response.begin()
        status = response.status
        headers = dict((k.lower(), v) for k, v in response.getheaders())
        payload = response.read()
        # A close-delimited message requires a clean EOF, not a deadline/reset.
        complete = (not response.will_close or 'content-length' in headers or
                    response.chunked or transport == 'EOF')
    except (http.client.HTTPException, OSError, ValueError) as exc:
        error = error or str(exc)
    passed = (status == 403 and complete and transport == 'EOF' and
              headers.get('x-kangle-csrf-rejected') == '1')
    return {'status': status, 'transport': transport, 'complete': complete,
            'marker': headers.get('x-kangle-csrf-rejected'),
            'elapsed_seconds': round(time.perf_counter() - started, 4),
            'body_sent': body_sent, 'response_bytes': len(raw),
            'payload_bytes': len(payload), 'passed': passed, 'error': error}


def run_split_rejection(port, authority, credential, repeats):
    scenarios = [
        ('small-cl-split', (['Content-Length: 7'], b'lang=en', False, 0)),
        ('small-cl-delayed', (['Content-Length: 7'], b'lang=en', False, 0.15)),
        ('large-cl-64k-split', (['Content-Length: 65536'], b'x' * 65536, False, 0)),
        ('expect-100-wait-final', (['Content-Length: 7'], b'lang=en', True, 0)),
        ('chunked-split', (['Transfer-Encoding: chunked'], b'7\r\nlang=en\r\n0\r\n\r\n', False, 0)),
        ('huge-cl-no-body', (['Content-Length: 1073741824'], None, False, 0)),
        ('incomplete-body', (['Content-Length: 7'], b'lang=', False, 0)),
    ]
    failures = 0
    for name, scenario in scenarios:
        for attempt in range(1, repeats + 1):
            result = split_rejection_probe(port, authority, credential, scenario)
            result.update(scenario=name, attempt=attempt)
            print('split rejection: ' + json.dumps(result, sort_keys=True), flush=True)
            failures += not result['passed']
    print('split rejection: %d/%d passed' % (len(scenarios) * repeats - failures,
                                             len(scenarios) * repeats))
    return 1 if failures else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('binary')
    parser.add_argument('--split-rejection', action='store_true',
                        help='run only bounded raw-socket split-upload refusal checks')
    parser.add_argument('--split-repeats', type=int, default=3,
                        help='independent POST samples per split scenario (default: 3)')
    args = parser.parse_args()
    if not 1 <= args.split_repeats <= 20:
        parser.error('--split-repeats must be between 1 and 20')
    binary = str(pathlib.Path(args.binary).resolve(strict=True))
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

        if args.split_rejection:
            return run_split_rejection(port, authority, credential, args.split_repeats)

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
