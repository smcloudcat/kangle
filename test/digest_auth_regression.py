#!/usr/bin/env python3
"""Pin what the Digest implementation actually guarantees.

docs/authentication.md claims a specific set of properties, and several of them
are narrower than RFC 2617. Each claim here is exercised against a real
management listener, so the document cannot drift away from the code:

  * an anonymous request gets a Digest challenge with realm/qop/nonce
  * a correct response is accepted; MD5 is the only algorithm
  * the response is bound to the nonce, the request URI, and the client IP
  * nc is only format-checked: a captured header replays from the same IP,
    for the same URI, until the nonce session expires (documented limitation)
  * a nonce the server never issued is refused even with a correct response
  * a failed verification makes the next challenge carry stale=true

Run: python test/digest_auth_regression.py build/kangle
"""
import hashlib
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
from runtime_fixture import copy_server, stop_server  # noqa: E402

USER = 'admin'
PASSWORD = 'correct horse battery staple'
PATH = '/config'


def md5(text):
    return hashlib.md5(text.encode('utf-8')).hexdigest()


def credential(realm, nonce, uri, nc='00000001', cnonce='0a4f113b',
               method='GET', password=PASSWORD, user=USER, qop='auth',
               algorithm=None, response=None, digest='md5'):
    """Build an Authorization value the way a browser would."""
    def hash_of(text):
        return (md5(text) if digest == 'md5'
                else hashlib.sha256(text.encode('utf-8')).hexdigest())

    ha1 = hash_of('%s:%s:%s' % (user, realm, password))
    ha2 = hash_of('%s:%s' % (method, uri))
    if qop:
        expected = hash_of('%s:%s:%s:%s:%s:%s' % (ha1, nonce, nc, cnonce, qop, ha2))
    else:
        expected = hash_of('%s:%s:%s' % (ha1, nonce, ha2))
    parts = ['username="%s"' % user,
             'realm="%s"' % realm,
             'nonce="%s"' % nonce,
             'uri="%s"' % uri,
             'response="%s"' % (response if response is not None else expected)]
    if algorithm is not None:
        parts.append('algorithm=%s' % algorithm)
    if qop:
        parts += ['qop=%s' % qop, 'nc=%s' % nc, 'cnonce="%s"' % cnonce]
    return 'Digest ' + ', '.join(parts)


class Server:
    def __init__(self, binary):
        self.tmp = tempfile.mkdtemp(prefix='kangle-digest-')
        self.root = pathlib.Path(self.tmp)
        for name in ('etc', 'ext', 'bin', 'var', 'tmp', 'log', 'www', 'webadmin'):
            (self.root / name).mkdir()
        with socket.socket() as reserve:
            reserve.bind(('127.0.0.1', 0))
            self.port = reserve.getsockname()[1]
        # admin_ips is left empty on purpose: the peer-address binding is what
        # this test measures, and an allowlist would mask it with a 401 that
        # never reached the credential check.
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

    def request(self, authorization=None, path=PATH, source='127.0.0.1'):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=15,
                                          source_address=(source, 0))
        headers = {'Host': 'localhost:%d' % self.port}
        if authorization is not None:
            headers['Authorization'] = authorization
        conn.request('GET', path, headers=headers)
        response = conn.getresponse()
        body = response.read()
        conn.close()
        return response.status, dict(response.getheaders()), body

    def challenge(self, path=PATH, source='127.0.0.1'):
        status, headers, body = self.request(None, path, source)
        assert status == 401, 'anonymous request must be challenged, got %d' % status
        header = headers.get('WWW-Authenticate', '')
        fields = dict(re.findall(r'(\w+)="?([^",]+)"?', header))
        return header, fields

    def close(self):
        try:
            stop_server(self.proc, self.executable)
        finally:
            self.log.close()
            shutil.rmtree(self.tmp, ignore_errors=True)


