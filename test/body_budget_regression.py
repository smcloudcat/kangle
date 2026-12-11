#!/usr/bin/env python3
"""Request-body budget: max_post_size is a real cap, but only for length-unknown bodies.

Usage: python test/body_budget_regression.py /absolute/path/to/kangle

Uses a private temporary installation, a loopback FastCGI origin implemented in
this file and loopback ports; no external network access, no PHP.

What is proven here:
  * a length-unknown body below the cap reaches the FastCGI upstream intact,
    over HTTP/2 (control, so a refusal below cannot come from a broken fixture)
  * the same body above the cap is answered 413 and never reaches FastCGI:
    the temp-file spool is what stops it, not the upstream
  * an HTTP/1 body above the cap is forwarded normally, with or without
    Content-Length: by the time the FastCGI request is built the request layer
    already reports a length, so the spool (and its cap) is not used at all
  * the service still answers afterwards

The cap lives at the config root (`<max_post_size>`), not under `<request>`.
Consumer-facing behaviour is recorded in docs/limits.md and docs/config.md.
"""
import http.client
import os
import pathlib
import shutil
import socket
import socketserver
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import h2.config
import h2.connection
import h2.events
from runtime_fixture import copy_server, stop_server

if sys.flags.optimize:
    raise SystemExit('body budget regression refuses optimized Python (-O/PYTHONOPTIMIZE)')

POST_CAP = 4096          # the value written into the config below
BELOW_CAP = 1200
ABOVE_CAP = 20000
FCGI_CHUNK = 32768       # a FastCGI record carries at most 65535 bytes


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def exact(stream, count):
    data = b''
    while len(data) < count:
        piece = stream.recv(count - len(data))
        if not piece:
            raise EOFError('fastcgi peer closed')
        data += piece
    return data


def fcgi_record(kind, data):
    return struct.pack('!BBHHBB', 1, kind, 1, len(data), 0, 0) + data


def fcgi_params(data):
    result, pos = {}, 0
    while pos < len(data):
        lengths = []
        for _ in range(2):
            length = data[pos]
            pos += 1
            if length & 128:
                length = ((length & 127) << 24) | int.from_bytes(data[pos:pos + 3], 'big')
                pos += 3
            lengths.append(length)
        name, value = lengths
        result[data[pos:pos + name].decode()] = data[pos + name:pos + name + value].decode()
        pos += name + value
    return result


class FastcgiOrigin(socketserver.BaseRequestHandler):
    """Accepts standard FastCGI, echoes the received stdin back for /echo."""

    def handle(self):
        self.request.settimeout(15)
        while True:
            params, body = b'', b''
            while True:
                try:
                    head = exact(self.request, 8)
                except (EOFError, OSError):
                    return
                _, kind, _, length, padding, _ = struct.unpack('!BBHHBB', head)
                try:
                    data = exact(self.request, length)
                    exact(self.request, padding)
                except (EOFError, OSError):
                    return
                if kind == 4:
                    params += data
                elif kind == 5:
                    if length == 0:
                        break
                    body += data
            env = fcgi_params(params)
            self.server.requests.append(env.get('REQUEST_URI', ''))
            payload = body if env.get('REQUEST_URI', '').endswith('/echo') else b'ok'
            header = ('Status: 200 OK\r\nContent-Type: application/octet-stream\r\n'
                      'Content-Length: %d\r\n\r\n' % len(payload)).encode()
            try:
                self.request.sendall(fcgi_record(6, header))
                for offset in range(0, len(payload), FCGI_CHUNK):
                    self.request.sendall(fcgi_record(6, payload[offset:offset + FCGI_CHUNK]))
                self.request.sendall(fcgi_record(6, b'') + fcgi_record(3, b'\0' * 8))
            except OSError:
                return


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def handle_error(self, request, address):
        pass


def h2_post(port, path, body, ca_file=None):
    """POST with no Content-Length over HTTP/2; returns (status, body)."""
    context = ssl._create_unverified_context()
    context.set_alpn_protocols(['h2'])
    with socket.create_connection(('127.0.0.1', port), timeout=20) as raw:
        with context.wrap_socket(raw, server_hostname='localhost') as sock:
            assert sock.selected_alpn_protocol() == 'h2', 'the listener did not negotiate h2'
            cn = h2.connection.H2Connection(config=h2.config.H2Configuration(
                client_side=True, header_encoding='utf-8'))
            cn.initiate_connection()
            cn.send_headers(1, [(':method', 'POST'), (':scheme', 'https'), (':authority', 'localhost'),
                                (':path', path), ('content-type', 'application/octet-stream')])
            for offset in range(0, len(body), 16384):
                cn.send_data(1, body[offset:offset + 16384],
                             end_stream=offset + 16384 >= len(body))
            sock.sendall(cn.data_to_send())
            status, echoed = None, bytearray()
            while True:
                packet = sock.recv(65536)
                if not packet:
                    raise AssertionError('HTTP/2 EOF before a response')
                ended = False
                for event in cn.receive_data(packet):
                    if isinstance(event, h2.events.ResponseReceived):
                        status = int(dict(event.headers)[':status'])
                    elif isinstance(event, h2.events.DataReceived):
                        echoed.extend(event.data)
                        cn.acknowledge_received_data(event.flow_controlled_length, event.stream_id)
                    elif isinstance(event, h2.events.StreamEnded):
                        ended = True
                    elif isinstance(event, h2.events.ConnectionTerminated):
                        raise AssertionError('HTTP/2 connection terminated before a response')
                pending = cn.data_to_send()
                if pending:
                    sock.sendall(pending)
                if ended:
                    return status, bytes(echoed)


