#!/usr/bin/env python3
"""Real-server checks for CSRF tokens on the native management forms.

Usage: python test/manage_form_csrf_regression.py /absolute/path/to/kangle
Offline: python test/manage_form_csrf_regression.py --selftest (no binary needed)
Optional --drain-resources runs held-open concurrent uploads and checks flushed
server completion evidence; --split-rejection keeps strict transport diagnostics.
Neither mode replaces the other or proves a hard realtime resource bound.

--split-policy selects the split-rejection pass rule and never changes the
probe observations:
  strict   (default) a complete framed refusal *and* a clean EOF are required;
           a connection torn down after delivery stays a failure.
  delivery a complete framed refusal observed before teardown is the pass rule,
           because bounded close cannot promise a clean EOF to a client that
           keeps uploading. Upload errors after that point are still recorded.
  budget   additionally accepts separately-labelled budget-close candidates
           (response delivered, client over the diagnostic wire threshold,
           upload incomplete, transport reset).

--split-only narrows the scenario list, and --split-debug enables server debug
logging so the reported close reason can be inspected. Debug logging changes
timing, so those reason counts are diagnostics, never pass/fail evidence.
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
import concurrent.futures
import threading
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


def split_rejection_probe(port, authority, credential, scenario, deadline_seconds=3.0,
                          drain_seconds=0.25, drain_bytes=256 * 1024):
    """Send exactly one POST, without retries, under one absolute deadline.

    These are configurable diagnostic expectations, NOT a claim that production
    implements a 250ms/256KiB drain limit. RST never proves a successful refusal.
    Only deliberately incomplete, over-budget uploads may report a separate
    acceptable-forced-close outcome; complete-request failures stay failures.
    """
    import io

    started = time.perf_counter()
    deadline = started + deadline_seconds
    body = scenario.get('body')
    expect = scenario.get('expect', False)
    wait_continue = expect and not scenario.get('eager', False)
    lines = ['POST /changelang HTTP/1.1', 'Host: ' + authority,
             'Authorization: ' + credential, 'Origin: http://' + authority,
             'Content-Type: application/x-www-form-urlencoded',
             'Connection: keep-alive' if scenario.get('pipeline') else 'Connection: close']
    lines.extend(scenario['framing'])
    if expect:
        lines.append('Expect: 100-continue')
    head = ('\r\n'.join(lines) + '\r\n\r\n').encode('ascii')
    tail = (('GET /config HTTP/1.1\r\nHost: ' + authority +
             '\r\nAuthorization: ' + credential + '\r\nConnection: close\r\n\r\n')
            .encode('ascii') if scenario.get('pipeline') else b'')
    # Entries are (absolute release time, bytes, kind); partial writes preserve
    # their offset. select wakes for the next release, readability or writability.
    events = [(started, head, 'header')]
    body_events = []
    if body is not None:
        step = scenario.get('drip_interval', 0)
        pieces = [body[i:i + 1] for i in range(len(body))] if step else [body]
        body_events = [(started + scenario.get('delay', 0) + i * step, p, 'body')
                       for i, p in enumerate(pieces)]
    if not wait_continue:
        events.extend(body_events)
        if tail:
            events.append((started, tail, 'pipeline'))
    if scenario.get('eager') or tail:
        # Make the eager/pipelined bytes genuinely in flight with the headers;
        # otherwise a fast refusal could turn these into another no-body probe.
        events = [(started, head + (body or b'') + tail, 'coalesced')]
    raw = bytearray()
    transport, error = 'deadline', None
    body_sent = wire_sent = pipeline_sent = 0
    saw_100 = False
    sock = None
    event_index = event_offset = 0
    read_eof = False
    upload_error = False
    try:
        sock = socket.create_connection(('127.0.0.1', port),
                                        timeout=max(0.001, deadline - time.perf_counter()))
        sock.setblocking(False)
        while time.perf_counter() < deadline:
            now = time.perf_counter()
            pending = event_index < len(events)
            if read_eof and not pending:
                break
            ready_to_send = pending and events[event_index][0] <= now
            release = events[event_index][0] if pending else deadline
            timeout = max(0, min(deadline, release if not ready_to_send else deadline) - now)
            if read_eof and not ready_to_send:
                # Windows select rejects three empty sets. This waits only for
                # the next scheduled upload, not for a server/process retry.
                import threading
                threading.Event().wait(timeout)
                continue
            readable, writable, _ = select.select([] if read_eof else [sock],
                                                  [sock] if ready_to_send else [], [], timeout)
            if readable:
                try:
                    block = sock.recv(65536)
                except BlockingIOError:
                    block = None
                if block == b'':
                    # SHUT_WR is only a response-side FIN. Keep scheduled
                    # uploads alive to exercise delayed/dripping request data.
                    if not upload_error:
                        transport = 'EOF'
                    read_eof = True
                if block:
                    raw.extend(block)
                    if len(raw) > 1024 * 1024:
                        transport, error = 'response-limit', 'response exceeded 1MiB diagnostic cap'
                        break
                    saw_100 = bool(re.search(br'(?:^|\r\n)HTTP/1\.[01] 100 ', raw))
                    if wait_continue and saw_100:
                        events.extend((time.perf_counter(), p, kind) for _, p, kind in body_events)
                        if tail:
                            events.append((time.perf_counter(), tail, 'pipeline'))
                        wait_continue = False
            if writable and time.perf_counter() < deadline:
                _, data, kind = events[event_index]
                try:
                    sent = sock.send(memoryview(data)[event_offset:])
                except BlockingIOError:
                    continue
                except OSError as exc:
                    # A peer reset while uploading must not skip draining bytes
                    # already queued on the response side. Keep the captured
                    # prefix and observe until EOF/deadline before classifying.
                    transport, error = ('reset' if isinstance(exc, ConnectionResetError)
                                        else 'socket-error'), str(exc)
                    upload_error = True
                    events.clear()
                    event_index = event_offset = 0
                    continue
                if sent == 0:
                    transport, error = 'socket-error', 'zero-byte send'
                    break
                wire_sent += sent
                if kind == 'body':
                    body_sent += sent
                elif kind == 'pipeline':
                    pipeline_sent += sent
                elif kind == 'coalesced':
                    # Count only the portion of this partial write in each
                    # segment, not headers or trailing GET as POST body wire.
                    end = event_offset + sent
                    body_end = len(head) + len(body or b'')
                    body_sent += max(0, min(end, body_end) - max(event_offset, len(head)))
                    pipeline_sent += max(0, end - max(event_offset, body_end))
                event_offset += sent
                if event_offset == len(data):
                    event_index += 1
                    event_offset = 0
    except ConnectionResetError as exc:
        transport, error = 'reset', str(exc)
    except (socket.timeout, TimeoutError) as exc:
        transport, error = 'deadline', str(exc)
    except OSError as exc:
        transport, error = 'socket-error', str(exc)
    finally:
        if sock is not None:
            sock.close()
    elapsed = time.perf_counter() - started

    class ResponseBuffer(io.BytesIO):
        def close(self):
            pass  # HTTPResponse closes its file after each framed response.

    stream = ResponseBuffer(raw)

    class BufferedSocket:
        def makefile(self, mode):
            return stream

    status, headers, payload, complete = None, {}, b'', False
    following_statuses = []
    trailing_response_bytes = 0
    try:
        response = http.client.HTTPResponse(BufferedSocket())
        response.begin()  # skips interim 100 responses
        status = response.status
        headers = dict((k.lower(), v) for k, v in response.getheaders())
        payload = response.read()
        complete = (not response.will_close or 'content-length' in headers or
                    response.chunked or transport == 'EOF')
        trailing_response_bytes = len(raw) - stream.tell()
        while stream.tell() < len(raw):
            following = http.client.HTTPResponse(BufferedSocket())
            following.begin()
            following_statuses.append(following.status)
            following.read()
    except (http.client.HTTPException, OSError, ValueError) as exc:
        error = error or str(exc)
    request_complete = (scenario.get('complete', True) and body is not None and
                        body_sent == len(body))
    # These are client observations, not proof of a server-side budget counter.
    budget_candidate = body_sent >= drain_bytes
    response_ok = (marked_closed_refusal(status, headers, payload, complete) and
                   not saw_100 and not trailing_response_bytes and
                   elapsed < min(deadline_seconds, max(1.0, drain_seconds * 4)))
    passed = response_ok and transport == 'EOF'
    # A refusal fully read before the socket closed is delivery evidence; it
    # says nothing about why the later teardown happened or about resources.
    refusal_delivered = response_ok and (transport == 'EOF' or read_eof)
    acceptable_forced_close = (not passed and response_ok and
                               scenario.get('allow_forced', False) and
                               not request_complete and budget_candidate and
                               transport == 'reset')
    outcome = ('complete-403-eof' if passed else 'delivered-then-teardown'
               if refusal_delivered else 'budget-close-candidate'
               if acceptable_forced_close else 'failure')
    return {'status': status, 'transport': transport, 'complete': complete,
            'marker': headers.get('x-kangle-csrf-rejected'), 'outcome': outcome,
            'elapsed_seconds': round(elapsed, 4), 'body_sent': body_sent > 0,
            'body_sent_bytes': body_sent,
            'body_wire_bytes': len(body) if body is not None else 0,
            'declared_payload_bytes': scenario.get('payload_bytes'),
            'wire_bytes_sent': wire_sent, 'response_bytes': len(raw),
            'payload_bytes': len(payload), 'saw_100': saw_100,
            'request_complete': request_complete, 'budget_candidate': budget_candidate,
            'pipeline_bytes_sent': pipeline_sent,
            'following_response_observed': bool(following_statuses),
            'following_execution_evidence': ('response-observed' if following_statuses
                                             else 'not-observed'),
            'trailing_response_bytes': trailing_response_bytes,
            'following_response_statuses': following_statuses,
            'passed': passed, 'acceptable_forced_close': acceptable_forced_close,
            # Keep delivery distinct from later upload failures: a complete
            # framed 403 followed by a write error is not response loss, but
            # remains a strict failure above. Neither flag proves resource release.
            'response_preserved': response_ok,
            'response_fin_observed': read_eof,
            'refusal_delivered': refusal_delivered,
            'error': error}


def classify_split_result(result, policy):
    """Map one probe observation to 'pass'/'failure' under a named policy.

    The security-relevant rule (complete, framed, marked, close-declared 403 and
    no pipelined follow-up response) is identical in every policy; policies only
    disagree about how a bounded close ends the connection afterwards.
    """
    if policy == 'strict':
        return 'pass' if result['passed'] else 'failure'
    if policy == 'delivery':
        return 'pass' if result['refusal_delivered'] else 'failure'
    if policy == 'budget':
        return 'pass' if (result['refusal_delivered'] or
                          result['acceptable_forced_close']) else 'failure'
    raise AssertionError('unknown split policy: %s' % policy)


def run_split_rejection(port, authority, credential, repeats, deadline_seconds=3.0,
                        drain_seconds=0.25, drain_bytes=256 * 1024, policy='strict',
                        only=None):
    def cl(body, length=None, **options):
        return dict(framing=['Content-Length: %d' % (len(body) if length is None else length)],
                    body=body, **options)

    def chunked(body, **options):
        return dict(framing=['Transfer-Encoding: chunked'], body=body, **options)

    over_wire = drain_bytes + 8192
    extension_chunk = b'1;x=' + b'a' * 1000 + b'\r\nx\r\n'
    extension_count = over_wire // len(extension_chunk) + 1
    extension = extension_chunk * extension_count + b'0\r\n\r\n'
    trailers = b'1\r\nx\r\n0\r\n' + (b'X-Pad: ' + b'a' * 1000 + b'\r\n') * (over_wire // 1000 + 1) + b'\r\n'
    scenarios = [
        ('small-cl-split', cl(b'lang=en', payload_bytes=7)),
        ('small-cl-delayed', cl(b'lang=en', delay=0.15, payload_bytes=7)),
        ('large-cl-64k-split', cl(b'x' * 65536, payload_bytes=65536)),
        ('expect-100-wait-final', cl(b'lang=en', expect=True, payload_bytes=7)),
        ('expect-eager-body', cl(b'lang=en', expect=True, eager=True, payload_bytes=7)),
        ('chunked-split', chunked(b'7\r\nlang=en\r\n0\r\n\r\n', payload_bytes=7)),
        ('chunk-extension-wire-heavy', chunked(extension, payload_bytes=extension_count)),
        ('chunk-trailers-wire-heavy', chunked(trailers, payload_bytes=1)),
        ('pipeline-get-tail', cl(b'lang=en', pipeline=True, payload_bytes=7)),
        ('huge-cl-no-body', cl(None, 1073741824, complete=False, allow_forced=True)),
        ('incomplete-body', cl(b'lang=', 7, complete=False, allow_forced=True)),
        ('slow-drip', cl(b'x' * 16, 1024, drip_interval=drain_seconds / 2,
                         complete=False, allow_forced=True)),
        ('over-budget-complete', cl(b'x' * (drain_bytes * 2), payload_bytes=drain_bytes * 2)),
        ('over-budget-incomplete', cl(b'x' * (drain_bytes * 2), 1073741824,
                                    complete=False, allow_forced=True)),
    ]
    if only:
        unknown = sorted(set(only) - {name for name, _ in scenarios})
        if unknown:
            raise AssertionError('unknown split scenarios: %s' % ', '.join(unknown))
        scenarios = [(name, scenario) for name, scenario in scenarios if name in only]
    print('split rejection diagnostic thresholds (not production guarantees): ' + json.dumps({
        'drain_seconds': drain_seconds, 'drain_wire_bytes': drain_bytes,
        'client_absolute_deadline_seconds': deadline_seconds, 'policy': policy,
        'scenarios': [name for name, _ in scenarios]}), flush=True)
    failures = delivered = teardown = 0
    for name, scenario in scenarios:
        for attempt in range(1, repeats + 1):
            result = split_rejection_probe(port, authority, credential, scenario,
                                           deadline_seconds, drain_seconds, drain_bytes)
            result.update(scenario=name, attempt=attempt,
                          verdict=classify_split_result(result, policy))
            print('split rejection: ' + json.dumps(result, sort_keys=True), flush=True)
            delivered += result['passed']
            teardown += result['refusal_delivered'] and not result['passed']
            failures += result['verdict'] == 'failure'
    print('split rejection (policy=%s): %d passes, %d failures / %d samples '
          '[overall: %d clean-EOF, %d delivered-then-teardown]' %
          (policy, len(scenarios) * repeats - failures, failures,
           len(scenarios) * repeats, delivered, teardown))
    return 1 if failures else 0


def run_drain_resource_waves(port, authority, credential):
    """Held-open uploads: response delivery alone does not prove slot release.

    Completion logs are checked separately, after the server has stopped/flushed.
    Scheduling may admit fewer than 64 per wave; never assert exact admission.
    """
    def probe(barrier):
        with socket.create_connection(('127.0.0.1', port), timeout=3) as sock:
            sock.settimeout(3)
            barrier.wait(timeout=10)
            head = ('POST /changelang HTTP/1.1\r\nHost: ' + authority +
                    '\r\nAuthorization: ' + credential + '\r\nOrigin: http://' + authority +
                    '\r\nContent-Length: 10000\r\nConnection: close\r\n\r\nx')
            sock.sendall(head.encode('ascii'))
            # Parse a framed response, rather than merely finding a marker in
            # an arbitrary prefix. No request retry and no upload EOF are sent.
            response = http.client.HTTPResponse(sock)
            response.begin()
            payload = response.read()
            headers = {key.lower(): value for key, value in response.getheaders()}
            ok = marked_closed_refusal(response.status, headers, payload,
                                       response.length == 0 or response.chunked)
            # Retain the peer write side beyond the native deadline so that
            # client close cannot masquerade as timeout cancellation/release.
            threading.Event().wait(0.6)
            return ok

    for wave in range(3):
        barrier = threading.Barrier(80)
        with concurrent.futures.ThreadPoolExecutor(max_workers=80) as pool:
            results = list(pool.map(probe, [barrier] * 80))
        print('drain resource wave %d: %d/80 complete marked 403' %
              (wave + 1, sum(results)), flush=True)
        if not all(results):
            raise AssertionError('incomplete refusal in resource wave')


def check_drain_completion_log(path):
    rows = re.findall(r'rejection drain reason=(\S+) wire=(\d+) elapsed_ms=(\d+)',
                      path.read_text(errors='replace'))
    print('drain resource completions: %d (deadline: %d)' %
          (len(rows), sum(reason == 'deadline' for reason, _, _ in rows)), flush=True)
    # More than two full caps over three waves supports repeated reuse, not
    # exact admission or a hard realtime/resource upper-bound proof.
    if len(rows) <= 128 or any(reason != 'deadline' for reason, _, _ in rows):
        raise AssertionError('insufficient held-open deadline completion evidence')
    if any(int(wire) > 256 * 1024 for _, wire, _ in rows):
        raise AssertionError('wire drain budget exceeded')


def split_only_list(value):
    if not value:
        return None
    names = [name.strip() for name in value.split(',') if name.strip()]
    return names or None


def report_split_drain_reasons(path):
    """Diagnostic only: show which server-side close reason fired, if logged.

    Debug logging changes timing, so these numbers are evidence about reasons,
    never a substitute for the pass/fail counts of the instrumented run.
    """
    rows = re.findall(r'rejection drain reason=(\S+) wire=(\d+) elapsed_ms=(\d+)',
                      path.read_text(errors='replace'))
    counts = {}
    for reason, _, _ in rows:
        counts[reason] = counts.get(reason, 0) + 1
    summary = {'completions': len(rows), 'by_reason': counts,
               'max_wire': max([int(w) for _, w, _ in rows], default=0),
               'max_elapsed_ms': max([int(e) for _, _, e in rows], default=0),
               'log_supplied': bool(rows)}
    print('split drain reasons (diagnostic, debug logging changes timing): ' +
          json.dumps(summary, sort_keys=True), flush=True)


def marked_closed_refusal(status, headers, payload, complete):
    """Require explicit framing; a reset must never complete a close-delimited body."""
    length = headers.get('content-length')
    framed = (length is not None and length.isascii() and length.isdigit() and
              int(length) == len(payload))
    chunked = headers.get('transfer-encoding', '').lower() == 'chunked'
    return (status == 403 and complete and bool(payload) and
            headers.get('x-kangle-csrf-rejected') == '1' and
            headers.get('connection', '').lower() == 'close' and
            ((framed and 'transfer-encoding' not in headers) or
             (chunked and length is None)))


def run_classifier_selftest():
    """Offline controls: no executable, sockets, credentials or POST retries."""
    base = {'content-length': '1', 'connection': 'close',
            'x-kangle-csrf-rejected': '1'}
    cases = [(403, base, b'x', True, True),
             (200, base, b'x', True, False),
             (403, base, b'x', False, False),
             (403, base, b'', True, False)]
    for key in base:
        altered = dict(base)
        del altered[key]
        cases.append((403, altered, b'x', True, False))
    for length in ('0', '2', '-1', 'bad'):
        cases.append((403, dict(base, **{'content-length': length}), b'x', True, False))
    chunks = {'transfer-encoding': 'chunked', 'connection': 'close',
              'x-kangle-csrf-rejected': '1'}
    cases.append((403, chunks, b'x', True, True))
    cases.append((403, dict(base, **{'transfer-encoding': 'chunked'}), b'x', True, False))
    for status, headers, payload, complete, expected in cases:
        if marked_closed_refusal(status, headers, payload, complete) != expected:
            raise AssertionError('response classifier control failed')
    with tempfile.TemporaryDirectory(prefix='kangle-drain-controls-') as tmp:
        path = pathlib.Path(tmp) / 'completion.log'
        valid = 'rejection drain reason=deadline wire=1 elapsed_ms=253\n'
        controls = [('', False), (valid * 128, False),
                    (valid.replace('deadline', 'budget') * 129, False),
                    (valid.replace('wire=1 ', 'wire=262145 ') * 129, False),
                    (valid * 129, True)]
        for text, expected in controls:
            path.write_text(text, encoding='utf-8')
            try:
                check_drain_completion_log(path)
                accepted = True
            except AssertionError:
                accepted = False
            if accepted != expected:
                raise AssertionError('completion-log classifier control failed')
    # Policy controls: the same observations must be judged differently only by
    # the named rule, never by loosening the refusal contract itself.
    policy_controls = [
        ({'passed': True, 'refusal_delivered': True, 'acceptable_forced_close': False},
         {'strict': 'pass', 'delivery': 'pass', 'budget': 'pass'}),
        ({'passed': False, 'refusal_delivered': True, 'acceptable_forced_close': False},
         {'strict': 'failure', 'delivery': 'pass', 'budget': 'pass'}),
        ({'passed': False, 'refusal_delivered': False, 'acceptable_forced_close': False},
         {'strict': 'failure', 'delivery': 'failure', 'budget': 'failure'}),
        ({'passed': False, 'refusal_delivered': False, 'acceptable_forced_close': True},
         {'strict': 'failure', 'delivery': 'failure', 'budget': 'pass'}),
    ]
    for observation, expected in policy_controls:
        for policy, verdict in expected.items():
            if classify_split_result(observation, policy) != verdict:
                raise AssertionError('split policy control failed: %s' % policy)
    print('classifier selftest: %d response, %d log and %d policy control sets passed' %
          (len(cases), len(controls), len(policy_controls)))
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('binary', nargs='?')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--selftest', action='store_true',
                       help='run offline response and completion-log classifier controls')
    modes.add_argument('--drain-resources', action='store_true',
                       help='run three held-open 80-connection waves and verify completion logs')
    modes.add_argument('--split-rejection', action='store_true',
                        help='run only bounded raw-socket split-upload refusal checks')
    modes.add_argument('--manage-host', action='store_true',
                       help='verify the optional manage_host allowlist (DNS rebinding gate)')
    parser.add_argument('--split-repeats', type=int, default=3,
                        help='independent POST samples per split scenario (default: 3)')
    parser.add_argument('--split-deadline', type=float, default=3.0,
                        help='absolute per-connection client deadline in seconds (default: 3)')
    parser.add_argument('--split-drain-ms', type=float, default=250.0,
                        help='diagnostic drain-time threshold, not production guarantee (default: 250)')
    parser.add_argument('--split-drain-bytes', type=int, default=256 * 1024,
                        help='diagnostic drain-wire threshold, not production guarantee (default: 262144)')
    parser.add_argument('--split-policy', choices=('strict', 'delivery', 'budget'),
                        default='strict',
                        help='split-rejection pass rule; strict by default and unchanged')
    parser.add_argument('--split-only', default='',
                        help='comma-separated split scenario names to run (default: all)')
    parser.add_argument('--split-debug', action='store_true',
                        help='enable server debug logging and report close reasons; '
                             'debug logging changes timing, so counts stay diagnostic')
    args = parser.parse_args()
    if args.selftest:
        return run_classifier_selftest()
    if not args.binary:
        parser.error('binary is required unless --selftest is used')
    if not 1 <= args.split_repeats <= 20:
        parser.error('--split-repeats must be between 1 and 20')
    if not 0 < args.split_drain_ms <= 60000:
        parser.error('--split-drain-ms must be positive and at most 60000')
    if not args.split_drain_ms / 1000 < args.split_deadline <= 120:
        parser.error('--split-deadline must exceed the drain threshold and be at most 120')
    if not 1024 <= args.split_drain_bytes <= 16 * 1024 * 1024:
        parser.error('--split-drain-bytes must be between 1024 and 16777216')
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
<admin user="%s" password="%s" auth_type="basic" crypt="plain" admin_ips="127.0.0.1"%s/>
<lang>cn</lang>
<cache default="0" memory="0" disk="0"/>
<request action="allow"/><response action="allow"/>
</config>''' % (port, user, password,
               # Hand-written config form on purpose: mixed case, an IPv6
               # literal in brackets and a port suffix. The server must reduce
               # these to what a parsed Host header actually contains, otherwise
               # a stored port or pair of brackets could never match anything.
               '' if not args.manage_host else
               ' manage_host=" [FD00::5]:3311 | Admin.Example.Test:8080 "'), encoding='utf-8')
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

        proc = start_server(executable, root,
                            debug=args.drain_resources or args.split_debug)
        wait_for_port(port)

        if args.manage_host:
            # DNS rebinding needs an attacker-controlled Host that still passes
            # the same-origin check, so the gate must reject the authority before
            # credentials are examined. Local names stay valid for loopback tools.
            allowlisted = 'admin.example.test:%d' % port
            status, page, _ = request(port, 'GET', '/config', allowlisted, auth)
            check(status == 200, 'allowlisted authority can read the configuration', status)
            text = page.decode('utf-8', 'replace')
            match = re.search(r"var t='([^']+)'", text)
            check(match is not None, 'allowlisted page still issues a token')
            token = match.group(1)
            status, _, _ = request(port, 'GET', '/config',
                                   'evil.example.test:%d' % port, auth)
            check(status == 401, 'unknown authority refused before credentials', status)
            # The allowlist is matched against url->host, which carries neither
            # brackets nor a port, so a client-supplied port must not matter.
            status, _, _ = request(port, 'GET', '/config',
                                   'admin.example.test:9999', auth)
            check(status == 200, 'host with a port still matches the allowlist', status)
            status, _, _ = request(port, 'GET', '/config', '[fd00::5]', auth)
            check(status == 200, 'bracketed IPv6 authority matches the allowlist', status)
            status, _, _ = request(port, 'GET', '/config', '[fd00::5]:3311', auth)
            check(status == 200, 'bracketed IPv6 authority with a port matches', status)
            status, _, _ = request(port, 'GET', '/config', authority, auth)
            check(status == 200, 'local authority stays usable', status)
            form = urlencode({'lang': 'en'}).encode('ascii')
            hostile = dict(auth)
            hostile['Origin'] = 'http://evil.example.test:%d' % port
            hostile['Content-Type'] = 'application/x-www-form-urlencoded'
            status, _, _ = request(port, 'POST', '/changelang?_csrf=' + token,
                                   'evil.example.test:%d' % port, hostile, form)
            check(status == 401, 'unknown authority cannot write even with a valid token', status)
            status, _, _ = request(port, 'POST', '/changelang?_csrf=' + token,
                                   allowlisted,
                                   dict(auth, **{'Origin': 'http://admin.example.test:%d' % port,
                                                 'Content-Type': 'application/x-www-form-urlencoded'}),
                                   form)
            check(status in (200, 302), 'allowlisted authority can still submit', status)

            # Admin page round-trip: the field is normalised on submit and an
            # invalid value is refused without touching the stored configuration.
            status, page, _ = request(port, 'GET', '/config?item=6', allowlisted, auth)
            check(status == 200 and b'name=manage_host' in page and
                  b'admin.example.test' in page,
                  'admin page exposes the host allowlist', status)
            post = dict(auth, **{'Origin': 'http://admin.example.test:%d' % port,
                                 'Content-Type': 'application/x-www-form-urlencoded'})
            update = urlencode({'user': user, 'password': password,
                                'auth_type': 'basic', 'admin_ips': '127.0.0.1',
                                'manage_host': ' EVIl.example.test || admin.example.test '}
                               ).encode('ascii')
            status, _, _ = request(port, 'POST', '/configsubmit?item=6&_csrf=' + token,
                                   allowlisted, post, update)
            check(status in (200, 302), 'allowlist update accepted', status)
            stored = config.read_text(encoding='utf-8')
            check('evil.example.test|admin.example.test' in stored,
                  'allowlist stored normalised', stored[-200:])
            status, _, _ = request(port, 'GET', '/config',
                                   'evil.example.test:%d' % port, auth)
            check(status == 200, 'newly allowed authority takes effect', status)
            bad = urlencode({'user': user, 'password': password, 'auth_type': 'basic',
                             'admin_ips': '127.0.0.1',
                             'manage_host': "bad'host"}).encode('ascii')
            _, body, _ = request(port, 'POST', '/configsubmit?item=6&_csrf=' + token,
                                 allowlisted, post, bad)
            check(b'manage_host accepts only' in body,
                  'invalid allowlist is rejected', body[:120])
            check('evil.example.test|admin.example.test' in
                  config.read_text(encoding='utf-8'),
                  'rejected value did not overwrite the configuration')
            # The page path must reduce the same way the config file path does.
            with_port = urlencode({'user': user, 'password': password,
                                   'auth_type': 'basic', 'admin_ips': '127.0.0.1',
                                   'manage_host': 'Sub.Example.Test:8443'}
                                  ).encode('ascii')
            status, _, _ = request(port, 'POST', '/configsubmit?item=6&_csrf=' + token,
                                   allowlisted, post, with_port)
            check(status in (200, 302), 'allowlist entry written with a port accepted', status)
            stored = config.read_text(encoding='utf-8')
            check('sub.example.test' in stored and ':8443' not in stored,
                  'submitted port dropped from the stored entry', stored[-200:])
            status, _, _ = request(port, 'GET', '/config',
                                   'sub.example.test:%d' % port, auth)
            check(status == 200, 'entry submitted with a port still matches', status)
            # The console edits policy and credentials independently: a submit
            # without a password must update admin_ips/manage_host and leave the
            # stored credential byte-for-byte untouched. The allowlist now holds
            # only sub.example.test, so drive this from that authority.
            current = 'sub.example.test:%d' % port
            policy_post = dict(auth, **{'Origin': 'http://sub.example.test:%d' % port,
                                        'Content-Type': 'application/x-www-form-urlencoded'})
            before = config.read_text(encoding='utf-8')
            policy_only = urlencode({'auth_type': 'basic', 'admin_ips': '127.0.0.1',
                                     'manage_host': 'admin.example.test|policy.example.test'}
                                    ).encode('ascii')
            status, _, _ = request(port, 'POST', '/configsubmit?item=6&_csrf=' + token,
                                   current, policy_post, policy_only)
            check(status in (200, 302), 'policy-only submit accepted', status)
            stored = config.read_text(encoding='utf-8')
            check('admin.example.test|policy.example.test' in stored,
                  'policy-only submit stored the allowlist', stored[-200:])
            check('password="%s"' % password in stored,
                  'policy-only submit left the password unchanged', stored[-200:])
            check('password="%s"' % password in before, 'fixture sanity: password on disk')
            status, _, _ = request(port, 'GET', '/config',
                                   'policy.example.test:%d' % port, auth)
            check(status == 200, 'policy-only entry takes effect', status)
            # The allowlist now holds policy.example.test; keep driving from a
            # host that is still allowed.
            current = 'policy.example.test:%d' % port
            policy_post = dict(auth, **{'Origin': 'http://policy.example.test:%d' % port,
                                        'Content-Type': 'application/x-www-form-urlencoded'})
            bad_policy = urlencode({'auth_type': 'basic', 'admin_ips': '127.0.0.1',
                                    'manage_host': "bad'host"}).encode('ascii')
            _, body, _ = request(port, 'POST', '/configsubmit?item=6&_csrf=' + token,
                                 current, policy_post, bad_policy)
            check(b'manage_host accepts only' in body,
                  'policy-only invalid allowlist is rejected', body[:120])
            check('admin.example.test|policy.example.test' in
                  config.read_text(encoding='utf-8'),
                  'policy-only rejection did not overwrite the configuration')
            empty_submit = urlencode({'auth_type': 'basic'}).encode('ascii')
            _, body, _ = request(port, 'POST', '/configsubmit?item=6&_csrf=' + token,
                                 current, policy_post, empty_submit)
            check(b'password' in body.lower(),
                  'policy-only submit without policy fields is refused', body[:160])
            print('manage host allowlist: %d checks passed' % checks)
            return 0

        if args.drain_resources or args.split_rejection:
            initial_config = config.read_bytes()
            if args.drain_resources:
                run_drain_resource_waves(port, authority, credential)
                result = 0
            else:
                result = run_split_rejection(port, authority, credential, args.split_repeats,
                                            args.split_deadline, args.split_drain_ms / 1000,
                                            args.split_drain_bytes, args.split_policy,
                                            split_only_list(args.split_only))
            # Read through management first, to synchronize past request dispatch
            # before checking the private on-disk configuration for side effects.
            status, _, _ = request(port, 'GET', '/config', authority, auth)
            check(status == 200, 'management remains responsive after refusal probes')
            check(config.read_bytes() == initial_config, 'refusal probes did not mutate configuration')
            if args.drain_resources:
                stop_server(proc, executable)
                proc._kangle_log.close()
                proc = None
                check_drain_completion_log(root / 'console.log')
            elif args.split_debug:
                stop_server(proc, executable)
                proc._kangle_log.close()
                proc = None
                report_split_drain_reasons(root / 'console.log')
            print('post-probe responsiveness/configuration: %d checks passed' % checks)
            return result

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


def start_server(executable, root, debug=False):
    import subprocess
    log = open(str(root / 'console.log'), 'wb')
    command = [str(executable), '-n', '-g']
    if debug:
        command.extend(['-d', '5'])
    proc = subprocess.Popen(command, cwd=str(root),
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
