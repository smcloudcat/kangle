"""Soak an isolated server through repeated virtual-host and listener reloads."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
import hashlib
import http.client
import http.server
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET

from manage_form_csrf_regression import request, start_server
from management_fixture import Management
from runtime_fixture import copy_server, stop_server

if sys.flags.optimize:
    raise SystemExit('reload regression requires Python assertions')

SOURCE = Path(__file__).resolve().parents[1]
LOCAL = '127.0.0.1'
STATIC = b'static site\n' * 1024
PAYLOAD = bytes(range(256)) * 256
CLIENTS = 12
WARMUP = 3


class Origin(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.count += 1
        if self.path.startswith('/hold/'):
            self.server.holding.set()
            if not self.server.release.wait(10):
                return
        body = self.path.encode('ascii') + PAYLOAD
        self.send_response(200)
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


if os.name == 'nt':
    import ctypes
    from ctypes import wintypes

    class Counters(ctypes.Structure):
        _fields_ = [('cb', wintypes.DWORD), ('faults', wintypes.DWORD),
                    ('peak', ctypes.c_size_t), ('working_set', ctypes.c_size_t),
                    ('other', ctypes.c_size_t * 6)]


def resources(proc):
    assert proc.poll() is None, ('server exited', proc.returncode)
    if sys.platform.startswith('linux'):
        base = Path('/proc') / str(proc.pid)
        fields = dict(line.split(':', 1) for line in (base / 'status').read_text().splitlines())
        return dict(rss_kib=int(fields['VmRSS'].split()[0]), handles=len(os.listdir(base / 'fd')))

    # Reuse the child handle owned by subprocess, without opening a new one.
    handle = wintypes.HANDLE(int(proc._handle))
    count, memory = wintypes.DWORD(), Counters()
    memory.cb = ctypes.sizeof(memory)
    if not ctypes.windll.kernel32.GetProcessHandleCount(handle, ctypes.byref(count)):
        raise ctypes.WinError()
    if not ctypes.windll.psapi.GetProcessMemoryInfo(handle, ctypes.byref(memory), memory.cb):
        raise ctypes.WinError()
    return dict(rss_kib=memory.working_set // 1024, handles=count.value)


def snapshot(proc, admin, clients):
    # info counts its own request. Wait only for pending close callbacks;
    # never substitute a process-wide handle count for live HTTP connections.
    deadline = time.monotonic() + 3
    while True:
        sample = resources(proc)
        info = admin.result('info')
        sample.update(connections=int(info['connect']) - 1, cache_count=int(info['cache_count']),
                      cache_mem_count=int(info['cache_mem_count']), thread_free=int(info['thread_free']))
        if sample['connections'] == clients:
            return sample
        assert sample['connections'] > clients and time.monotonic() < deadline, (clients, sample)
        time.sleep(.05)


def wait_for_cache(proc, admin, expected):
    started = time.monotonic()
    while True:
        idle = snapshot(proc, admin, 0)
        idle['wait_s'] = round(time.monotonic() - started, 3)
        if idle['cache_count'] == idle['cache_mem_count'] == expected:
            print('Cache after drain:', json.dumps(idle), flush=True)
            return idle
        assert idle['wait_s'] < 12, ('cache did not drain', expected, idle)
        time.sleep(.25)


def configure(root, template, front, admin, origin, uncached):
    # Keep the shipped routing and index settings. Never run a template's
    # original listeners, management credentials or external modules.
    config = ET.parse(SOURCE / template).getroot()
    for child in list(config):
        if child.tag in ('listen', 'admin', 'api', 'log', 'worker_thread'):
            config.remove(child)
    if template == 'test/control-config-smoke.xml':
        # The control fixture alone doesn't serve any static file type.
        ET.SubElement(config.find('vhs'), 'mime_type', ext='html', type='text/html')
    if uncached:
        cache = config.find('cache')
        if cache is None:
            cache = ET.SubElement(config, 'cache')
        cache.set('default', '0')
    ET.SubElement(config, 'worker_thread').text = '4'
    ET.SubElement(config, 'listen', ip=LOCAL, port=str(front), type='http')
    config.extend(ET.fromstring('<config>' + admin.xml + '</config>'))
    ET.SubElement(config, 'server', name='origin', host=LOCAL, port=str(origin), proto='http', life_time='0')
    ET.ElementTree(config).write(root / 'etc/config.xml', encoding='utf-8')
    (root / 'ext/proxy.xml').write_text('''<!--#start 150 -->
<config><vh name="proxy" doc_root="www" inherit="on" max_worker="4" max_queue="12">
<host>proxy.test</host><map path="/" extend="server:origin" confirm_file="0" allow_method="*"/>
</vh></config>''', encoding='utf-8')
    (root / 'www/index.html').write_bytes(STATIC)
    for site in ('blue', 'green'):
        (root / site).mkdir()
        (root / site / 'index.html').write_bytes(site.encode())


def exchange(client, host, path, expected):
    connection = client.sock
    client.request('GET', path, headers={'Host': host})
    with client.getresponse() as response:
        data = response.read()
        assert response.status == 200 and data == expected, (host, path, response.status, len(data), data[:260])
    assert client.sock and (connection is None or client.sock is connection), 'lost keep-alive'


def check_access_reloads(root, front, admin):
    site = root / 'access-site'
    site.mkdir()
    (site / 'index.html').write_bytes(b'access site')
    access = site / 'access.xml'
    extension = root / 'ext/access.xml'
    extension.write_text('''<!--#start 200 -->
<config><vh name="access" doc_root="access-site" inherit="on" access="access.xml">
<host>access.test</host>
</vh></config>''', encoding='utf-8')
    whm = '/core.whm?whm_call=reload&format=json'
    stamp = int(time.time()) + 600
    checks = 0

    def update(content):
        nonlocal stamp
        access.write_text(content, encoding='utf-8')
        stamp += 10
        os.utime(access, (stamp, stamp))

    def verify(success, expected):
        nonlocal checks
        whm_status, whm_body = admin.post(whm, {})
        result = str(json.loads(whm_body)['status'])
        native_status, native_body = admin.post('/reload', {})
        file_status, file_body = admin.post('/reload?file=%40vh%7Caccess_access', {})
        status, body, _ = request(front, 'GET', '/index.html', 'access.test')
        observed = dict(state=checks + 1, whm_http=whm_status, whm_result=result,
                        native_http=native_status, file_http=file_status, site_http=status)
        assert whm_status == 200 and (result == '200') == success, observed
        if not success:
            assert result.startswith('500 configuration reload failed'), observed
        assert native_status == (204 if success else 503), (observed, native_body[:200])
        assert file_status == (204 if success else 503), (observed, file_body[:200])
        assert status == expected, (observed, expected, body[:200])
        if expected == 200:
            assert body == b'access site', body[:200]
        assert request(front, 'GET', '/index.html', 'fallback.test')[:2] == (200, STATIC)
        checks += 1

    verify(True, 200)
    update('<config><request action="deny"/></config>')
    verify(True, 403)
    update('<config><request')
    verify(False, 403)
    assert b'keep its running config' in admin.server_log.read_bytes()
    update('<config><request action="allow"/></config>')
    verify(True, 200)
    update('<config><request')
    verify(False, 200)
    update('<config><request action="deny"/></config>')
    verify(True, 403)
    update('<!--#stop-->')
    verify(True, 200)
    access.unlink()
    access.mkdir()
    verify(False, 200)
    access.rmdir()
    update('<config><request action="deny"/></config>')
    verify(True, 403)
    access.unlink()
    verify(True, 200)
    access.mkdir()
    verify(False, 200)
    access.rmdir()
    # A missing access file stays registered, so a later first save is loaded.
    update('<config><request action="deny"/></config>')
    verify(True, 403)
    access.unlink()
    access.mkdir()
    verify(False, 403)
    access.rmdir()
    update('<config/>')
    verify(True, 200)
    extension.unlink()
    admin.submit(whm, {})
    assert admin.post('/reload', {})[0] == 204
    admin.submit('/core.whm?whm_call=clean_cache&format=json',
                 {'url': 'http://access.test/index.html'})
    print('PASS: %d access-file states, WHM/native reload results and last-known-good rules' % checks,
          flush=True)
    return checks


def cycle(index, root, front, dynamic, admin, origin, proc, pool, args):
    site = ('blue', 'green')[index % 2]
    host = 'site.test:%d' % dynamic
    path = root / 'etc/vh.d/site.xml'
    stamp = int(time.time()) + index * 10

    def reload(content, offset, active, success=True):
        if content is None:
            path.unlink()
        else:
            path.write_text(content, encoding='utf-8')
            os.utime(path, (stamp + offset, stamp + offset))
        admin.submit('/core.whm?whm_call=reload&format=json', {}, success=success)
        listeners = admin.result('get_listen')['listen']
        expected = [front, admin.port] + ([dynamic] if active else [])
        actual = sorted(int(item['port']) for item in listeners)
        assert actual == sorted(expected), (index, expected, actual)
        if not active:
            return
        # A reload need not evict a fresh cached URL. Observe it before
        # invalidation and require the current site's bytes on the same URL after.
        status, before, _ = request(dynamic, 'GET', '/index.html', host)
        assert status == 200 and before in (b'blue', b'green'), (index, status, before[:100])
        if args.uncached:
            assert before == site.encode(), (index, site, before)
            return False
        url = 'http://' + host + '/index.html'
        if index == 1:
            url = '3http://' + host + '/ind'
        admin.submit('/core.whm?whm_call=clean_cache&format=json', {'url': url})
        status, data, _ = request(dynamic, 'GET', '/index.html', host)
        assert (status, data) == (200, site.encode()), (index, site, status, data[:100])
        return before != data

    def proxy(client, target):
        exchange(client, 'proxy.test', target, target.encode() + PAYLOAD)

    with ExitStack() as stack:
        clients = [stack.enter_context(closing(http.client.HTTPConnection(LOCAL, front, timeout=12)))
                   for _ in range(CLIENTS)]
        for client in clients:
            exchange(client, 'fallback.test', '/index.html', STATIC)
        origin.holding.clear()
        origin.release.clear()
        pending = pool.submit(proxy, clients[0], '/hold/%d' % index)
        try:
            assert origin.holding.wait(5), 'request did not reach the origin'
            cached_previous = reload(f'''<!--#start 200 -->
<config><vh name="site" doc_root="{site}" inherit="on"><host>site.test</host>
<bind>{LOCAL}:{dynamic}</bind></vh></config>''', 0, True)
            if index == 0:
                reload('<config><vh', 2, True, success=False)
                assert b'keep its running config' in admin.server_log.read_bytes()
            opened = snapshot(proc, admin, CLIENTS)
            assert not pending.done(), 'in-flight response ended during reload'
        finally:
            origin.release.set()
        pending.result(timeout=12)
        for i, client in enumerate(clients):
            proxy(client, '/proxy/%d/%d' % (index, i))
        time.sleep(args.delay)
        reload('<!--#stop-->' if index % 2 == 0 else None, 4, False)
        for client in clients:
            exchange(client, 'fallback.test', '/index.html', STATIC)
        # Exercise both removal paths on the wire during warm-up. On Windows
        # a refused connect can take seconds even on loopback.
        if index < 2:
            try:
                with socket.create_connection((LOCAL, dynamic), timeout=5):
                    raise AssertionError(('listener still accepts connections', index, dynamic))
            except ConnectionRefusedError:
                pass
    assert origin.count == (index + 1) * (CLIENTS + 1), (index, origin.count)
    return opened, cached_previous


def run(args, root, origin):
    for directory in ('bin', 'etc', 'etc/vh.d', 'ext', 'www', 'tmp', 'var', 'log'):
        (root / directory).mkdir()
    binary = copy_server(str(args.binary), str(root / 'bin'))
    with ExitStack() as ports:
        def reserve():
            sock = ports.enter_context(socket.socket())
            sock.bind((LOCAL, 0))
            return sock.getsockname()[1]

        front, dynamic, manage = reserve(), reserve(), reserve()
        admin = Management(root, manage)
        configure(root, args.template, front, admin, origin.server_port, args.uncached)
    files = (root / 'etc/config.xml', root / 'ext/proxy.xml')
    original = [path.read_bytes() for path in files]
    proc = start_server(binary, root)
    started = time.monotonic()
    samples = []
    try:
        admin.wait_ready(proc)
        access_reload_checks = check_access_reloads(root, front, admin)
        with ThreadPoolExecutor(max_workers=1) as pool:
            for index in range(WARMUP + args.cycles):
                opened, cached_previous = cycle(index, root, front, dynamic, admin, origin, proc, pool, args)
                time.sleep(.1)
                drained = snapshot(proc, admin, 0)
                if index < WARMUP - 1:
                    continue
                if index == WARMUP - 1:
                    baseline = drained
                # Socket close callbacks can finish on a different selector.
                deadline = time.monotonic() + 3
                while drained['handles'] > baseline['handles'] + 2 and time.monotonic() < deadline:
                    time.sleep(.05)
                    drained = snapshot(proc, admin, 0)
                number = index - WARMUP + 1
                sample = dict(cycle=number, elapsed_s=round(time.monotonic() - started, 3),
                              opened=opened, drained=drained, cached_previous=cached_previous)
                samples.append(sample)
                if number % 20 == 0 or number == args.cycles:
                    print(json.dumps(sample), flush=True)
                assert opened['handles'] >= drained['handles'] + CLIENTS, sample
                assert drained['handles'] <= baseline['handles'] + 2, sample
                assert drained['rss_kib'] <= baseline['rss_kib'] + 8192, sample
        # Only the sites' two index pages are cacheable. Check targeted
        # purges before any regex purge can trigger another cleanup scan.
        idle = wait_for_cache(proc, admin, 0 if args.uncached else 2)
        if not args.uncached:
            # fallback was served last, behind the other live entry in LRU order.
            admin.submit('/core.whm?whm_call=clean_cache&format=json',
                         {'url': '1^http://fallback[.]test(:[0-9]+)?/index[.]html$'})
            wait_for_cache(proc, admin, 1)
        assert [path.read_bytes() for path in files] == original
    finally:
        stop_server(proc, binary)
        proc._kangle_log.close()
    assert proc.returncode == 0, proc.returncode
    return dict(template=args.template, binary_sha256=hashlib.sha256(Path(binary).read_bytes()).hexdigest(),
                platform=sys.platform, handles='process handles' if os.name == 'nt' else 'file descriptors',
                warmup=WARMUP, cycles=args.cycles, delay=args.delay, clients=CLIENTS, uncached=args.uncached,
                static_requests=2 * CLIENTS * args.cycles, proxy_requests=(CLIENTS + 1) * args.cycles,
                dynamic_requests=(1 if args.uncached else 2) * args.cycles, reloads=2 * args.cycles,
                access_reload_checks=access_reload_checks,
                cached_previous=sum(sample['cached_previous'] for sample in samples[1:]), idle=idle, samples=samples)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('binary', type=Path)
    parser.add_argument('--template', choices=('etc/config-default.xml', 'test/control-config-smoke.xml'),
                        default='etc/config-default.xml')
    parser.add_argument('--cycles', type=int, default=6)
    parser.add_argument('--uncached', action='store_true', help='disable default caching and require fresh bytes immediately')
    parser.add_argument('--delay', type=float, default=.05, help='seconds to hold clients before removal')
    parser.add_argument('--output', type=Path, help='write metrics only, not the temporary configuration')
    args = parser.parse_args()
    if not (sys.platform.startswith('linux') or os.name == 'nt'):
        parser.error('requires Linux /proc or Windows process counters')
    if args.cycles < 1 or not 0 <= args.delay <= 3:
        parser.error('expected positive cycles and delay in [0, 3]')
    args.binary = args.binary.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix='kangle-reload-') as tmp, http.server.HTTPServer((LOCAL, 0), Origin) as origin:
        origin.count = 0
        origin.holding, origin.release = threading.Event(), threading.Event()
        thread = threading.Thread(target=origin.serve_forever, daemon=True)
        thread.start()
        try:
            result = run(args, Path(tmp), origin)
        finally:
            origin.release.set()
            origin.shutdown()
            thread.join()
    if args.output:
        args.output.write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
    print('PASS: %d measured cycles, keep-alive, in-flight proxy, listener add/remove and drain' % args.cycles)


if __name__ == '__main__':
    main()
