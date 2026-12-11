#!/usr/bin/env python3
"""Checks that a management password cannot be read back out of config.xml.

Usage: python test/password_storage_regression.py /absolute/path/to/kangle
       python test/password_storage_regression.py --selftest
Uses a private temporary installation, a dynamic loopback listener and throwaway
credentials; no external network access.

What is proven here:
  * the stored-form helpers accept exactly one password, and refuse malformed
    or legacy values instead of guessing which hash they might have been
  * a config that still holds a clear-text password keeps authenticating, so
    the change is not a forced migration of existing installations
  * rotating the password through the real native form stores
    sha256$salt$digest with crypt="sha256" and leaves no copy of the new
    password anywhere in the file
  * the new password authenticates, the old one does not, and both survive a
    restart because the file, not memory, is the source of truth
  * a config that still holds a legacy md5 value keeps authenticating
  * switching to Digest stores the legacy HA1 value and says why, because a
    salted hash can never satisfy the digest handshake
  * a real first start from the shipped template reaches the marker path: it
    writes a salted hash into config.xml, leaves the generated password only in
    the 0600 sidecar, refuses browser writes until it is rotated, and deletes
    the sidecar when it is

Not proven: the console UI and Digest handshakes (only the stored form is
checked).
"""
import base64
import hashlib
import http.client
import os
import pathlib
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlencode
from runtime_fixture import copy_server, stop_server

if sys.flags.optimize:
    raise SystemExit('password storage regression refuses optimized Python (-O/PYTHONOPTIMIZE)')

ROOT = pathlib.Path(__file__).resolve().parent.parent

UNIT_MAIN = r'''
#include "KPasswordHash.h"
#include <cstdio>
#include <string>

static int failures = 0;
static void check(bool ok, const char* name) {
	std::printf("%s: %s\n", ok ? "PASS" : "FAIL", name);
	if (!ok) ++failures;
}
int main() {
	unsigned char salt[16];
	for (int i = 0; i < 16; ++i) salt[i] = (unsigned char)i;
	std::string a, b;
	check(kpassword_hash_with_salt("s3cret", salt, 16, a), "hash with a fixed salt succeeds");
	check(kpassword_hash_with_salt("s3cret", salt, 16, b), "same salt is reproducible");
	check(a == b, "fixed salt produces a stable value");
	check(a.compare(0, 7, "sha256$") == 0, "stored value carries the format prefix");
	check(a.size() == 7 + 32 + 1 + 64, "stored value is salt + separator + digest");
	check(kpassword_is_sha256(a.c_str()), "prefix is recognised");
	check(kpassword_verify("s3cret", a.c_str()), "the right password verifies");
	check(!kpassword_verify("s3creT", a.c_str()), "a wrong password is refused");
	check(!kpassword_verify("", a.c_str()), "an empty password is refused");
	check(!kpassword_verify("s3cret", "sha256$"), "a truncated value is refused");
	check(!kpassword_verify("s3cret", "sha256$0011$"), "a missing digest is refused");
	check(!kpassword_verify("s3cret", "sha256$zz$"), "a non-hex salt is refused");
	check(!kpassword_verify("s3cret", "sha256$000102030405060708090a0b0c0d0e0f$00"),
		"a short digest is refused");
	check(kpassword_is_sha256("sha256$"), "prefix check is purely syntactic");
	// Legacy values must not be mistaken for the new form.
	check(!kpassword_is_sha256("d41d8cd98f00b204e9800998ecf8427e"), "md5 is not sha256");
	check(!kpassword_verify("s3cret", "d41d8cd98f00b204e9800998ecf8427e"),
		"md5 values are not verified here");
	check(!kpassword_verify("s3cret", "s3cret"), "clear text is not verified here");
	// Uppercase hex in a stored value stays acceptable.
	std::string upper = a;
	for (std::size_t i = 7; i < upper.size(); ++i) {
		if (upper[i] >= 'a' && upper[i] <= 'f') upper[i] = (char)(upper[i] - 32);
	}
	check(kpassword_verify("s3cret", upper.c_str()), "uppercase hex verifies");
	// A one-bit difference in the digest must fail.
	std::string flipped = a;
	flipped[flipped.size() - 1] = flipped[flipped.size() - 1] == '0' ? '1' : '0';
	check(!kpassword_verify("s3cret", flipped.c_str()), "a flipped digest bit is refused");
	return failures == 0 ? 0 : 1;
}
'''


