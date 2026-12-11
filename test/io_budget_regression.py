#!/usr/bin/env python3
"""The `<io>` knobs are a buffer size and an unused worker pool, not a cap.

Run: python3 test/io_budget_regression.py /path/to/kangle [path/to/openssl]

What the ledger used to claim, and what is checked here:

  * `<io buffer>` is documented as "single buffer limit". It is not a limit at
    all: it is the chunk size used by the buffered file path (TLS responses,
    because sendfile is unavailable there). With buffer=1024 a 1 MiB response
    must still arrive byte-exact, so a small buffer cannot truncate anything.
  * `<io worker>` / `<io max>` are documented as "IO worker concurrency /
    tasks queue up". `conf.ioWorker` is created, shown on the manage page and
    released, but nothing in the tree ever submits a job to it: file IO goes to
    `kasync_file_aio_worker` (16 threads, unbounded queue, compile-time). So
    worker=1 max=1 must not refuse, queue-fail or truncate anything — eight
    concurrent 1 MiB transfers all have to come back intact.
  * `<connect max_keep_alive>` marks a *new* connection as non-reusable when
    the live connection count has already reached the value; the client sees
    `Connection: close` and the socket is closed after the body. A connection
    accepted below the watermark keeps working, and its marking is decided at
    accept time, so an already-accepted connection is not retroactively closed.

Negative controls: set buffer to a value that cannot hold the file (it still
serves — it is a chunk size), and drop max_keep_alive to 0 (the second
connection then keeps alive and the close assertions fail).
"""
import pathlib
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from runtime_fixture import copy_server, stop_server

PAYLOAD = bytes((i * 37 + 11) & 0xFF for i in range(1024 * 1024))


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


