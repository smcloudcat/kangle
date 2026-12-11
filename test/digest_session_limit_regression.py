#!/usr/bin/env python3
"""Pin the Digest session table at MAX_DIGEST_SESSION (65536) entries.

Every 401 challenge inserts a session, so the table is the only thing keeping an
anonymous client from growing it without bound.  docs/authentication.md claims
"65536 entries, the least recently active are evicted first"; this test makes
that claim falsifiable in both directions:

  * with exactly 65536 sessions alive nothing has been evicted yet (the check
    is `> MAX`, not `>=`), so the very first nonce still verifies
  * one more challenge pushes the size past the cap and the table drops exactly
    one entry -- the one that has been idle longest, not the whole table
  * the newest nonce still verifies afterwards, so the eviction is a single
    oldest-entry drop and the table keeps serving

Cost: 65537 challenges, roughly 30 s against a loopback listener.  A real
65536-entry cap cannot be reached any cheaper.  The run refuses to exceed 240 s
because sessions also expire after MAX_SESSION_LIFETIME (300 s); a slower run
would "evict" the oldest session for the wrong reason and prove nothing.

Run: python test/digest_session_limit_regression.py build/kangle
"""
import http.client
import os
import pathlib
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from digest_auth_regression import PATH, PASSWORD, USER, credential  # noqa: E402
from runtime_fixture import copy_server, stop_server  # noqa: E402

SESSION_CAP = 65536     # MAX_DIGEST_SESSION in include/KHttpDigestAuth.h
WALL_CLOCK_LIMIT = 240  # stay clear of MAX_SESSION_LIFETIME (300 s)


class Server:
    def __init__(self, binary):
        self.tmp = tempfile.mkdtemp(prefix='kangle-digest-cap-')
        self.root = pathlib.Path(self.tmp)
        for name in ('etc', 'ext', 'bin', 'var', 'tmp', 'log', 'www', 'webadmin'):
            (self.root / name).mkdir()
        with socket.socket() as reserve:
            reserve.bind(('127.0.0.1', 0))
            self.port = reserve.getsockname()[1]
        (self.root / 'etc' / 'config.xml').write_text(
            '<config><worker_thread>2</worker_thread><auth_delay>0</auth_delay>\n'
            '<listen ip="127.0.0.1" port="%d" type="manage"/>\n'
            '<admin user="%s" password="%s" auth_type="Digest" crypt="plain"/>\n'
            '<cache default="0" memory="0" disk="0"/>\n'
            '<request action="allow"/><response action="allow"/>\n'
            '</config>' % (self.port, USER, PASSWORD), encoding='utf-8')
        self.executable = copy_server(binary, str(self.root / 'bin'))
        self.log = (self.root / 'console.log').open('ab')
        self.proc = subprocess.Popen([self.executable, '-n', '-g'],
                                     stdout=self.log, stderr=self.log)
        self.conn = None
        self.realm = None
        self.duplicates = 0
        self.seen_nonces = set()

    def wait_ready(self):
        deadline = time.monotonic() + 15
        while True:
            if self.proc.poll() is not None:
                raise AssertionError('server exited before readiness')
            try:
                with socket.create_connection(('127.0.0.1', self.port), timeout=.2):
                    return
            except OSError:
                if time.monotonic() >= deadline:
                    raise AssertionError('management listener did not start')

    def _connection(self):
        if self.conn is None:
            self.conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=30)
        return self.conn

    def drop_connection(self):
        if self.conn is not None:
            try:
                self.conn.close()
            finally:
                self.conn = None

    def tail(self):
        try:
            with (self.root / 'console.log').open('rb') as log:
                return log.read()[-1200:].decode('utf-8', 'replace')
        except OSError:
            return ''

    def request(self, authorization=None):
        """One request on a reused keep-alive connection.

        A keep-alive connection can be closed between requests (the server's
        own timers, a burst of them at once); that is not a failure of what is
        being measured, so it is retried on a fresh connection.  Three failures
        in a row are real, and the server log goes into the message.
        """
        failure = None
        for _ in range(3):
            conn = self._connection()
            headers = {'Host': 'localhost:%d' % self.port}
            if authorization is not None:
                headers['Authorization'] = authorization
            try:
                conn.request('GET', PATH, headers=headers)
                response = conn.getresponse()
                body = response.read()
                return response.status, dict(response.getheaders()), body
            except (http.client.HTTPException, OSError) as error:
                failure = error
                self.drop_connection()
        raise AssertionError('three requests in a row failed (%r); server log tail: %s'
                             % (failure, self.tail()))

    def mint(self, count):
        """Ask until `count` new nonces distinct across ALL batches are seen.

        Returns the nonces in first-seen order, which -- because each distinct
        nonce creates exactly one session -- is also the LRU order.

        Duplicates are not an error: KHttpDigestAuth::init() drops a session
        whose nonce is already in the table (it silently returns), so a
        repeated nonce adds no session and must be skipped, not counted.  They
        do happen on Windows -- the CRT's rand() only has 15 bits
        (RAND_MAX == 0x7fff) and 65537 challenges produced ~4300 repeats, while
        glibc's 31-bit rand() produced 0-1 (see docs/authentication.md).
        """
        nonces = []
        seen = self.seen_nonces
        # Keep this across batches: mint(1) after the initial fill must create
        # a NEW session, not reuse one of the 65536 existing Windows nonces.
        attempts = 0
        limit = 3 * count + 1000
        while len(nonces) < count:
            if attempts > limit:
                raise AssertionError(
                    'only %d distinct nonces after %d challenges, so the session '
                    'table is not growing one entry per challenge'
                    % (len(nonces), attempts))
            attempts += 1
            status, headers, _ = self.request()
            if status != 401:
                raise AssertionError('challenge %d returned %d, expected 401'
                                     % (attempts - 1, status))
            challenge = headers.get('WWW-Authenticate', '')
            match = re.search(r'nonce="([^"]+)"', challenge)
            if not match:
                raise AssertionError('challenge %d carried no nonce: %r'
                                     % (attempts - 1, challenge))
            if self.realm is None:
                found = re.search(r'realm="([^"]+)"', challenge)
                if not found:
                    raise AssertionError('no realm in %r' % challenge)
                self.realm = found.group(1)
            nonce = match.group(1)
            if nonce in seen:
                continue        # the server refused to add a second session
            seen.add(nonce)
            nonces.append(nonce)
        self.duplicates += attempts - count
        return nonces

    def close(self):
        self.drop_connection()
        try:
            stop_server(self.proc, self.executable)
        finally:
            self.log.close()
            shutil.rmtree(self.tmp, ignore_errors=True)


