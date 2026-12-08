#!/usr/bin/env python3
"""Hop-by-hop response fields and refused upgrades against a real kangle.

Run: python test/hop_header_upgrade_regression.py /path/to/kangle[.exe]

Covers two items the audit report lists as unverified:
  * RFC 7230 6.1 hop-by-hop fields nominated by Connection must not reach the
    client, including fields named only in the upstream Connection header.
  * An upgrade request whose origin answers with a normal response (not 101)
    must be relayed as a normal response and must not switch the connection
    into raw tunnel mode.

The origin speaks raw HTTP so the exact bytes on the wire are controlled. Uses
an isolated prefix and ephemeral loopback ports; it never touches the installed
configuration.
"""
import base64
import hashlib
import os
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time

GUID = b'258EAFA5-E914-47DA-95CA-C5AB0DC85B11'


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def handle_error(self, request, address):
        pass


def read_head(sock):
    data = b''
    while b'\r\n\r\n' not in data:
        part = sock.recv(4096)
        if not part:
            break
        data += part
    return data


class Origin(socketserver.StreamRequestHandler):
    """Raw origin: full control over hop-by-hop fields and upgrade answers."""

    def handle(self):
        self.request.settimeout(10)
        head = read_head(self.request)
        if not head:
            return
        lines = head.split(b'\r\n')
        path = lines[0].split(b' ')[1].decode('ascii', 'replace') if len(lines[0].split(b' ')) > 1 else '/'
        key = b''
        for line in lines[1:]:
            name, _, value = line.partition(b':')
            if name.strip().lower() == b'sec-websocket-key':
                key = value.strip()
        if path == '/hop':
            # X-Hop and X-Hop2 are hop-by-hop only because Connection names them.
            self.request.sendall(
                b'HTTP/1.1 200 OK\r\n'
                b'Connection: keep-alive, X-Hop\r\n'
                b'Keep-Alive: timeout=5, max=100\r\n'
                b'Proxy-Connection: keep-alive\r\n'
                b'X-Hop: hop-secret-one\r\n'
                b'X-Hop2: hop-secret-two\r\n'
                b'X-End-To-End: visible\r\n'
                b'Content-Length: 2\r\n\r\nok')
            time.sleep(0.2)
            return
        if path == '/hop-close':
            self.request.sendall(
                b'HTTP/1.1 200 OK\r\n'
                b'Connection: close, X-Hop2\r\n'
                b'X-Hop2: hop-secret-two\r\n'
                b'Content-Length: 2\r\n\r\nok')
            return
        if path == '/ws-ok':
            accept = base64.b64encode(hashlib.sha1(key + GUID).digest())
            self.request.sendall(
                b'HTTP/1.1 101 Switching Protocols\r\n'
                b'Upgrade: websocket\r\n'
                b'Connection: Upgrade\r\n'
                b'Sec-WebSocket-Accept: ' + accept + b'\r\n\r\n')
            try:
                echo = self.request.recv(64)
            except socket.timeout:
                return
            if echo:
                self.request.sendall(b'ECHO:' + echo)
            time.sleep(0.2)
            return
        if path == '/ws-refused':
            # A refused upgrade: a complete normal response, then the origin
            # keeps the socket open and would echo anything kangle tunnels.
            self.request.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 7\r\n\r\nREFUSED')
            try:
                extra = self.request.recv(64)
            except socket.timeout:
                return
            if extra:
                self.request.sendall(b'TUNNEL:' + extra)
            time.sleep(0.2)
            return
        self.request.sendall(b'HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n')


