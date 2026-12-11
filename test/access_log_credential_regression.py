#!/usr/bin/env python3
"""Credential-bearing query parameters must not be written to the access log.

Run: python test/access_log_credential_regression.py /path/to/kangle[.exe]

The management pages append the CSRF token to every form action URL, so the
token is a genuine query parameter on the wire. That is by design (the token has
to travel somewhere), but the access log used to copy the query verbatim, which
put a live 50-minute browser write credential into a file that gets rotated,
shipped and archived. The same builder is the single place every request line is
assembled, so masking there covers normal, virtual-host and management requests.

Checked here, against a real server and a real access log:
  * a POST whose query carries a page token logs `_csrf=***`, never the token;
  * an unrelated parameter in the same query is logged verbatim, so the masking
    is not a blanket "drop the query";
  * `password` is masked the same way and its neighbours survive;
  * the log line still identifies the request (method, path) - masking must not
    turn the access log into a placeholder.

Uses a private temporary installation, a dynamic loopback port and throwaway
credentials; it never touches an installed configuration. It does not claim
Referer, browser-history or module-variable exposure of the same token.
"""
import base64
import http.client
import os
import pathlib
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import time

from runtime_fixture import copy_server, stop_server


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def request(port, method, target, authority, credential, referer=None):
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
    try:
        conn.putrequest(method, target, skip_host=True)
        conn.putheader('Host', authority)
        conn.putheader('Connection', 'close')
        conn.putheader('Origin', 'http://' + authority)
        conn.putheader('Authorization', credential)
        if referer is not None:
            conn.putheader('Referer', referer)
        conn.endheaders()
        response = conn.getresponse()
        response.read()
        return response.status
    finally:
        conn.close()


def wait_for_log(path, needle, deadline):
    """The logger buffers; wait until the line we care about is on disk."""
    text = ''
    while time.time() < deadline:
        if path.is_file():
            text = path.read_text(encoding='utf-8', errors='replace')
            if needle in text:
                return text
        time.sleep(0.05)
    return text


def main():
    if len(sys.argv) != 2:
        print(__doc__.strip().splitlines()[2])
        return 2
    binary = os.path.abspath(sys.argv[1])
    if not os.path.isfile(binary):
        print('not a file: ' + binary)
        return 2
    root = tempfile.mkdtemp(prefix='kangle-access-log-')
    proc = None
    checks = [0]

    def check(condition, message):
        if not condition:
            raise AssertionError(message)
        checks[0] += 1
        print('PASS: ' + message, flush=True)

    try:
        for directory in ('bin', 'etc', 'ext', 'var', 'tmp', 'log', 'www', 'webadmin'):
            os.makedirs(os.path.join(root, directory))
        server = copy_server(binary, os.path.join(root, 'bin'))
        port = free_port()
        log_path = os.path.join(root, 'var', 'access.log')
        user = 'log_probe'
        password = secrets.token_hex(16)
        config = os.path.join(root, 'etc', 'config.xml')
        with open(config, 'w', encoding='utf-8') as handle:
            handle.write('''<config access_log="%s"><worker_thread>2</worker_thread><auth_delay>0</auth_delay>
<listen ip="127.0.0.1" port="%d" type="manage"/>
<admin user="%s" password="%s" auth_type="basic" crypt="plain" admin_ips="127.0.0.1"/>
<cache default="0" memory="0" disk="0"/>
<request action="allow"/><response action="allow"/>
</config>''' % (log_path.replace(os.sep, '/'), port, user, password))
        log = open(os.path.join(root, 'console.log'), 'wb')
        proc = subprocess.Popen([server, '-n', '-g'], stdout=log, stderr=log)
        authority = 'localhost:%d' % port
        credential = 'Basic ' + base64.b64encode(
            (user + ':' + password).encode('ascii')).decode('ascii')
        deadline = time.monotonic() + 15
        while True:
            try:
                with socket.create_connection(('127.0.0.1', port), timeout=.2):
                    break
            except OSError:
                if proc.poll() is not None:
                    raise AssertionError('server exited before readiness')
                if time.monotonic() >= deadline:
                    raise AssertionError('management listener did not start')
                time.sleep(0.05)

        # A page token is bound to the credential snapshot, so it must come from
        # the served page rather than being invented.
        page = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        page.putrequest('GET', '/config', skip_host=True)
        page.putheader('Host', authority)
        page.putheader('Connection', 'close')
        page.putheader('Origin', 'http://' + authority)
        page.putheader('Authorization', credential)
        page.endheaders()
        response = page.getresponse()
        body = response.read()
        page.close()
        check(response.status == 200, 'management page served')
        match = re.search(rb"var t='([^']+)'", body)
        check(match is not None, 'page embeds a CSRF token')
        token = match.group(1).decode('ascii')

        status = request(port, 'POST',
                         '/clean_all_cache?_csrf=' + token + '&note=visible',
                         authority, credential)
        check(status == 200, 'browser write carrying the token is accepted: %d' % status)
        status = request(port, 'POST', '/clean_all_cache?password=hunter2&q=1',
                         authority, credential)
        check(status in (200, 403), 'second probe answered: %d' % status)
        # A same-origin Referer repeats the form action URL, token included; the
        # referer column is the second place the same value used to be logged.
        status = request(port, 'POST', '/clean_all_cache?_csrf=' + token,
                         authority, credential,
                         referer='http://%s/clean_all_cache?_csrf=%s&page=2'
                                 % (authority, token))
        check(status == 200, 'browser write with a token-bearing referer: %d' % status)

        text = wait_for_log(pathlib.Path(log_path), 'clean_all_cache', time.time() + 10)
        check(text != '', 'access log received entries')
        check(token not in text, 'the CSRF token never reaches the access log')
        check('_csrf=***' in text, 'the token parameter is logged as _csrf=***')
        check('note=visible' in text,
              'an unrelated parameter in the same query is still logged verbatim')
        check('password=***' in text, 'a password parameter is masked the same way')
        check('hunter2' not in text, 'the password value never reaches the access log')
        check('q=1' in text, 'the parameter next to a masked one survives')
        line = [l for l in text.splitlines() if '_csrf=***' in l]
        check(line and 'POST' in line[0] and '/clean_all_cache' in line[0],
              'the masked line still identifies method and path')
        check('_csrf=***&page=2' in text,
              'the referer column masks the token and keeps the next parameter')
        check(('http://%s/clean_all_cache?_csrf=***&page=2' % authority) in text,
              'the referer keeps its host and path')
        check(proc.poll() is None, 'server stayed up')
        print('access log credential regression: %d checks passed' % checks[0])
        return 0
    finally:
        if proc is not None:
            stop_server(proc, server)


if __name__ == '__main__':
    sys.exit(main())
