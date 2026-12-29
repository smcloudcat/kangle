"""Exercise queue deadlines, accounting, refusal and handoff on loopback."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
import http.client
import http.server
import os
from pathlib import Path
import socket
import struct
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET

from manage_form_csrf_regression import request, start_server
from management_fixture import Management
from runtime_fixture import copy_server, stop_server

if sys.flags.optimize:
    raise SystemExit('queue regression requires Python assertions')

FIN_BODY = bytes(range(256)) * 1024


class Origin(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.paths.append(self.path)
        if self.path.startswith('/hold'):
            self.server.holding.set()
            self.server.release.wait(20)
            if self.path in ('/hold-stop', '/hold-abort'):
                return
        body = FIN_BODY if self.path.startswith('/hold-direct-') else b'ok'
        self.send_response(200)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def direct_fin(port, origin, monitor):
    # Keep the origin blocked until after FIN, independently of the VH queue.
    for phase in ('sent', 'upstream'):
        path = '/hold-direct-' + phase
        origin.holding.clear()
        origin.release.clear()
        with closing(http.client.HTTPConnection('127.0.0.1', port, timeout=8)) as client:
            try:
                client.request('GET', path, headers={'Host': 'direct.test', 'Connection': 'close'})
                if phase == 'upstream':
                    assert origin.holding.wait(3), origin.paths
                client.sock.shutdown(socket.SHUT_WR)
                assert origin.holding.wait(3) and origin.paths[-1] == path, origin.paths
                time.sleep(.2)
            finally:
                origin.release.set()
            with client.getresponse() as response:
                assert response.status == 200, response.status
                assert response.read() == FIN_BODY, phase
        print('PASS: unqueued FIN at %s, read_hup=%d, HTTP 200 and %d bytes' % (phase, monitor, len(FIN_BODY)))
    origin.paths.clear()
    origin.holding.clear()
    origin.release.clear()


def lifecycle(port, origin, management, expect_state, proc, executable, batch, epoll_reset):
    # Open the sockets first and read replies later. No thread per client.
    def send(stack, path):
        client = stack.enter_context(closing(http.client.HTTPConnection('127.0.0.1', port, timeout=8)))
        client.request('GET', path, headers={'Host': 'slow.test', 'Connection': 'close'})
        return client

    def read(client):
        with client.getresponse() as response:
            return response.status, response.read()

    def hold(stack, path):
        origin.holding.clear()
        origin.release.clear()
        stack.callback(origin.release.set)
        owner = send(stack, path)
        assert origin.holding.wait(3), origin.paths
        expect_state(1, 0)
        return owner

    with ExitStack() as stack:
        owner = hold(stack, '/hold-batch')
        begin = time.monotonic()
        clients = [send(stack, '/expire-%d' % i) for i in range(batch)]
        expect_state(1, batch)
        status, body = read(send(stack, '/over-limit'))
        assert status == 503 and b'Server is busy' in body, status
        for client in clients:
            status, body = read(client)
            assert status == 503 and b'Wait in queue time out' in body, status
        elapsed = time.monotonic() - begin
        assert 2.8 <= elapsed < 7, elapsed
        expect_state(1, 0)
        assert origin.paths == ['/hold-batch'], origin.paths
        origin.release.set()
        assert read(owner) == (200, b'ok')
        expect_state(0, 0)
        print('PASS: %d queued requests expired in %.3fs total, no upstream visits' % (batch, elapsed))

    def timeout(seconds):
        management.submit('/core.whm?whm_call=config_submit&format=json', dict(item=0, queue_time_out=seconds))
        assert int(management.result('config&item=0')['queue_time_out']) == seconds

    timeout(30)
    assert b'read_hup=1' in management.get('/config?item=4'), 'client disconnect detection disabled'
    with ExitStack() as stack:
        owner = hold(stack, '/hold-reset')
        first = send(stack, '/first-live')
        expect_state(1, 1)
        aborted = send(stack, '/reset')
        expect_state(1, 2)
        last = send(stack, '/last-live')
        expect_state(1, 3)
        # Abort the connection, not a write-half-close by a client still reading.
        linger = struct.pack('HH' if os.name == 'nt' else 'ii', 1, 0)
        aborted.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
        aborted.close()
        expect_state(1, 2)
        origin.release.set()
        for client in (owner, first, last):
            assert read(client) == (200, b'ok')
        expect_state(0, 0)
        reset_paths = origin.paths[1:]
        assert reset_paths == ['/hold-reset', '/first-live', '/last-live'], reset_paths
        print('PASS: reset removed before handoff, both live clients served in FIFO order')

    if epoll_reset:
        with ExitStack() as stack:
            owner = hold(stack, '/hold-abort')
            owner.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
            owner.close()
            expect_state(0, 0)
            print('PASS: epoll reset during upstream wait released the worker before the origin replied')

    # A FIN must neither withdraw the request nor suppress the response.
    for seconds in (0, 30):
        timeout(seconds)
        with ExitStack() as stack:
            owner = hold(stack, '/hold-fin')
            half = send(stack, '/half-close')
            expect_state(1, 1)
            half.sock.shutdown(socket.SHUT_WR)
            time.sleep(.6)
            expect_state(1, 1)
            origin.release.set()
            assert read(owner) == (200, b'ok')
            assert read(half) == (200, b'ok')
            expect_state(0, 0)
            assert origin.paths[-2:] == ['/hold-fin', '/half-close'], origin.paths
            print('PASS: queued FIN kept its slot and received HTTP 200 with full body, queue=%d' % seconds)

    with ExitStack() as stack:
        hold(stack, '/hold-stop')
        for i in range(batch):
            send(stack, '/stop-%d' % i)
        expect_state(1, batch)
        begin = time.monotonic()
        stop_server(proc, executable, timeout=8)
        elapsed = time.monotonic() - begin
        assert proc.returncode == 0 and elapsed < 10, (proc.returncode, elapsed)
        assert origin.paths[-1] == '/hold-stop', origin.paths
        print('PASS: service stopped with %d waiters in %.3fs, exit=0' % (batch, elapsed))


def run(binary, root, origin, batch, epoll_reset):
    for name in ('etc', 'ext', 'bin', 'var', 'tmp', 'log', 'www'):
        (root / name).mkdir()
    executable = copy_server(binary, str(root / 'bin'))
    with socket.socket() as first, socket.socket() as second:
        first.bind(('127.0.0.1', 0))
        second.bind(('127.0.0.1', 0))
        port, manage = first.getsockname()[1], second.getsockname()[1]
    management = Management(root, manage)
    config = root / 'etc/config.xml'
    capacity = batch + 1 if batch else 2
    monitor = '<read_hup>1</read_hup>' if batch else ''
    config.write_text(f'''<config><worker_thread>4</worker_thread><timeout rw="15" connect="2" queue="{3 if batch else 5}"/>
{monitor}
<listen ip="127.0.0.1" port="{port}" type="http"/>
{management.xml}
<cache default="0" memory="0" disk="0"/>
<request action="vhs"/><response action="allow"/>
<server name="origin" host="127.0.0.1" port="{origin.server_port}" proto="http" life_time="0"/>
<vh name="slow" doc_root="www" max_worker="1" max_queue="{capacity}" inherit="on"><host>slow.test</host>
<map path="/" extend="server:origin" confirm_file="0" allow_method="*"/></vh>
<vh name="direct" doc_root="www" inherit="on"><host>direct.test</host>
<map path="/" extend="server:origin" confirm_file="0" allow_method="*"/></vh></config>''', encoding='utf-8')

    def get(path):
        begin = time.monotonic()
        status, body, _ = request(port, 'GET', path, 'slow.test')
        return status, body, time.monotonic() - begin

    def reload_limits(workers, limit):
        tree = ET.parse(config)
        tree.find('vh').attrib.update(max_worker=str(workers), max_queue=str(limit))
        stamp = max(config.stat().st_mtime, time.time()) + 5
        tree.write(config, encoding='utf-8')
        os.utime(config, (stamp, stamp))
        management.submit('/core.whm?whm_call=reload&format=json', {})

    def expect_state(active, waiting, workers=1, limit=capacity):
        deadline = time.monotonic() + 3
        while True:
            result = management.result('stat_vh&vh=slow')
            state = tuple(int(result[key]) for key in ('worker', 'queue', 'queue_total', 'max_worker', 'max_queue'))
            assert state[0] + state[1] == state[2] and min(state) >= 0, state
            if state == (active, waiting, active + waiting, workers, limit):
                return
            assert time.monotonic() < deadline, (state, active, waiting, origin.paths)
            time.sleep(.02)

    proc = start_server(executable, root)
    try:
        management.wait_ready(proc)
        expect_state(0, 0)
        direct_fin(port, origin, int(bool(batch)))
        if batch:
            return lifecycle(port, origin, management, expect_state, proc, executable, batch, epoll_reset)
        assert b'read_hup=0' in management.get('/config?item=4'), 'implicit disconnect detection changed'
        with ThreadPoolExecutor(max_workers=4) as pool:
            try:
                owner = pool.submit(get, '/hold')
                expect_state(1, 0)
                waiter = pool.submit(get, '/expired')
                expect_state(1, 1)
                status, body, elapsed = get('/full')
                assert status == 503 and b'Server is busy' in body and elapsed < 1, (status, elapsed)
                status, body, elapsed = waiter.result(timeout=7)
                assert status == 503 and b'Wait in queue time out' in body, (status, body)
                assert 4.8 <= elapsed <= 5.5, elapsed
                assert not owner.done() and origin.paths == ['/hold'], origin.paths
                expect_state(1, 0)
                print('PASS: queued request expired in %.3fs, no upstream visit' % elapsed)
                waiter = pool.submit(get, '/next')
                expect_state(1, 1)
            finally:
                origin.release.set()
            assert owner.result()[:2] == waiter.result()[:2] == (200, b'ok')
            expect_state(0, 0)
            assert origin.paths == ['/hold', '/next'], origin.paths

            # Keep the first waiter on its old deadline. The shorter waits must
            # be removable from the middle and tail without breaking the FIFO.
            reload_limits(1, 4)
            expect_state(0, 0, limit=4)
            origin.release.clear()
            try:
                owner = pool.submit(get, '/hold-reload')
                expect_state(1, 0, limit=4)
                first_waiter = pool.submit(get, '/first')
                expect_state(1, 1, limit=4)
                management.submit('/core.whm?whm_call=config_submit&format=json', dict(item=0, queue_time_out=1))
                middle = pool.submit(get, '/middle')
                expect_state(1, 2, limit=4)
                last = pool.submit(get, '/last')
                expect_state(1, 3, limit=4)
                for pending in (middle, last):
                    status, body, elapsed = pending.result(timeout=3)
                    assert status == 503 and b'Wait in queue time out' in body, (status, elapsed)
                expect_state(1, 1, limit=4)
                reload_limits(2, 4)
                assert first_waiter.result(timeout=2)[:2] == (200, b'ok')
                expect_state(1, 0, 2, 4)
                assert not owner.done()
            finally:
                origin.release.set()
            assert owner.result()[:2] == (200, b'ok')
            expect_state(0, 0, 2, 4)
            assert origin.paths[2:] == ['/hold-reload', '/first'], origin.paths

            # Race a handoff against the one-second deadline. Either winner
            # is legal; a double wakeup, stale slot or late upstream call isn't.
            reload_limits(1, 4)
            expect_state(0, 0, limit=4)
            for index, delay in enumerate((.98, 1, 1.02)):
                origin.release.clear()
                path = '/race-%d' % index
                try:
                    owner = pool.submit(get, '/hold-race')
                    expect_state(1, 0, limit=4)
                    begin = time.monotonic()
                    waiter = pool.submit(get, path)
                    expect_state(1, 1, limit=4)
                    time.sleep(max(0, begin + delay - time.monotonic()))
                finally:
                    origin.release.set()
                assert owner.result()[:2] == (200, b'ok')
                status, body, elapsed = waiter.result(timeout=3)
                assert (status == 200 and body == b'ok') or (status == 503 and b'Wait in queue time out' in body)
                expect_state(0, 0, limit=4)
                assert origin.paths.count(path) == int(status == 200), (status, origin.paths)
    finally:
        stop_server(proc, executable)
        proc._kangle_log.close()
    print('PASS: occupancy, busy refusal, hot reload, worker growth, deadline races and drain')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('binary', type=Path)
    parser.add_argument('--lifecycle', type=int, metavar='WAITERS', help='run expiry, reset and shutdown checks')
    parser.add_argument('--epoll-reset', action='store_true', help='also require read_hup cancellation during upstream wait')
    args = parser.parse_args()
    if args.lifecycle is not None and not 3 <= args.lifecycle <= 1024:
        parser.error('expected 3 to 1024 waiting clients')
    with tempfile.TemporaryDirectory(prefix='kangle-queue-wait-') as tmp, \
            http.server.ThreadingHTTPServer(('127.0.0.1', 0), Origin) as origin:
        origin.release = threading.Event()
        origin.holding = threading.Event()
        origin.paths = []
        threading.Thread(target=origin.serve_forever, daemon=True).start()
        try:
            run(str(args.binary.resolve(strict=True)), Path(tmp), origin, args.lifecycle, args.epoll_reset)
        finally:
            origin.shutdown()