def run_unit_checks():
    """Compile the stored-form helpers on their own and run the vectors."""
    compiler = shutil.which('g++') or shutil.which('c++')
    if compiler is None:
        print('SKIP: no C++ compiler for the stored-form vectors')
        return 0
    tmp = tempfile.mkdtemp(prefix='kangle-password-unit-')
    try:
        source = pathlib.Path(tmp) / 'unit.cpp'
        source.write_text(UNIT_MAIN, encoding='utf-8')
        exe = pathlib.Path(tmp) / 'unit'
        subprocess.run([compiler, '-std=c++11', '-I', str(ROOT / 'include'),
                        str(source), str(ROOT / 'src' / 'KPasswordHash.cpp'),
                        str(ROOT / 'src' / 'KSha256.cpp'), '-o', str(exe)],
                       check=True)
        output = subprocess.run([str(exe)], check=False, capture_output=True, text=True)
        for line in output.stdout.splitlines():
            print('  ' + line)
        if output.returncode != 0:
            raise AssertionError('stored-form vectors failed')
        return len(output.stdout.splitlines())
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def request(port, method, path, host, headers=None, body=None):
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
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
        return response.status, payload
    finally:
        conn.close()


class Installation:
    """One isolated installation that can be started and stopped repeatedly."""

    def __init__(self, binary, user, password, crypt, stored=None, bootstrap=False):
        self.binary = binary
        self.user = user
        self.password = password
        self.tmp = tempfile.mkdtemp(prefix='kangle-password-storage-')
        self.root = pathlib.Path(self.tmp)
        for name in ('etc', 'ext', 'bin', 'var', 'tmp', 'log', 'www', 'webadmin'):
            (self.root / name).mkdir()
        with socket.socket() as reserve:
            reserve.bind(('127.0.0.1', 0))
            self.port = reserve.getsockname()[1]
        self.config = self.root / 'etc' / 'config.xml'
        if bootstrap:
            self.write_sample()
        else:
            value = stored if stored is not None else password
            self.write_config(value, crypt, 'basic')
        self.executable = copy_server(binary, str(self.root / 'bin'))
        self.proc = None
        self.log = None

    def write_sample(self):
        """Leave etc/config-default.xml carrying the shipped marker and no
        config.xml, so the first start is the real installation path. Only the
        listener and the budgets are replaced; the <admin> tag is copied
        verbatim from the template, quotes included."""
        template = (ROOT / 'etc' / 'config-default.xml').read_text(encoding='utf-8')
        match = re.search(r"<admin [^>]*__KANGLE_INITIALIZE_ADMIN_PASSWORD__[^>]*/>", template)
        assert match is not None, 'the shipped template lost its credential marker'
        (self.root / 'etc' / 'config-default.xml').write_text(
            '<config><worker_thread>2</worker_thread><auth_delay>0</auth_delay>\n'
            '<listen ip="127.0.0.1" port="%d" type="manage"/>\n' % self.port
            + match.group(0) + '\n'
            '<cache default="0" memory="0" disk="0"/>\n'
            '<request action="allow"/><response action="allow"/>\n'
            '</config>', encoding='utf-8')

    def write_config(self, value, crypt, auth_type):
        self.config.write_text(
            '<config><worker_thread>2</worker_thread><auth_delay>0</auth_delay>\n'
            '<listen ip="127.0.0.1" port="%d" type="manage"/>\n'
            '<admin user="%s" password="%s" auth_type="%s" crypt="%s"'
            ' admin_ips="127.0.0.1"/>\n'
            '<cache default="0" memory="0" disk="0"/>\n'
            '<request action="allow"/><response action="allow"/>\n'
            '</config>' % (self.port, self.user, value, auth_type, crypt),
            encoding='utf-8')

    @property
    def authority(self):
        return 'localhost:%d' % self.port

    @property
    def origin(self):
        return 'http://localhost:%d' % self.port

    def credential(self, password):
        return 'Basic ' + base64.b64encode(
            (self.user + ':' + password).encode('ascii')).decode('ascii')

    def start(self):
        self.log = (self.root / 'console.log').open('ab')
        self.proc = subprocess.Popen([self.executable, '-n', '-g'],
                                     stdout=self.log, stderr=self.log)
        deadline = time.monotonic() + 15
        while True:
            if self.proc.poll() is not None:
                raise AssertionError('isolated server exited before readiness')
            try:
                with socket.create_connection(('127.0.0.1', self.port), timeout=.2):
                    return
            except OSError:
                if time.monotonic() >= deadline:
                    raise AssertionError('isolated management listener did not start')

    def stop(self):
        if self.proc is not None:
            stop_server(self.proc, self.executable)
            self.proc = None
        if self.log is not None:
            self.log.close()
            self.log = None

    def close(self):
        self.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def page_token(self, password):
        status, body = request(self.port, 'GET', '/config', self.authority,
                               {'Origin': self.origin,
                                'Authorization': self.credential(password)})
        if status != 200:
            return None, status
        match = re.search(rb"var t='([^']+)'", body)
        if match is None:
            return None, status
        return match.group(1).decode('ascii'), status

    def submit_password(self, token, password, current, auth_type='basic'):
        payload = urlencode({'item': '6', 'user': self.user, 'password': password,
                             'auth_type': auth_type, 'admin_ips': '127.0.0.1'}
                            ).encode('ascii')
        return request(self.port, 'POST', '/configsubmit?_csrf=' + token, self.authority,
                       {'Origin': self.origin, 'Authorization': self.credential(current),
                        'Content-Type': 'application/x-www-form-urlencoded'},
                       payload)[0]