def check_mint_fixture():
    """Exercise the real mint implementation without sockets or randomness."""
    server = object.__new__(Server)
    server.realm = 'fixture'
    server.duplicates = 0
    server.seen_nonces = set()
    values = iter(('a', 'a', 'b', 'a', 'c'))
    server.request = lambda: (
        401, {'WWW-Authenticate': 'nonce="%s"' % next(values)}, b'')
    if server.mint(2) != ['a', 'b']:
        raise AssertionError('within-batch duplicate counted as a new session')
    if server.mint(1) != ['c']:
        raise AssertionError('cross-batch duplicate counted as a new session')
    if server.duplicates != 2 or server.seen_nonces != {'a', 'b', 'c'}:
        raise AssertionError('duplicate accounting or persistent nonce set is wrong')
    print('digest mint fixture: PASS (within-batch and cross-batch collisions)')


def checks(binary):
    check_mint_fixture()
    server = Server(binary)
    try:
        server.wait_ready()
        passed = 0

        def expect(condition, message):
            nonlocal passed
            assert condition, message
            passed += 1

        started = time.monotonic()

        # Fill the table to exactly the cap.  Nothing has verified yet, so the
        # LRU list is still in creation order: nonces[0] is the front.
        nonces = server.mint(SESSION_CAP)
        status, _, _ = server.request(credential(server.realm, nonces[-1], PATH))
        expect(status == 200,
               'the newest of %d sessions verifies, got %d' % (SESSION_CAP, status))

        # One more challenge.  Only the newest nonce was touched above, and it
        # was already at the end of the LRU list, so the front is still
        # nonces[0] and it is the session about to be dropped.
        extra = server.mint(1)

        # Exactly one entry goes, not the whole table: the second oldest and
        # the brand new one both still verify.
        status, _, _ = server.request(credential(server.realm, nonces[1], PATH))
        expect(status == 200,
               'only one session is dropped, so the second oldest still verifies, got %d'
               % status)
        status, _, _ = server.request(credential(server.realm, extra[0], PATH))
        expect(status == 200,
               'the newest session survives the eviction and still verifies, got %d'
               % status)

        # The oldest is gone.  This also pins the cap from below: the drop only
        # happens if the insert made the size exceed 65536, i.e. the table was
        # already holding all 65536 sessions -- not 65535.
        status, headers, _ = server.request(credential(server.realm, nonces[0], PATH))
        expect(status == 401,
               'the %dth session evicts the oldest one, got %d'
               % (SESSION_CAP + 1, status))
        expect('stale=true' in headers.get('WWW-Authenticate', ''),
               'the evicted session is reported as stale (the password was right,'
               ' only the nonce session is gone): %r'
               % headers.get('WWW-Authenticate', ''))

        elapsed = time.monotonic() - started
        expect(elapsed < WALL_CLOCK_LIMIT,
               'the run stayed clear of the %d s session lifetime: %.1f s'
               % (WALL_CLOCK_LIMIT, elapsed))
        print('digest session limit: %d distinct challenges in %.1f s (%d duplicate'
              ' nonces skipped)' % (SESSION_CAP + 1, elapsed, server.duplicates))
        return passed
    finally:
        server.close()


def main():
    if len(sys.argv) < 2:
        print('usage: digest_session_limit_regression.py <path-to-kangle>')
        return 2
    binary = os.path.abspath(sys.argv[1])
    if not os.path.exists(binary):
        print('no such binary: %s' % binary)
        return 2
    passed = checks(binary)
    print('digest session limit: %d checks passed' % passed)
    return 0


if __name__ == '__main__':
    sys.exit(main())
