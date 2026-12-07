#!/usr/bin/env python3
"""Repeatable stdlib-only loopback baseline, NOT a capacity or upgrade comparison.

Example (from repository root):
  python -B test/loopback_benchmark.py --kangle .workbuddy/build-msvc/RelWithDebInfo/kangle.exe

Each invocation stages its own runtime/configuration below .workbuddy, keeps its
JSON/config/log artifacts, and stops only its own service. Scenarios measure
proxy memory-cache MISS/HIT for identity and origin-produced gzip (not dynamic
compression). Every request opens/closes an HTTP/1.1 connection. The load client,
threaded Python origin and service share a host; Python/GIL, scheduling, socket
setup, hashing/decompression and origin costs limit results. Validation is outside
each request's latency timer but inside batch wall time. No thresholds or claims
about changes between versions are made. Run identical commands repeatedly on an
otherwise idle machine before interpreting this host-specific baseline.
"""
import argparse
import concurrent.futures
from datetime import datetime, timezone
from email.utils import formatdate
import gzip
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import platform
import random
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import zlib

from runtime_fixture import copy_server, stop_server


_rng = random.Random(1701)
PAYLOAD = bytes(_rng.getrandbits(8) for _ in range(16384)) * 4
COMPRESSED = gzip.compress(PAYLOAD, mtime=0)
SHA256 = hashlib.sha256(PAYLOAD).hexdigest()