def checks(binary):
    server = Server(binary)
    try:
        server.wait_ready()
        passed = 0

        def expect(condition, message):
            nonlocal passed
            assert condition, message
            passed += 1

        header, fields = server.challenge()
        expect(header.startswith('Digest '), 'the challenge is a Digest challenge: %r' % header)
        expect(fields.get('realm') == 'kangle',
               'the management realm is the program name: %r' % fields.get('realm'))
        expect(fields.get('qop') == 'auth', 'only qop=auth is offered: %r' % fields.get('qop'))
        expect('algorithm' not in fields, 'no algorithm parameter is offered, so MD5 is implied')
        nonce = fields.get('nonce', '')
        expect(len(nonce) > 8, 'the challenge carries a nonce: %r' % nonce)

        good = credential(fields['realm'], nonce, PATH)
        status, _, body = server.request(good)
        expect(status == 200, 'a correct MD5 response is accepted, got %d' % status)

        # Documented limitation: nc is parsed but never compared, so the exact
        # same header is still valid. It is bound to the nonce, the URI and the
        # client IP only.
        status, _, _ = server.request(good)
        expect(status == 200,
               'A-01: a captured header replays from the same IP for the same URI, got %d' % status)

        status, _, _ = server.request(good, path='/')
        expect(status == 401,
               'the response is bound to its URI: replay against another path got %d' % status)

        status, headers, _ = server.request(good, source='127.0.0.2')
        expect(status == 401,
               'the response is bound to the client IP: replay from 127.0.0.2 got %d' % status)
        # stale=true means "the password was right, fetch a new nonce". It is
        # only raised on that path, not for a wrong password.
        expect('stale=true' in headers.get('WWW-Authenticate', ''),
               'a valid response for a dead session asks for a new nonce: %r'
               % headers.get('WWW-Authenticate', ''))

        status, _, _ = server.request(
            credential(fields['realm'], nonce, PATH, password='wrong'))
        expect(status == 401, 'a wrong password is refused, got %d' % status)

        status, headers, _ = server.request(
            credential(fields['realm'], nonce, PATH, user='other'))
        expect(status == 401, 'a wrong user is refused, got %d' % status)
        expect('stale=true' not in headers.get('WWW-Authenticate', ''),
               'a wrong user is not told the nonce is stale: %r'
               % headers.get('WWW-Authenticate', ''))

        status, _, _ = server.request(
            credential(fields['realm'], nonce, PATH, nc='0000001'))
        expect(status == 401, 'nc must be eight hex digits, got %d' % status)

        status, _, _ = server.request(
            credential(fields['realm'], nonce, PATH, qop=''))
        expect(status == 401, 'a response without qop=auth is refused, got %d' % status)

        # The algorithm parameter is neither emitted nor read: a client that
        # declares SHA-256 but sends an MD5 response is accepted, and a client
        # that really computes SHA-256 is refused. Both halves are pinned.
        status, _, _ = server.request(
            credential(fields['realm'], nonce, PATH, algorithm='SHA-256'))
        expect(status == 200,
               'A-02: the algorithm parameter is ignored, an MD5 response declaring '
               'SHA-256 is accepted, got %d' % status)

        status, _, _ = server.request(
            credential(fields['realm'], nonce, PATH, algorithm='SHA-256', digest='sha256'))
        expect(status == 401,
               'RFC 7616 SHA-256 digests are not implemented, got %d' % status)

        # A nonce the server never issued cannot be used even with a response
        # that hashes correctly for it: the session table is the authority.
        forged = credential(fields['realm'], 'deadbeefdeadbeef', PATH)
        status, _, _ = server.request(forged)
        expect(status == 401, 'an unissued nonce is refused, got %d' % status)

        return passed
    finally:
        server.close()


def main():
    if len(sys.argv) < 2:
        print('usage: digest_auth_regression.py <path-to-kangle>')
        return 2
    binary = os.path.abspath(sys.argv[1])
    if not os.path.exists(binary):
        print('no such binary: %s' % binary)
        return 2
    passed = checks(binary)
    print('digest auth: %d checks passed' % passed)
    return 0


if __name__ == '__main__':
    sys.exit(main())
