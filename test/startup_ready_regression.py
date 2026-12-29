"""Exercise the first successful TCP connections, before waiting for the startup log."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import http.client
from pathlib import Path
import socket
import sys
import tempfile
import time

from manage_form_csrf_regression import request, start_server
from management_fixture import Management
from runtime_fixture import copy_server, stop_server

if sys.flags.optimize:
    raise SystemExit('startup regression requires Python assertions')


def first_response(proc, port):
    deadline = time.monotonic() + 15
    while True:
        try:
            client = socket.create_connection(('127.0.0.1', port), timeout=.05)
            break
        except (ConnectionRefusedError, socket.timeout):
            if proc.poll() is not None or time.monotonic() >= deadline:
                raise
            time.sleep(.001)
    # Never retry a request, even if the server closes without a response.
    with client:
        client.settimeout(10)
        client.sendall(b'GET /index.html HTTP/1.1\r\nHost: ready.test\r\nConnection: close\r\n\r\n')
        with http.client.HTTPResponse(client) as response:
            response.begin()
            return response.status, response.read()


def run(binary, root):
    for name in ('etc', 'ext', 'bin', 'var', 'tmp', 'log', 'www'):
        (root / name).mkdir()
    executable = copy_server(str(binary), str(root / 'bin'))
    expected = (200, b'late vhost ready')
    (root / 'www/index.html').write_bytes(expected[1])
    with socket.socket() as first, socket.socket() as second, socket.socket() as bound, socket.socket() as manage:
        for sock in (first, second, bound, manage):
            sock.bind(('127.0.0.1', 0))
        probe, blocker = sorted((first, second), key=lambda sock: sock.getsockname()[1])
        port, busy = probe.getsockname()[1], blocker.getsockname()[1]
        dynamic = bound.getsockname()[1]
        admin = Management(root, manage.getsockname()[1], log_level=4)
        (root / 'etc/config.xml').write_text(f'''<config><worker_thread>4</worker_thread>
{admin.xml}
<cache default="0" memory="0" disk="0"/>
<request action="allow"/><response action="allow"/>
<vhs><mime_type ext="html" type="text/plain"/></vhs></config>''', encoding='utf-8')
        (root / 'ext/listener.xml').write_text(f'''<!--#start 150 -->
<config><listen ip="127.0.0.1" port="{port}" type="http"/></config>''', encoding='utf-8')
        (root / 'ext/second.xml').write_text(f'''<!--#start 200 -->
<config><listen ip="127.0.0.1" port="{busy}" type="http"/></config>''', encoding='utf-8')
        (root / 'ext/late.xml').write_text(f'''<!--#start 300 -->
<config><vh name="late" doc_root="www" inherit="on"><host>ready.test</host></vh>
<vh name="bound" doc_root="www" inherit="on"><host>bound.test</host>
<bind>127.0.0.1:{dynamic}</bind></vh></config>''', encoding='utf-8')

        # Exercise the server's normal second-port bind retry. It yields the
        # configuration fiber, so even a single selector can serve the probe.
        blocker.listen()
        for sock in (probe, bound, manage):
            sock.close()
        proc = start_server(executable, root)
        try:
            with ThreadPoolExecutor(max_workers=8) as pool:
                pending = [pool.submit(first_response, proc, port) for _ in range(8)]
                wait(pending, timeout=1, return_when=FIRST_COMPLETED)
                blocker.close()
                replies = [task.result() for task in pending]
            admin.wait_ready(proc)
            check_responses(root, admin, replies, port, busy, dynamic, expected)
        finally:
            stop_server(proc, executable)
            proc._kangle_log.close()
    print('PASS: first responses, unknown host, dynamic bind and new listener on reload')


def check_responses(root, admin, replies, port, busy, dynamic, expected):
    control = request(port, 'GET', '/index.html', 'ready.test')[:2]
    assert control == expected, control
    print('Startup statuses:', [status for status, _ in replies], 'after startup:', control[0])
    for status, body in replies:
        assert (status, body) == expected, (status, body[:260])
    # Check ordering even when a slow client misses the startup window.
    log = admin.server_log.read_bytes()
    late = log.index(b'late.xml] index=[300]')
    for listener in (port, busy, dynamic, admin.port):
        marker = ('listen server on 127.0.0.1:%d [success]' % listener).encode()
        assert log.index(marker) > late, marker
    assert request(port, 'GET', '/index.html', 'unknown.test')[0] == 400
    assert request(busy, 'GET', '/index.html', 'ready.test')[:2] == expected
    assert request(dynamic, 'GET', '/index.html', 'bound.test')[:2] == expected
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        extra = sock.getsockname()[1]
    (root / 'ext/extra.xml').write_text(f'''<!--#start 400 -->
<config><listen ip="127.0.0.1" port="{extra}" type="http"/></config>''', encoding='utf-8')
    admin.submit('/core.whm?whm_call=reload&format=json', {})
    for listener in (port, extra):
        assert request(listener, 'GET', '/index.html', 'ready.test')[:2] == expected


if __name__ == '__main__':
    with tempfile.TemporaryDirectory(prefix='kangle-startup-') as tmp:
        run(Path(sys.argv[1]).resolve(strict=True), Path(tmp))
