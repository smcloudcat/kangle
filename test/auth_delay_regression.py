#!/usr/bin/env python3
"""`<auth_delay>` delays a *failed credential*, and must not spend a worker on it.

Run: python3 test/auth_delay_regression.py /path/to/kangle

Two things the ledger asserted that are checked behaviourally:

  * The delay applies to requests that **carry** credentials and fail
    (`RQ_HAS_AUTHORIZATION`), not to the first challenge.  With
    `<auth_delay>2</auth_delay>` a bad Digest attempt comes back 401 after
    roughly two seconds, while an anonymous request is challenged immediately.
    The two-second window also catches a double sleep: `send_auth2` and
    `KAuthSource::Open` both sleep on the same flag, and only one of them may
    run for a given request (four seconds would fail the upper bound);
  * with `<worker_thread>1</worker_thread>`, a static request on a *different*
    listener issued while that 401 is pending is served in well under a second:
    the delay sleeps the fiber, it does not hold the only worker thread.

With `<auth_delay>0</auth_delay>` the same bad credential is rejected at once,
so the two seconds above are the delay and not request overhead.

Negative control: keep the test's expectation at two seconds but configure
`auth_delay=0`; the lower bound fails with "returned the 401 after only
0.02s".
"""
import http.client
import pathlib
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from runtime_fixture import copy_server, stop_server

DELAY = 2


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


class Instance:
    def __init__(self, binary, auth_delay):
        self.root = pathlib.Path(tempfile.mkdtemp(prefix='kangle-auth-delay-'))
        for name in ('etc', 'ext', 'bin', 'var', 'tmp', 'log', 'www', 'webadmin'):
            (self.root / name).mkdir()
        (self.root / 'www' / 'index.html').write_text('ok', encoding='utf-8')
        self.manage = free_port()
        self.http = free_port()
        # One worker thread on purpose: if the delay held a worker, the static
        # listener could not answer while the 401 is pending.
        (self.root / 'etc' / 'config.xml').write_text(
            '<config><worker_thread>1</worker_thread><auth_delay>%d</auth_delay>\n'
            '<listen ip="127.0.0.1" port="%d" type="manage"/>\n'
            '<listen ip="127.0.0.1" port="%d" type="http"/>\n'
            '<admin user="probe" password="probe" auth_type="Digest" crypt="plain"/>\n'
            '<cache default="0" memory="0" disk="0"/>\n'
            '<request action="allow"/><response action="allow"/>\n'
            "<vhs><mime_type ext='html' type='text/plain'/></vhs>\n"
            "<vh name='plain' doc_root='www' inherit='on'><host>plain.test</host></vh>\n"
            '</config>' % (auth_delay, self.manage, self.http), encoding='utf-8')
        self.executable = copy_server(binary, str(self.root / 'bin'))
        self.log = (self.root / 'console.log').open('wb')
        self.proc = subprocess.Popen([self.executable, '-n', '-g'],
                                     stdout=self.log, stderr=self.log)

    def wait_ready(self, ports, timeout=20):
        deadline = time.monotonic() + timeout
        for port in ports:
            while True:
                if self.proc.poll() is not None:
                    raise AssertionError('server exited before readiness: %s' % self.tail())
                try:
                    with socket.create_connection(('127.0.0.1', port), timeout=.2):
                        break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise AssertionError('listener %d did not start: %s'
                                             % (port, self.tail()))
                    time.sleep(.05)

    def anonymous_401(self, port):
        return self._request_401(port, None)

    def rejected_401(self, port):
        # A Digest attempt that cannot verify: the delay is applied to requests
        # that *carry* credentials and fail, not to the first challenge.
        return self._request_401(
            port, 'Digest username="probe", realm="kangle", nonce="00", uri="/", response="%s"'
            % ('0' * 32))

    def _request_401(self, port, authorization):
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=30)
        try:
            begin = time.monotonic()
            headers = {'Host': 'localhost:%d' % port}
            if authorization is not None:
                headers['Authorization'] = authorization
            conn.request('GET', '/', headers=headers)
            response = conn.getresponse()
            body = response.read()
            elapsed = time.monotonic() - begin
            return response.status, dict(response.getheaders()), body, elapsed
        finally:
            conn.close()

    def static_get(self, port, path='/index.html'):
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=30)
        try:
            begin = time.monotonic()
            conn.request('GET', path, headers={'Host': 'plain.test'})
            response = conn.getresponse()
            body = response.read()
            elapsed = time.monotonic() - begin
            return response.status, dict(response.getheaders()), body, elapsed
        finally:
            conn.close()

    def tail(self):
        try:
            return self.root.joinpath('console.log').read_text(encoding='utf-8',
                                                               errors='replace')[-1200:]
        except OSError:
            return '(no log)'

    def close(self):
        stop_server(self.proc, self.executable)
        self.log.close()
        shutil.rmtree(str(self.root), ignore_errors=True)