class Origin(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(10)
        line = self.rfile.readline(8192)
        if not line:
            return
        path = line.split()[1].decode('ascii')
        while self.rfile.readline(8192) not in (b'\r\n', b''):
            pass
        if path == '/ready':
            self.wfile.write(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n'
                             b'Cache-Control: no-store\r\nConnection: close\r\n\r\nok')
            return
        encoding, phase = path.strip('/').split('/')[:2]
        with self.server.lock:
            self.server.counts[phase] = self.server.counts.get(phase, 0) + 1
        body = COMPRESSED if encoding == 'gzip' else PAYLOAD
        header = ('HTTP/1.1 200 OK\r\nDate: %s\r\nContent-Length: %d\r\n'
                  'Cache-Control: public, max-age=600\r\n'
                  'Content-Type: application/octet-stream\r\n'
                  'Vary: Accept-Encoding\r\nConnection: close\r\n' %
                  (formatdate(usegmt=True), len(body)))
        if encoding == 'gzip':
            header += 'Content-Encoding: gzip\r\n'
        self.wfile.write(header.encode('ascii') + b'\r\n' + body)


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 128


def positive(value):
    value = int(value)
    if value < 1:
        raise argparse.ArgumentTypeError('must be positive')
    return value


def percentile(samples, fraction):
    """Nearest-rank percentile, including slow/error samples."""
    ordered = sorted(samples)
    return ordered[max(0, math.ceil(len(ordered) * fraction) - 1)]


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def closed(port):
    with socket.socket() as sock:
        sock.settimeout(1)
        return sock.connect_ex(('127.0.0.1', port)) != 0


def request(front, path, encoding, expect_hit=None, timeout=10):
    start = time.perf_counter()
    conn = http.client.HTTPConnection('127.0.0.1', front, timeout=timeout)
    error, body, headers, status = None, b'', {}, None
    try:
        conn.request('GET', path, headers={'Host': 'localhost',
                     'Accept-Encoding': encoding, 'Connection': 'close'})
        response = conn.getresponse()
        status = response.status
        headers = {key.lower(): value for key, value in response.getheaders()}
        body = response.read()
    except (OSError, http.client.HTTPException) as exc:
        error = type(exc).__name__ + ': ' + str(exc)
    finally:
        conn.close()
    latency_ms = (time.perf_counter() - start) * 1000
    # Validate every entity, not just a sample; gzip.decompress checks CRC/ISIZE.
    hit = headers.get('x-cache', '').startswith('HIT')
    try:
        decoded = gzip.decompress(body) if encoding == 'gzip' else body
        valid = (status == 200 and error is None and
                 headers.get('content-encoding') == ('gzip' if encoding == 'gzip' else None) and
                 body == (COMPRESSED if encoding == 'gzip' else PAYLOAD) and
                 hashlib.sha256(decoded).hexdigest() == SHA256 and
                 (expect_hit is None or hit == expect_hit))
    except (EOFError, OSError, ValueError, zlib.error) as exc:
        valid = False
        error = type(exc).__name__ + ': ' + str(exc)
    if not valid and error is None:
        error = 'status/encoding/wire SHA256/plaintext SHA256/cache expectation mismatch'
    return dict(latency_ms=latency_ms, valid=valid, error=error,
                status=status, cache=headers.get('x-cache'), hit=hit, bytes=len(body))


def failed_request(exc, latency_ms):
    return dict(latency_ms=latency_ms, valid=False,
                error=type(exc).__name__ + ': ' + str(exc),
                status=None, cache=None, hit=False, bytes=0)


def validate_scenario(result, mode, expected_requests, origin_requests):
    """Shared fail-closed gate used by reporting and validation negative controls."""
    result['origin_requests'] = origin_requests
    result['origin_count_valid'] = origin_requests == (expected_requests if mode == 'miss' else 0)
    result['valid'] = (result['requests'] == expected_requests and
                       result['errors'] == 0 and result['origin_count_valid'])
    return result['valid']


def batch(front, encoding, mode, phase, count, concurrency):
    gate = threading.Barrier(concurrency + 1)

    def worker(worker_id):
        gate.wait()
        results = []
        for index in range(worker_id, count, concurrency):
            key = str(index) if mode == 'miss' else 'shared'
            request_start = time.perf_counter()
            try:
                result = request(front, '/%s/%s/%s' % (encoding, phase, key),
                                 encoding, mode == 'hit')
            except Exception as exc:
                result = failed_request(exc, (time.perf_counter() - request_start) * 1000)
            results.append(result)
        return results

    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = [pool.submit(worker, i) for i in range(concurrency)]
        start = time.perf_counter()
        gate.wait()
        results = []
        for worker_id, future in enumerate(futures):
            try:
                results.extend(future.result())
            except Exception as exc:
                # Unexpected worker failure still becomes explicit failed attempts;
                # never silently drop its assigned requests from the denominator.
                assigned = len(range(worker_id, count, concurrency))
                results.extend(failed_request(exc, (time.perf_counter() - start) * 1000)
                               for _ in range(assigned))
        elapsed = time.perf_counter() - start
    latencies = [result['latency_ms'] for result in results]
    errors = [result for result in results if not result['valid']]
    return dict(requests=len(results), concurrency=concurrency, elapsed_s=elapsed,
                requests_per_s=len(results) / elapsed,
                successful_requests_per_s=(len(results) - len(errors)) / elapsed,
                p50_ms=percentile(latencies, .50), p95_ms=percentile(latencies, .95),
                max_ms=max(latencies), errors=len(errors), error_examples=errors[:10],
                cache_hits=sum(result['hit'] for result in results),
                response_body_bytes=sum(result['bytes'] for result in results),
                latency_ms_samples=latencies)


def run(args):
    root = Path(tempfile.mkdtemp(prefix='loopback-', dir=str(args.work_dir)))
    print('Artifacts: ' + str(root), flush=True)
    report = dict(schema_version=2, started_utc=datetime.now(timezone.utc).isoformat(),
                  scope='Local loopback baseline only; not upgrade benefit or production capacity.',
                  arguments=vars(args).copy(), scenarios=[], failures=[],
                  environment=dict(os=platform.platform(), machine=platform.machine(),
                                   processor=platform.processor(), logical_cpus=os.cpu_count(),
                                   python=sys.version, python_executable=sys.executable,
                                   binary=str(args.kangle),
                                   binary_sha256=hashlib.sha256(args.kangle.read_bytes()).hexdigest(),
                                   binary_mtime_utc=datetime.fromtimestamp(args.kangle.stat().st_mtime,
                                                                          timezone.utc).isoformat()),
                  methodology=dict(connection='HTTP/1.1, new connection per request, Connection: close',
                                   clock='perf_counter; latency includes connect/request/read/close, excludes validation',
                                   throughput='all requests / batch wall time including per-request validation',
                                   percentiles='nearest rank; includes failed request durations',
                                   client='Python threads on same host as service and origin; exclusive/idle host not verified',
                                   bytes='response_body_bytes counts entity only, excludes HTTP headers/framing; request bytes not collected',
                                   payload_bytes=len(PAYLOAD), gzip_bytes=len(COMPRESSED),
                                   payload_sha256=SHA256,
                                   gzip_sha256=hashlib.sha256(COMPRESSED).hexdigest(),
                                   validation='every status/encoding/wire body/plaintext SHA256/X-Cache; origin count per batch',
                                   cache='16M memory, disk disabled; unique MISS keys, single primed HIT key',
                                   compression='deterministic origin gzip passthrough, not dynamic compression',
                                   workers=2, warmup_requests_per_scenario=args.warmup))
    report['arguments'] = {key: str(value) if isinstance(value, Path) else value
                           for key, value in report['arguments'].items()}
    proc = server = log = origin_thread = None
    front = installed = None
    try:
        for folder in ('bin', 'etc', 'ext', 'var', 'tmp', 'www', 'log'):
            (root / folder).mkdir()
        installed = copy_server(str(args.kangle), str(root / 'bin'))
        server = Server(('127.0.0.1', 0), Origin)
        server.lock, server.counts = threading.Lock(), {}
        origin_thread = threading.Thread(target=server.serve_forever, daemon=True)
        origin_thread.start()
        front = free_port()
        report['ports'] = dict(front=front, origin=server.server_address[1])
        config = """<config><worker_thread>2</worker_thread><timeout rw='10' connect='2'/>
<listen ip='127.0.0.1' port='{front}' type='http'/>
<cache default='1' memory='16M' disk='0'/>
<server name='origin' host='127.0.0.1' port='{origin}' proto='http' life_time='0'/>
<request action='allow'><table name='BEGIN'><chain action='continue'>
<mark module='flag' x_cache='1'/></chain></table></request><response action='allow'/>
<vh name='loopback-benchmark' doc_root='www' inherit='on'><host>localhost</host>
<map path='/' extend='server:origin' confirm_file='0' allow_method='*'/></vh></config>""".format(
            front=front, origin=server.server_address[1])
        (root / 'etc/config.xml').write_text(config, encoding='utf-8')
        log = (root / 'console.log').open('wb')
        proc = subprocess.Popen([installed, '-n', '-g'], cwd=str(root), stdout=log, stderr=log)
        report['service_pid'] = proc.pid
        deadline = time.monotonic() + 15
        while True:
            if proc.poll() is not None:
                raise RuntimeError('service exited during startup')
            ready = http.client.HTTPConnection('127.0.0.1', front, timeout=.5)
            try:
                ready.request('GET', '/ready', headers={'Host': 'localhost', 'Connection': 'close'})
                response = ready.getresponse()
                if response.status == 200 and response.read() == b'ok':
                    break
            except (OSError, http.client.HTTPException):
                pass
            finally:
                ready.close()
            if time.monotonic() > deadline:
                raise RuntimeError('service startup timed out; inspect console.log')
            time.sleep(.05)
        for concurrency in args.concurrency:
            for encoding in ('identity', 'gzip'):
                for mode in ('miss', 'hit'):
                    phase = '%s-%s-c%d' % (encoding, mode, concurrency)
                    if mode == 'hit':
                        prime = request(front, '/%s/%s/shared' % (encoding, phase), encoding, False)
                        if not prime['valid']:
                            raise RuntimeError('cache prime failed: ' + str(prime))
                    warm_phase = phase if mode == 'hit' else phase + '-warmup'
                    warm = batch(front, encoding, mode, warm_phase, args.warmup, concurrency)
                    if warm['errors']:
                        raise RuntimeError('warmup failed: ' + str(warm['error_examples']))
                    with server.lock:
                        before = server.counts.get(phase, 0)
                    result = batch(front, encoding, mode, phase, args.requests, concurrency)
                    with server.lock:
                        origin_requests = server.counts.get(phase, 0) - before
                    result.update(encoding=encoding, cache_mode=mode, warmup_errors=warm['errors'])
                    valid = validate_scenario(result, mode, args.requests, origin_requests)
                    report['scenarios'].append(result)
                    if not valid:
                        report['failures'].append(phase)
                    print(json.dumps({key: value for key, value in result.items()
                                      if key not in ('latency_ms_samples', 'error_examples')}, sort_keys=True), flush=True)
                    if proc.poll() is not None:
                        raise RuntimeError('service exited during measurement')
    except Exception as exc:
        report['failures'].append(type(exc).__name__ + ': ' + str(exc))
    finally:
        try:
            if proc is not None:
                stop_server(proc, installed)
        except Exception as exc:
            report['failures'].append('service cleanup: ' + repr(exc))
        try:
            if server is not None:
                server.shutdown()
                server.server_close()
                origin_thread.join(timeout=5)
            report['cleanup'] = dict(service_exit_code=proc.poll() if proc else None,
                                     service_stopped=proc is None or proc.poll() is not None,
                                     origin_thread_stopped=origin_thread is None or not origin_thread.is_alive(),
                                     front_port_closed=front is None or closed(front),
                                     origin_port_closed=server is None or closed(server.server_address[1]))
            if not all(report['cleanup'][key] for key in ('service_stopped', 'origin_thread_stopped',
                                                        'front_port_closed', 'origin_port_closed')):
                report['failures'].append('cleanup verification failed')
        except Exception as exc:
            report['failures'].append('cleanup: ' + repr(exc))
        if log is not None:
            log.close()
        if server is not None:
            report['origin_counts'] = dict(server.counts)
        report['finished_utc'] = datetime.now(timezone.utc).isoformat()
        report['success'] = not report['failures']
        (root / 'results.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
        print('Results: ' + str(root / 'results.json'), flush=True)
    return 0 if report['success'] else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--kangle', required=True, type=Path)
    parser.add_argument('--work-dir', type=Path,
                        default=Path(__file__).resolve().parents[1] / '.workbuddy' / 'benchmarks')
    parser.add_argument('--requests', type=positive, default=400)
    parser.add_argument('--warmup', type=positive, default=32)
    parser.add_argument('--concurrency', type=positive, nargs='+', default=[1, 8])
    args = parser.parse_args()
    args.kangle, args.work_dir = args.kangle.resolve(), args.work_dir.resolve()
    if not args.kangle.is_file():
        parser.error('--kangle must be an existing built executable')
    if len(set(args.concurrency)) != len(args.concurrency):
        parser.error('--concurrency values must be unique')
    if max(args.concurrency) > min(args.requests, args.warmup):
        parser.error('request and warmup counts must be >= maximum concurrency')
    artifacts = Path(__file__).resolve().parents[1] / '.workbuddy'
    if artifacts != args.work_dir and artifacts not in args.work_dir.parents:
        parser.error('--work-dir must be inside the repository .workbuddy directory')
    args.work_dir.mkdir(parents=True, exist_ok=True)
    return run(args)


if __name__ == '__main__':
    sys.exit(main())