def main():
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    binary = str(pathlib.Path(sys.argv[1]).resolve(strict=True))
    root = pathlib.Path(tempfile.mkdtemp(prefix='kangle-body-budget-'))
    origin = Server(('127.0.0.1', 0), FastcgiOrigin)
    origin.requests = []
    threading.Thread(target=origin.serve_forever, daemon=True).start()
    checks = 0
    try:
        for name in ('etc', 'ext', 'bin', 'var', 'tmp', 'log', 'www'):
            (root / name).mkdir()
        (root / 'www' / 'index.html').write_text('ok', encoding='utf-8')
        http_port, tls_port = free_port(), free_port()
        subprocess.run([os.environ.get('KANGLE_TEST_OPENSSL', 'openssl'), 'req', '-x509', '-nodes',
                        '-newkey', 'rsa:2048', '-keyout', str(root / 'etc' / 'key.pem'),
                        '-out', str(root / 'etc' / 'cert.pem'), '-days', '1',
                        '-subj', '/CN=localhost'],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        (root / 'etc' / 'config.xml').write_text(
            '<config><worker_thread>2</worker_thread><auth_delay>0</auth_delay>\n'
            # Root-level element, unlike the per-<listen> and <connect> knobs.
            '<max_post_size>%d</max_post_size>\n'
            '<listen ip="127.0.0.1" port="%d" type="http"/>\n'
            '<listen ip="127.0.0.1" port="%d" type="https" certificate="etc/cert.pem" '
            'certificate_key="etc/key.pem" http2="1"/>\n'
            '<cache default="0" memory="0" disk="0"/>\n'
            '<request action="allow"/><response action="allow"/>\n'
            '<server name="fcgi" host="127.0.0.1" port="%d" proto="fastcgi" life_time="30"/>\n'
            '<vh name="fcgi" doc_root="www" inherit="on"><host>localhost</host>'
            '<map path="/" extend="server:fcgi" confirm_file="0" allow_method="*"/></vh>\n'
            '</config>' % (POST_CAP, http_port, tls_port, origin.server_address[1]), encoding='utf-8')
        executable = copy_server(binary, str(root / 'bin'))

        def expect(condition, message):
            nonlocal checks
            assert condition, message
            checks += 1

        def post(path, body, chunked):
            """Returns (status, headers, body) for one HTTP/1 request on a fresh socket."""
            conn = http.client.HTTPConnection('127.0.0.1', http_port, timeout=20)
            try:
                conn.request('POST', path, body=body,
                             headers={'Host': 'localhost',
                                      'Content-Type': 'application/octet-stream'},
                             encode_chunked=chunked)
                response = conn.getresponse()
                return response.status, dict(response.getheaders()), response.read()
            finally:
                conn.close()

        log = (root / 'console.log').open('wb')
        proc = subprocess.Popen([executable, '-n', '-g'], stdout=log, stderr=log)
        try:
            deadline = time.monotonic() + 15
            while True:
                if proc.poll() is not None:
                    raise AssertionError('isolated server exited before readiness')
                try:
                    if post('/ok', b'', False)[0] == 200:
                        break
                except (OSError, http.client.HTTPException):
                    pass
                if time.monotonic() >= deadline:
                    raise AssertionError('isolated listener did not become ready')
                time.sleep(.05)
            expect(True, 'an ordinary request is served')
            # The readiness probe is itself mapped to FastCGI, so count deltas.
            served = len(origin.requests)

            # --- HTTP/2, unknown length: the cap is real. -------------------
            body = b'b' * BELOW_CAP
            status, echoed = h2_post(tls_port, '/echo', body)
            expect(status == 200 and echoed == body,
                   'an HTTP/2 body below the cap reaches FastCGI intact: status %d, %d bytes'
                   % (status, len(echoed)))
            expect(len(origin.requests) == served + 1,
                   'the HTTP/2 control request reached the FastCGI origin')

            body = b'c' * ABOVE_CAP
            status, echoed = h2_post(tls_port, '/echo', body)
            expect(status == 413, 'an HTTP/2 body above the cap is answered 413: %d' % status)
            expect(len(origin.requests) == served + 1,
                   'the refused HTTP/2 body never reached FastCGI: %r'
                   % (origin.requests[served + 1:],))

            # --- HTTP/1: length is already known, so the cap does not apply. --
            for label, chunked in (('chunked', True), ('Content-Length', False)):
                body = b'd' * ABOVE_CAP
                before = len(origin.requests)
                status, _, echoed = post('/echo', body, chunked)
                expect(status == 200 and echoed == body,
                       'an HTTP/1 %s body above the cap is streamed through: status %d, %d bytes'
                       % (label, status, len(echoed)))
                expect(len(origin.requests) == before + 1,
                       'the HTTP/1 %s body reached FastCGI' % label)

            expect(post('/ok', b'', False)[0] == 200, 'the service still answers after the refusal')
            expect(proc.poll() is None, 'the process is still running')
        finally:
            stop_server(proc, executable)
            log.close()
        print('body budget regression: PASS (%d checks)' % checks)
    finally:
        origin.shutdown()
        origin.server_close()
        shutil.rmtree(str(root), ignore_errors=True)


if __name__ == '__main__':
    main()
