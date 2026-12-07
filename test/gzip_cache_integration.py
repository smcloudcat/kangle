#!/usr/bin/env python3
"""REL-01: real-service gzip/identity framing failures must not poison cache.

Run: python test/gzip_cache_integration.py /path/to/kangle[.exe]
Each broken key fails twice, recovers with a complete origin response, and then
must be served intact from cache. Full responses have separate positive controls.
Origin counts, wire integrity, cache headers and SHA256 are saved in results.json.
Covers origin-generated gzip passthrough, identity, and origin identity dynamically
compressed by the service. It does not claim proxy-side decompression coverage:
KGzipDecompress is wired to the internal async-download path, not proxy responses.
"""
import gzip
import hashlib
import http.client
import json
import os
import random
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from email.utils import formatdate

from runtime_fixture import copy_server, stop_server


_rng = random.Random(1701)
PAYLOAD = bytes(_rng.getrandbits(8) for _ in range(65536))
GZIP = gzip.compress(PAYLOAD, mtime=0)


class Origin(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(8)
        line = self.rfile.readline()
        if not line:
            return
        path = line.split()[1].decode()
        request_headers = {}
        while True:
            header = self.rfile.readline()
            if header in (b'\r\n', b''):
                break
            key, value = header.split(b':', 1)
            request_headers[key.lower()] = value.strip()
        if path == '/ready':
            self.wfile.write(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\nCache-Control: no-store\r\nConnection: close\r\n\r\nok')
            return
        encoding, framing, mode = path.strip('/').split('/')
        with self.server.lock:
            count = self.server.counts.get(path, 0) + 1
            self.server.counts[path] = count
        complete = mode == 'complete' or count >= 3
        full = GZIP if encoding == 'gzip' else PAYLOAD
        # Remove the gzip CRC/ISIZE trailer (or identity tail) as well as
        # violating the advertised transport framing. A partial gzip can emit
        # the whole plaintext, so checking plaintext alone is insufficient.
        body = full if complete or mode == 'missing-terminal' else full[:-8]
        head = ('HTTP/1.1 200 OK\r\nDate: %s\r\nCache-Control: public, max-age=600\r\n'
                'Content-Type: application/octet-stream\r\nVary: Accept-Encoding\r\n'
                'X-Origin-Count: %d\r\nConnection: close\r\n' % (formatdate(usegmt=True), count))
        if encoding == 'dynamic':
            # Explicit origin opt-in exercises pipe_compress_stream even with
            # an application/octet-stream payload. The origin sends identity.
            head += 'X-Gzip: 1\r\n'
        if encoding == 'gzip':
            head += 'Content-Encoding: gzip\r\n'
        if framing == 'length':
            head += 'Content-Length: %d\r\n' % len(full)
            wire = body
        else:
            head += 'Transfer-Encoding: chunked\r\n'
            chunk_size = len(full) if mode == 'short-chunk' and not complete else len(body)
            wire = ('%x\r\n' % chunk_size).encode() + body
            if complete or mode != 'short-chunk':
                wire += b'\r\n'
            if complete:
                wire += b'0\r\n\r\n'
        with self.server.lock:
            self.server.events.append(dict(path=path, count=count, complete=complete,
                                           entity_bytes=len(body), full_bytes=len(full),
                                           content_encoding='gzip' if encoding == 'gzip' else 'identity',
                                           entity_sha256=hashlib.sha256(body).hexdigest(),
                                           accept_encoding=request_headers.get(b'accept-encoding', b'').decode()))
        self.wfile.write(head.encode() + b'\r\n' + wire)


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def run(binary):
    root = tempfile.mkdtemp(prefix='kangle-gzip-cache-')
    proc, server, log = None, None, None
    results, failures = [], []
    checks = 0

    def check(condition, label):
        nonlocal checks
        checks += 1
        print(('%s: ' % ('PASS' if condition else 'FAIL')) + label, flush=True)
        if not condition:
            failures.append(label)

    try:
        for folder in ('bin', 'etc', 'ext', 'var', 'tmp', 'www', 'log'):
            os.makedirs(os.path.join(root, folder))
        installed = copy_server(binary, root + '/bin')
        server = Server(('127.0.0.1', 0), Origin)
        server.lock, server.counts, server.events = threading.Lock(), {}, []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        front = free_port()
        config = '''<config><worker_thread>2</worker_thread><timeout rw='5' connect='2'/>
<listen ip='127.0.0.1' port='{front}' type='http'/>
<cache default='1' memory='16M' disk='0'/>
<compress only_cache='0' min_length='256' gzip_level='5' br_level='0' zstd_level='0'/>
<server name='origin' host='127.0.0.1' port='{origin}' proto='http' life_time='0'/>
<request action='allow'><table name='BEGIN'><chain action='continue'>
<mark module='flag' x_cache='1'/></chain></table></request><response action='allow'/>
<vh name='gzip-cache' doc_root='www' inherit='on'><host>localhost</host>
<map path='/' extend='server:origin' confirm_file='0' allow_method='*'/></vh></config>'''.format(front=front, origin=server.server_address[1])
        with open(root + '/etc/config.xml', 'w') as out:
            out.write(config)
        log = open(root + '/console.log', 'wb')
        proc = subprocess.Popen([installed, '-n', '-g'], stdout=log, stderr=log)

        def request(path, encoding):
            conn = http.client.HTTPConnection('127.0.0.1', front, timeout=8)
            body, error, status, headers = b'', None, None, {}
            try:
                conn.request('GET', path, headers={'Host': 'localhost', 'Accept-Encoding': encoding,
                                                 'Connection': 'close'})
                response = conn.getresponse()
                status = response.status
                headers = dict((k.lower(), v) for k, v in response.getheaders())
                try:
                    body = response.read()
                except http.client.IncompleteRead as exc:
                    body, error = exc.partial, type(exc).__name__
            except (OSError, http.client.HTTPException) as exc:
                error = type(exc).__name__ + ': ' + str(exc)
            finally:
                conn.close()
            dynamic = path.startswith('/dynamic/')
            integrity = body == (GZIP if encoding == 'gzip' else PAYLOAD)
            decoded, decoded_ok = None, False
            if encoding == 'gzip':
                try:
                    decoded = gzip.decompress(body)
                    decoded_ok = decoded == PAYLOAD
                except (EOFError, OSError, zlib.error):
                    pass
                if dynamic:
                    # Compressor headers/deflate bytes are implementation-specific;
                    # full decode validates CRC/ISIZE, then compare plaintext.
                    integrity = decoded_ok and body.startswith(b'\x1f\x8b')
            else:
                decoded = body
                decoded_ok = body == PAYLOAD
            with server.lock:
                origin_count = server.counts.get(path, 0)
            result = dict(path=path, status=status, headers=headers, bytes=len(body), error=error,
                          wire_integrity=integrity, decoded_ok=decoded_ok,
                          decoded_sha256=hashlib.sha256(decoded).hexdigest() if decoded is not None else None,
                          sha256=hashlib.sha256(body).hexdigest(), origin_count=origin_count)
            if path != '/ready':
                results.append(result)
                print('OBSERVATION: ' + json.dumps(result, sort_keys=True), flush=True)
            return result

        for _ in range(100):
            if proc.poll() is not None:
                raise AssertionError('service exited during startup')
            if request('/ready', 'identity')['status'] == 200:
                break
            time.sleep(.05)
        else:
            raise AssertionError('service startup timed out')

        for encoding in ('gzip', 'identity', 'dynamic'):
            client_encoding = 'gzip' if encoding == 'dynamic' else encoding
            for framing in ('length', 'chunked'):
                for mode in ('truncated', 'complete') + (('missing-terminal', 'short-chunk') if framing == 'chunked' else ()):
                    path = '/%s/%s/%s' % (encoding, framing, mode)
                    complete_sha256 = None
                    for repeat in range(1, 5):
                        r = request(path, client_encoding)
                        broken = mode != 'complete' and repeat <= 2
                        expected_count = min(repeat, 3) if mode != 'complete' else 1
                        check(r['origin_count'] == expected_count,
                              '%s request %d origin_count=%d expected=%d' % (path, repeat, r['origin_count'], expected_count))
                        check(r['headers'].get('content-encoding') == ('gzip' if client_encoding == 'gzip' else None),
                              '%s request %d expected content encoding' % (path, repeat))
                        check(r['headers'].get('x-origin-count') == str(expected_count),
                              '%s request %d origin response identity preserved' % (path, repeat))
                        if broken:
                            check(not r['headers'].get('x-cache', '').startswith('HIT'),
                                  '%s request %d never reuses broken cache' % (path, repeat))
                            check(r['status'] != 200 or bool(r['error']),
                                  '%s request %d framing failure is observable' % (path, repeat))
                            if mode in ('truncated', 'short-chunk'):
                                check(not r['wire_integrity'] and not r['decoded_ok'],
                                      '%s request %d truncated entity rejected by integrity check' % (path, repeat))
                        else:
                            check(r['status'] == 200 and not r['error'] and r['wire_integrity'] and r['decoded_ok'],
                                  '%s request %d complete entity and gzip trailer integrity' % (path, repeat))
                            if complete_sha256 is None:
                                complete_sha256 = r['sha256']
                            if repeat > (3 if mode != 'complete' else 1):
                                check(r['sha256'] == complete_sha256,
                                      '%s request %d cache preserves complete wire SHA256' % (path, repeat))
                                check(r['headers'].get('x-cache', '').startswith('HIT'),
                                      '%s request %d complete response cache HIT' % (path, repeat))
        with server.lock:
            events = list(server.events)
        check(all(event['accept_encoding'] == ('gzip' if event['path'].startswith('/dynamic/')
                                               else event['path'].split('/')[1]) for event in events),
              'origin observes actual matching gzip/identity Accept-Encoding on every cache miss')
        dynamic_events = [event for event in events if event['path'].startswith('/dynamic/')]
        check(len(dynamic_events) == 14 and all(event['content_encoding'] == 'identity'
                                               for event in dynamic_events),
              'dynamic gzip is generated by service from identity origin on all 14 misses')
        check(all(event['entity_sha256'] == hashlib.sha256(PAYLOAD).hexdigest()
                  for event in dynamic_events if event['complete']),
              'dynamic positive controls and recovered origins send exact identity payload')
        check(proc.poll() is None, 'real service remains alive')
    finally:
        if proc is not None:
            stop_server(proc, installed)
        if server is not None:
            server.shutdown()
            server.server_close()
        if log is not None:
            log.close()
        with open(root + '/results.json', 'w') as out:
            json.dump(dict(binary=binary, checks=checks, failures=failures, responses=results,
                           origin_events=server.events if server else []), out, indent=2)
        print('Artifacts preserved: ' + root, flush=True)
    if failures:
        raise AssertionError('%d/%d checks failed: %s' % (len(failures), checks, '; '.join(failures)))
    print('SUCCESS: %d real-service gzip/cache checks' % checks, flush=True)


if __name__ == '__main__':
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    run(os.path.abspath(sys.argv[1]))