def run(binary):
    from runtime_fixture import copy_runtime
    root = tempfile.mkdtemp(prefix='kangle-hop-upgrade-')
    checks = [0]
    proc = None
    server = None

    def check(condition, message):
        if not condition:
            raise AssertionError(message)
        checks[0] += 1
        print('PASS: ' + message, flush=True)

    try:
        for name in ['etc', 'ext', 'bin', 'var', 'tmp', 'log', 'www']:
            os.makedirs(os.path.join(root, name))
        shutil.copy2(binary, os.path.join(root, 'bin', 'kangle'))
        copy_runtime(binary, os.path.join(root, 'bin'))
        server = Server(('127.0.0.1', 0), Origin)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        frontend = free_port()
        cfg = '''<config>
<worker_thread>2</worker_thread><timeout rw='5' connect='2'/>
<listen ip='127.0.0.1' port='{frontend}' type='http'/>
<cache default='0' memory='8M' disk='0'/><response action='allow'/>
<server name='origin' host='127.0.0.1' port='{origin}' proto='http' life_time='30'/>
<request action='allow'/>
<vh name='test' doc_root='www' inherit='on'>
 <host>localhost</host>
 <map path='/' extend='server:origin' confirm_file='0' allow_method='*'/>
</vh></config>'''.format(frontend=frontend, origin=server.server_address[1])
        with open(os.path.join(root, 'etc', 'config.xml'), 'w') as handle:
            handle.write(cfg)
        log = open(os.path.join(root, 'console.log'), 'wb')
        proc = subprocess.Popen([os.path.join(root, 'bin', 'kangle'), '-n', '-g'],
                                stdout=log, stderr=log)

        def connect():
            sock = socket.create_connection(('127.0.0.1', frontend), timeout=10)
            sock.settimeout(10)
            return sock

        for _ in range(120):
            try:
                probe = connect()
                probe.sendall(b'GET /hop HTTP/1.1\r\nHost: localhost\r\n\r\n')
                if b'200' in read_head(probe):
                    probe.close()
                    break
                probe.close()
            except OSError:
                time.sleep(0.05)
        else:
            raise AssertionError('isolated kangle did not start; see ' + root)

        def exchange(path, extra_headers=b'', body=b''):
            sock = connect()
            sock.sendall(b'GET ' + path.encode() + b' HTTP/1.1\r\nHost: localhost\r\n' +
                         extra_headers + b'Connection: close\r\n\r\n')
            raw = b''
            while True:
                try:
                    part = sock.recv(4096)
                except socket.timeout:
                    break
                if not part:
                    break
                raw += part
            sock.close()
            head, _, rest = raw.partition(b'\r\n\r\n')
            return raw, head, rest

        raw, head, body_bytes = exchange('/hop')
        lowered = head.lower()
        check(b'200' in head.split(b'\r\n')[0], 'hop response is relayed as 200')
        check(b'hop-secret-one' not in lowered, 'field named in upstream Connection is not forwarded')
        check(b'hop-secret-two' in lowered, 'field not named by Connection stays end-to-end')
        check(b'x-end-to-end: visible' in lowered, 'end-to-end field is preserved')
        check(b'\r\nkeep-alive:' not in lowered and not lowered.startswith(b'keep-alive:'),
              'upstream Keep-Alive is not forwarded')
        check(b'proxy-connection' not in lowered, 'upstream Proxy-Connection is not forwarded')
        check(body_bytes.rstrip(b'\r\n').endswith(b'0\r\n\r\n') or body_bytes.endswith(b'ok'),
              'hop response body is complete')

        raw, head, _ = exchange('/hop-close')
        lowered = head.lower()
        check(b'hop-secret-two' not in lowered, 'close-nominated hop field is not forwarded either')

        key = base64.b64encode(os.urandom(16))
        upgrade_headers = (b'Connection: Upgrade\r\nUpgrade: websocket\r\nSec-WebSocket-Key: ' +
                           key + b'\r\nSec-WebSocket-Version: 13\r\n')
        sock = connect()
        sock.sendall(b'GET /ws-ok HTTP/1.1\r\nHost: localhost\r\n' + upgrade_headers + b'\r\n')
        head = read_head(sock)
        check(b'101' in head.split(b'\r\n')[0], 'accepted upgrade returns 101')
        sock.sendall(b'ping')
        try:
            echoed = sock.recv(64)
        except socket.timeout:
            echoed = b''
        sock.close()
        check(echoed.startswith(b'ECHO:ping'), 'accepted upgrade carries tunnel bytes')

        sock = connect()
        sock.sendall(b'GET /ws-refused HTTP/1.1\r\nHost: localhost\r\n' + upgrade_headers + b'\r\n')
        sock.settimeout(5)
        raw = b''
        while b'REFUSED' not in raw:
            try:
                part = sock.recv(4096)
            except socket.timeout:
                break
            if not part:
                break
            raw += part
        sock.sendall(b'ping')
        try:
            after = sock.recv(64)
        except socket.timeout:
            after = b''
        sock.close()
        check(b'REFUSED' in raw, 'refused upgrade relays the origin response body')
        check(not after.startswith(b'TUNNEL:'),
              'refused upgrade does not switch the connection into tunnel mode')
        check(proc.poll() is None, 'real service remains alive after all checks')
        print('PASS: hop/upgrade regression (%d checks)' % checks[0])
    finally:
        if proc is not None:
            from runtime_fixture import stop_server
            stop_server(proc, os.path.join(root, 'bin', 'kangle'))
        if server is not None:
            server.shutdown()
        shutil.rmtree(root, ignore_errors=True)


if __name__ == '__main__':
    if len(sys.argv) != 2:
        print('usage: hop_header_upgrade_regression.py /path/to/kangle')
        sys.exit(2)
    run(sys.argv[1])