class Instance:
    """One isolated kangle with its own config, log and ports."""

    def __init__(self, binary, openssl, extra_config, checks):
        self.root = pathlib.Path(tempfile.mkdtemp(prefix='kangle-io-budget-'))
        self.checks = checks
        for name in ('etc', 'ext', 'bin', 'var', 'tmp', 'log', 'www'):
            (self.root / name).mkdir()
        (self.root / 'www' / 'big.bin').write_bytes(PAYLOAD)
        (self.root / 'www' / 'index.html').write_text('ok', encoding='utf-8')
        # TLS-only listener: this is the path whose buffered reads use
        # `<io buffer>` (sendfile is unavailable on TLS).
        subprocess.check_call([openssl, 'req', '-x509', '-nodes', '-newkey', 'rsa:2048',
                               '-keyout', str(self.root / 'etc' / 'key.pem'),
                               '-out', str(self.root / 'etc' / 'cert.pem'),
                               '-days', '2', '-subj', '/CN=io.test'],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.port = free_port()
        (self.root / 'etc' / 'config.xml').write_text(
            '<config><worker_thread>4</worker_thread><auth_delay>0</auth_delay>\n'
            '%s\n'
            '<listen ip="127.0.0.1" port="%d" type="https" '
            'certificate="etc/cert.pem" certificate_key="etc/key.pem"/>\n'
            '<cache default="0" memory="0" disk="0"/>\n'
            '<request action="allow"/><response action="allow"/>\n'
            "<vhs><mime_type ext='bin' type='application/octet-stream'/>"
            "<mime_type ext='html' type='text/plain'/></vhs>\n"
            "<vh name='io' doc_root='www' inherit='on'><host>io.test</host></vh>\n"
            '</config>' % (extra_config, self.port), encoding='utf-8')
        self.executable = copy_server(binary, str(self.root / 'bin'))
        self.log = (self.root / 'console.log').open('wb')
        self.proc = subprocess.Popen([self.executable, '-n', '-g'],
                                     stdout=self.log, stderr=self.log)

    def connect(self, timeout=20):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        raw = socket.create_connection(('127.0.0.1', self.port), timeout=timeout)
        return context.wrap_socket(raw, server_hostname='io.test')

    @staticmethod
    def request(sock, path='/index.html'):
        sock.sendall(('GET %s HTTP/1.1\r\nHost: io.test\r\n\r\n' % path).encode())
        buf = b''
        while b'\r\n\r\n' not in buf:
            chunk = sock.recv(65536)
            if not chunk:
                raise EOFError('connection closed inside the response head')
            buf += chunk
        head, rest = buf.split(b'\r\n\r\n', 1)
        lines = head.split(b'\r\n')
        status = int(lines[0].split()[1])
        headers = {}
        for line in lines[1:]:
            key, value = line.split(b':', 1)
            headers[key.strip().lower().decode()] = value.strip().decode()
        return status, headers, rest

    @staticmethod
    def read_body(sock, rest, length):
        body = rest
        while len(body) < length:
            chunk = sock.recv(min(65536, length - len(body)))
            if not chunk:
                raise EOFError('body truncated at %d of %d bytes' % (len(body), length))
            body += chunk
        return body

    def get(self, sock, path='/index.html'):
        status, headers, rest = self.request(sock, path)
        length = int(headers.get('content-length', '0'))
        return status, headers, self.read_body(sock, rest, length)

    def expect(self, condition, message):
        assert condition, message
        self.checks.append(message)

    def wait_ready(self):
        deadline = time.monotonic() + 20
        while True:
            if self.proc.poll() is not None:
                raise AssertionError('isolated server exited before readiness: %s'
                                     % self.tail())
            sock = None
            try:
                sock = self.connect(timeout=5)
                if self.get(sock)[0] == 200:
                    return
            except OSError as error:
                last = repr(error)
            finally:
                if sock is not None:
                    sock.close()
            if time.monotonic() >= deadline:
                raise AssertionError('listener did not become ready: %s' % self.tail())
            time.sleep(.05)

    def wait_accepting(self, timeout=20):
        """Readiness without a request: the listener answers TCP and TLS."""
        deadline = time.monotonic() + timeout
        while True:
            if self.proc.poll() is not None:
                raise AssertionError('isolated server exited before readiness: %s'
                                     % self.tail())
            sock = None
            try:
                sock = self.connect(timeout=5)
                return
            except OSError:
                pass
            finally:
                if sock is not None:
                    sock.close()
            if time.monotonic() >= deadline:
                raise AssertionError('listener did not accept: %s' % self.tail())
            time.sleep(.05)

    def tail(self):
        try:
            return self.root.joinpath('console.log').read_text(encoding='utf-8',
                                                               errors='replace')[-1200:]
        except OSError:
            return '(no log)'

    def stop(self):
        stop_server(self.proc, self.executable)
        self.log.close()
        shutil.rmtree(str(self.root), ignore_errors=True)


def concurrent_big(instance, count, checks):
    """`count` simultaneous 1 MiB TLS responses, each byte-exact."""
    results = [None] * count

    def worker(index):
        sock = None
        try:
            sock = instance.connect()
            status, headers, body = instance.get(sock, '/big.bin')
            results[index] = (status, len(body), body == PAYLOAD)
        except Exception as error:  # noqa: BLE001 - reported as a check failure
            results[index] = repr(error)
        finally:
            if sock is not None:
                sock.close()

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    checks.append(results)
    assert all(item == (200, len(PAYLOAD), True) for item in results), \
        'concurrent 1 MiB transfers under io worker=1 max=1: %r' % (results,)


def check_io_budget(binary, openssl, checks):
    instance = Instance(binary, openssl,
                        '<connect/>\n<io worker="1" max="1" buffer="1024"/>',
                        checks)
    try:
        instance.wait_ready()
        sock = instance.connect()
        try:
            status, headers, body = instance.get(sock, '/big.bin')
            instance.expect(status == 200, 'a 1 MiB response is served')
            instance.expect(int(headers.get('content-length', '0')) == len(PAYLOAD),
                            'Content-Length describes the whole file: %r'
                            % headers.get('content-length'))
            instance.expect(body == PAYLOAD,
                            'buffer=1024 still delivers all %d bytes exactly' % len(PAYLOAD))
        finally:
            sock.close()

        concurrent_big(instance, 8, checks)
        instance.expect(True, '8 simultaneous 1 MiB transfers all arrive intact '
                              'with io worker=1 max=1')
        instance.expect(instance.proc.poll() is None, 'the process is still running')
    finally:
        instance.stop()


def check_keep_alive_watermark(binary, openssl, checks):
    instance = Instance(binary, openssl, '<connect max_keep_alive="1"/>', checks)
    try:
        instance.wait_ready()
        time.sleep(.2)

        # Keep the first connection that is accepted below the watermark.
        first = None
        for _ in range(20):
            sock = instance.connect()
            status, headers, rest = instance.request(sock)
            length = int(headers.get('content-length', '0'))
            body = instance.read_body(sock, rest, length)
            assert status == 200 and body == b'ok', 'probe response: %d %r' % (status, body)
            if headers.get('connection') != 'close':
                first = sock
                break
            sock.close()
            time.sleep(.1)
        assert first is not None, 'no connection was accepted below max_keep_alive=1'

        second = instance.connect()
        try:
            status, headers, rest = instance.request(second)
            length = int(headers.get('content-length', '0'))
            body = instance.read_body(second, rest, length)
            instance.expect(status == 200, 'the second connection is still answered')
            instance.expect(headers.get('connection') == 'close',
                            'the connection above the watermark is told to close: %r'
                            % headers.get('connection'))
            instance.expect(body == b'ok', 'the second response body is complete')
            second.settimeout(10)
            instance.expect(second.recv(1) == b'',
                            'the server closes that socket after the body')
        finally:
            second.close()

        status, headers, body = instance.get(first)
        instance.expect(status == 200 and body == b'ok',
                        'the connection accepted below the watermark keeps working')
        instance.expect(headers.get('connection') != 'close',
                        'and it is not retroactively marked for close: %r'
                        % headers.get('connection'))
        first.close()
        instance.expect(instance.proc.poll() is None, 'the process is still running')
    finally:
        instance.stop()


def check_zero_buffer(binary, openssl, checks):
    """`<io buffer>` is clamped to one alignment unit (1024 bytes).

    It used to have no lower bound: a zero-sized buffer made the buffered read
    loop read 0 bytes on its first pass, treat that as EOF and drop the
    connection mid-response - no status code, no 5xx, just a closed socket.
    The clamp keeps a misconfigured server honest, so the body must now arrive
    whole instead of the connection dying.
    """
    instance = Instance(binary, openssl, '<connect/>\n<io buffer="0"/>', checks)
    try:
        instance.wait_accepting()
        sock = instance.connect()
        try:
            status, headers, rest = instance.request(sock, '/big.bin')
            length = int(headers.get('content-length', '0'))
            body = instance.read_body(sock, rest, length)
            assert status == 200 and body == PAYLOAD, \
                'buffer=0 returned a short or broken 200: %d bytes of %d' % (len(body), len(PAYLOAD))
            checks.append('buffer=0 serves the full body (clamped to 1024)')
        except (EOFError, OSError) as error:
            raise AssertionError('buffer=0 dropped the connection: the lower clamp is gone: %r'
                                 % error)
        finally:
            sock.close()
        instance.expect(instance.proc.poll() is None, 'the process survived buffer=0')
    finally:
        instance.stop()


def main():
    if sys.argv[1:2] == ['--help'] or not 2 <= len(sys.argv) <= 3:
        raise SystemExit(__doc__)
    if sys.flags.optimize:
        raise SystemExit('io budget regression refuses optimized Python (-O/PYTHONOPTIMIZE)')
    binary = str(pathlib.Path(sys.argv[1]).resolve(strict=True))
    openssl = sys.argv[2] if len(sys.argv) == 3 else 'openssl'
    checks = []
    check_io_budget(binary, openssl, checks)
    check_keep_alive_watermark(binary, openssl, checks)
    check_zero_buffer(binary, openssl, checks)
    print('io budget regression: PASS (%d checks)' % len(checks))


if __name__ == '__main__':
    main()