def fresh_install_checks(binary):
    """Exercise the real first start, which is the marker path the server takes
    on a new installation. Nothing here writes a credential by hand."""
    checks = 0
    install = Installation(binary, 'admin', '', 'plain', bootstrap=True)
    sidecar = pathlib.Path(str(install.config) + '.bootstrap-pending')
    try:
        def expect(condition, message):
            nonlocal checks
            assert condition, message
            checks += 1

        expect(not install.config.exists(), 'the fixture starts with no config at all')
        install.start()
        expect(install.config.exists(), 'the first start materialises etc/config.xml')
        text = install.config.read_text(encoding='utf-8')
        match = re.search(r"password=['\"]([^'\"]*)['\"]", text)
        expect(match is not None, 'the materialised config carries a credential')
        stored = match.group(1) if match else ''
        expect(re.match(r'^sha256\$[0-9a-f]{32}\$[0-9a-f]{64}$', stored) is not None,
               'the installation credential is a salted sha256 value: %r' % stored)
        expect(sidecar.is_file(), 'the generated password is left where the installer can read it')
        reminder = sidecar.read_text(encoding='utf-8')
        expect(reminder.count('\n') == 1,
               'the sidecar carries the stored form and the generated password')
        reminder_stored, plaintext = reminder.split('\n')
        expect(reminder_stored == stored, 'line 1 is the stored form the reminder compares')
        expect(re.match(r'^[0-9a-f]{64}$', plaintext) is not None,
               'line 2 is the generated password: %r' % plaintext)
        expect(plaintext not in text, 'config.xml holds no readable copy of the password')
        if os.name != 'nt':
            expect(sidecar.stat().st_mode & 0o777 == 0o600, 'the sidecar is owner-only')

        # The gate: reads work so the operator can rotate, other browser writes
        # wait for that rotation.
        token, status = install.page_token(plaintext)
        expect(status == 200 and token is not None,
               'the generated password authenticates: %s' % status)
        status, _ = request(install.port, 'POST', '/clean_all_cache?_csrf=' + token,
                            install.authority,
                            {'Origin': install.origin,
                             'Authorization': install.credential(plaintext)})
        expect(status == 403, 'browser writes wait for the rotation: %s' % status)

        replacement = secrets.token_hex(32)
        expect(install.submit_password(token, replacement, plaintext) in (302, 303),
               'rotating away from the generated password is accepted')
        expect(not sidecar.exists(), 'the sidecar is deleted once the password is rotated')
        saved = install.config.read_text(encoding='utf-8')
        expect('crypt="sha256"' in saved, 'the rotation declares sha256')
        expect(replacement not in saved, 'the replacement password is not stored in clear')
        expect(plaintext not in saved, 'the generated password does not linger in the file')

        # The file, not the sidecar or memory, is the source of truth.
        install.stop()
        install.start()
        _, status = install.page_token(replacement)
        expect(status == 200, 'the rotated password survives a restart: %s' % status)
        _, status = install.page_token(plaintext)
        expect(status == 401, 'the generated password is refused after rotation: %s' % status)
        expect(not sidecar.exists(), 'a restart does not resurrect the sidecar')
        return checks
    finally:
        install.close()