def delayed_challenge(binary, checks):
    instance = Instance(binary, DELAY)
    try:
        instance.wait_ready((instance.manage, instance.http))
        result = {}
        begin = time.monotonic()

        def anonymous():
            result['response'] = instance.rejected_401(instance.manage)

        thread = threading.Thread(target=anonymous)
        thread.start()
        # Give the delayed request time to reach the sleep, then ask the other
        # listener for a file. One worker thread exists in this instance.
        time.sleep(.3)
        status, headers, body, elapsed = instance.static_get(instance.http)
        checks.append('static while a 401 is pending: %d in %.2fs' % (status, elapsed))
        assert status == 200 and body == b'ok', \
            'the static listener must still answer during the auth delay: %d %r' % (status, body)
        assert elapsed < 1.0, \
            'the static request waited %.2fs behind the auth delay: the delay is holding a worker' % elapsed
        static_elapsed = elapsed

        thread.join(30)
        assert not thread.is_alive(), 'the anonymous request never completed'
        status, headers, body, elapsed = result['response']
        checks.append('anonymous 401 after %.2fs' % elapsed)
        assert status == 401, 'anonymous request must be challenged, got %d' % status
        assert 'Digest' in headers.get('WWW-Authenticate', ''), \
            'the challenge must name the scheme: %r' % headers.get('WWW-Authenticate')
        assert elapsed >= DELAY - 0.15, \
            'auth_delay=%d returned the 401 after only %.2fs' % (DELAY, elapsed)
        assert elapsed <= DELAY + 1.0, \
            'auth_delay=%d took %.2fs - more than one delay: send_auth2 and ' \
            'KAuthSource::Open may both be sleeping on this request' % (DELAY, elapsed)
        assert static_elapsed < elapsed, \
            'the static request (%.2fs) did not finish inside the auth delay (%.2fs)' \
            % (static_elapsed, elapsed)

        # The first challenge carries no credentials, so it must not be delayed:
        # the delay is for failed attempts, not for handing out the realm.
        status, headers, body, elapsed = instance.anonymous_401(instance.manage)
        checks.append('anonymous challenge under auth_delay=%d in %.2fs' % (DELAY, elapsed))
        assert status == 401, 'anonymous request must be challenged, got %d' % status
        assert elapsed < 1.0, \
            'the initial challenge was delayed by %.2fs - auth_delay should only ' \
            'apply to requests that carry credentials' % elapsed
        assert instance.proc.poll() is None, 'the process is still running'
    finally:
        instance.close()


def immediate_challenge(binary, checks):
    instance = Instance(binary, 0)
    try:
        instance.wait_ready((instance.manage,))
        status, headers, body, elapsed = instance.rejected_401(instance.manage)
        checks.append('rejected credential 401 with auth_delay=0 in %.2fs' % elapsed)
        assert status == 401, 'anonymous request must be challenged, got %d' % status
        assert elapsed < .6, 'with auth_delay=0 the 401 took %.2fs' % elapsed
    finally:
        instance.close()


def main():
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    if sys.flags.optimize:
        raise SystemExit('auth delay regression refuses optimized Python (-O/PYTHONOPTIMIZE)')
    binary = str(pathlib.Path(sys.argv[1]).resolve(strict=True))
    checks = []
    delayed_challenge(binary, checks)
    immediate_challenge(binary, checks)
    for line in checks:
        print('  - ' + line)
    print('auth delay regression: PASS (%d checks)' % len(checks))


if __name__ == '__main__':
    main()