def main():
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    binary = str(pathlib.Path(sys.argv[1]).resolve(strict=True))
    checks = run_unit_checks()
    checks += fresh_install_checks(binary)
    user = 'storage_probe'
    legacy = secrets.token_hex(32)
    install = Installation(binary, user, legacy, 'plain')
    try:
        def expect(condition, message):
            nonlocal checks
            assert condition, message
            checks += 1

        install.start()

        # 1. A clear-text config keeps authenticating: no forced migration.
        token, status = install.page_token(legacy)
        expect(status == 200 and token is not None,
               'a clear-text legacy password still authenticates: %s' % status)

        # 2. Rotate through the real native form.
        replacement = secrets.token_hex(32)
        expect(install.submit_password(token, replacement, legacy) in (302, 303),
               'password rotation is accepted')

        saved = install.config.read_text(encoding='utf-8')
        expect('crypt="sha256"' in saved, 'the stored type is declared as sha256')
        match = re.search(r'password="([^"]*)"', saved)
        expect(match is not None, 'the credential is still present')
        stored = match.group(1) if match else ''
        expect(stored.startswith('sha256$') and stored.count('$') == 2,
               'the credential is stored as sha256$salt$digest')
        expect(len(stored) == 7 + 32 + 1 + 64, 'salt and digest have their full width')
        expect(replacement not in saved, 'the new password never appears in the file')
        expect(legacy not in saved, 'the previous password never appears in the file')

        # 3. The new credential works, the old one does not.
        fresh, status = install.page_token(replacement)
        expect(status == 200 and fresh is not None,
               'the rotated password authenticates: %s' % status)
        _, old_status = install.page_token(legacy)
        expect(old_status == 401, 'the previous password is refused: %s' % old_status)

        # 3b. Reposting the stored password must not re-salt it: the page tokens
        # handed to open forms are bound to the credential snapshot, so a new
        # salt would invalidate every live token and break a console or an
        # automation that round-trips the whole admin node.
        expect(install.submit_password(fresh, replacement, replacement) in (302, 303),
               'reposting the stored password is accepted')
        after = install.config.read_text(encoding='utf-8')
        expect(re.search(r'password="([^"]*)"', after).group(1) == stored,
               'an unchanged password keeps its stored value')
        expect('crypt="sha256"' in after, 'the stored type survives the repost')
        _, still = install.page_token(replacement)
        expect(still == 200, 'the repost keeps the credential usable: %s' % still)
        status, _ = request(install.port, 'POST', '/clean_all_cache?_csrf=' + fresh,
                            install.authority,
                            {'Origin': install.origin,
                             'Authorization': install.credential(replacement)})
        expect(status == 200, 'a token issued before the repost still works: %s' % status)

        # 4. The file, not memory, is the source of truth.
        install.stop()
        install.start()
        _, status = install.page_token(replacement)
        expect(status == 200, 'the rotated password survives a restart: %s' % status)

        # 5. Digest cannot be migrated: it stores the legacy HA1 and says so.
        token, status = install.page_token(replacement)
        expect(status == 200, 'the page is readable before the digest switch')
        digest_secret = secrets.token_hex(32)
        expect(install.submit_password(token, digest_secret, replacement,
                                       auth_type='digest') in (302, 303),
               'switching to digest with a new password is accepted')
        saved = install.config.read_text(encoding='utf-8')
        match = re.search(r'password="([^"]*)"', saved)
        digest_value = match.group(1) if match else ''
        expect('crypt="md5"' in saved, 'digest keeps the legacy md5 storage type')
        expect(re.match(r'^[0-9a-f]{32}$', digest_value) is not None,
               'digest stores a 32-hex HA1 value')
        expect(digest_secret not in saved, 'the digest-mode password is not stored in clear')
        # Warnings land in var/server.log, not on the console stream.
        log_path = install.root / 'var' / 'server.log'
        log_text = log_path.read_text(encoding='utf-8', errors='replace') \
            if log_path.exists() else ''
        expect('ADMIN_PASSWORD_MD5' in log_text,
               'the digest exception is reported, not silent')

        # 6. A legacy md5 config keeps authenticating on a fresh installation.
        install.stop()
        md5_password = secrets.token_hex(16)
        install.write_config(hashlib.md5(md5_password.encode('ascii')).hexdigest(),
                             'md5', 'basic')
        install.start()
        _, status = install.page_token(md5_password)
        expect(status == 200, 'a legacy md5 credential still authenticates: %s' % status)

        print('password storage regression: PASS (%d checks)' % checks)
    finally:
        install.close()


if __name__ == '__main__':
    main()
