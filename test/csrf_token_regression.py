#!/usr/bin/env python3
"""Compile the production CSRF token module and exercise its wire contract.

This is a module-level regression: it proves signing, expiry, tamper rejection
and the shared secret file layout. Real HTTP enforcement is covered separately
by test/csrf_service_regression.py.
"""
import os
from pathlib import Path
import subprocess
import sys
import tempfile

if sys.flags.optimize:
    raise SystemExit('CSRF token regression requires assertions; do not use -O or PYTHONOPTIMIZE')

ROOT = Path(__file__).resolve().parents[1]

MAIN = r'''
#include "KCsrfToken.h"
#include "KSha256.h"
#include <cassert>
#include <cstdio>
#include <cstring>
#include <string>
#include <sys/stat.h>
// Keep the default test credential explicit at the production API boundary.
static bool issue(char* out, size_t size) {
    return csrf_token_issue(out, size, "admin", "secret");
}
static bool validate(const char* token, size_t size) {
    return csrf_token_validate(token, size, "admin", "secret");
}
static bool issue_ttl(char* out, size_t size, int ttl) {
    return csrf_token_issue_ttl(out, size, ttl, "admin", "secret");
}
#ifdef _WIN32
#include <windows.h>
#else
#include <pthread.h>
#endif
static const char* thread_base;
#ifdef _WIN32
static DWORD WINAPI init_worker(void*) {
#else
static void* init_worker(void*) {
#endif
    for (int i = 0; i < 100; ++i) {
        assert(csrf_token_init(thread_base, "admin", "secret"));
        char token[200];
        assert(issue(token, sizeof(token)));
        assert(validate(token, strlen(token)));
        // Concurrent credential scopes never mutate/cache the master key.
        char changed[200];
        assert(csrf_token_init(thread_base, "admin", "changed"));
        assert(csrf_token_issue(changed, sizeof(changed), "admin", "changed"));
        assert(csrf_token_validate(changed, strlen(changed), "admin", "changed"));
        assert(!validate(changed, strlen(changed)));
        assert(!csrf_token_validate(token, strlen(token), "admin", "changed"));
    }
    return 0;
}
static std::string hex(const unsigned char* data, size_t len) {
    static const char digits[] = "0123456789abcdef";
    std::string out;
    for (size_t i = 0; i < len; ++i) {
        out.push_back(digits[data[i] >> 4]);
        out.push_back(digits[data[i] & 0x0f]);
    }
    return out;
}

static std::string sha256_of(const std::string& text) {
    unsigned char out[32];
    ksha256(text.data(), text.size(), out);
    return hex(out, sizeof(out));
}

static std::string hmac_of(const std::string& key, const std::string& data) {
    unsigned char out[32];
    khmac_sha256(key.data(), key.size(), data.data(), data.size(), out);
    return hex(out, sizeof(out));
}

int main(int argc, char** argv) {
    assert(argc >= 2);
    if (argc >= 3) {
        char token[200];
        if (!strcmp(argv[2], "fail")) {
            assert(!csrf_token_init(argv[1], "admin", "secret"));
            assert(!issue(token, sizeof(token)));
            puts("FAIL_CLOSED");
            return 0;
        }
        if (!strcmp(argv[2], "changed")) {
            assert(csrf_token_init(argv[1], "admin", "changed"));
            if (argc == 4) assert(!csrf_token_validate(argv[3], strlen(argv[3]), "admin", "changed"));
            assert(csrf_token_issue(token, sizeof(token), "admin", "changed"));
            puts(token);
            return 0;
        }
        if (!strcmp(argv[2], "changed-validate")) {
            assert(argc == 4);
            assert(csrf_token_init(argv[1], "admin", "changed"));
            assert(csrf_token_validate(argv[3], strlen(argv[3]), "admin", "changed"));
            return 0;
        }
        if (!strcmp(argv[2], "race")) {
            thread_base = argv[1];
#ifdef _WIN32
            HANDLE threads[16];
            for (int i = 0; i < 16; ++i) {
                threads[i] = CreateThread(NULL, 0, init_worker, NULL, 0, NULL);
                assert(threads[i] != NULL);
            }
            assert(WaitForMultipleObjects(16, threads, TRUE, 30000) == WAIT_OBJECT_0);
            for (int i = 0; i < 16; ++i) CloseHandle(threads[i]);
#else
            pthread_t threads[16];
            for (int i = 0; i < 16; ++i) assert(!pthread_create(&threads[i], NULL, init_worker, NULL));
            for (int i = 0; i < 16; ++i) assert(!pthread_join(threads[i], NULL));
#endif
        } else assert(csrf_token_init(argv[1], "admin", "secret"));
        if (argc == 4) assert(validate(argv[3], strlen(argv[3])));
        assert(issue(token, sizeof(token)));
        puts(token);
        return 0;
    }
    // Published SHA-256 vectors, including multi-block length handling.
    assert(sha256_of("") == "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855");
    assert(sha256_of("abc") == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");
    assert(sha256_of("abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq")
        == "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1");
    assert(sha256_of(std::string(1000000, 'a'))
        == "cdc76e5c9914fb9281a1c7e284d73e67f1809a48a497200e046d39ccc7112cd0");
    // RFC 4231 HMAC-SHA-256 vectors, including a key longer than one block.
    assert(hmac_of("Jefe", "what do ya want for nothing?")
        == "5bdcc146bf60754e6a042426089575c75a003f089d2739839dec58b964ec3843");
    assert(hmac_of(std::string(131, 'a'), "Test Using Larger Than Block-Size Key - Hash Key First")
        == "d021303c2f34bf3ae541b4ec9c672691694c6f71c5c0c55781545a66115b14a7");

    const char* base = argv[1];
    char token[200];
    // Issue before init must fail closed.
    assert(!issue(token, sizeof(token)));
    assert(!validate("1.00.00", 7));
    assert(csrf_token_init(base, "admin", "secret"));
    assert(csrf_token_init(base, "admin", "secret")); // idempotent

    std::string secret = std::string(base) + "/.csrf_secret";
    struct stat st;
    assert(stat(secret.c_str(), &st) == 0);
    assert(st.st_size == 32);
#ifndef _WIN32
    assert((st.st_mode & 0777) == 0600);
#endif

    assert(issue(token, sizeof(token)));
    size_t len = strlen(token);
    assert(len > 20 && len < sizeof(token));
    assert(validate(token, len));
    // A valid token repeated stays valid for its lifetime; no server state.
    assert(validate(token, len));

    // Any single-character change must be rejected.
    for (size_t i = 0; i < len; ++i) {
        std::string tampered(token, len);
        tampered[i] = tampered[i] == 'a' ? 'b' : 'a';
        assert(!validate(tampered.c_str(), tampered.size()));
    }
    // Truncation, trailing bytes, empty, and malformed separators fail.
    assert(!validate(token, len - 1));
    std::string extra(token, len);
    extra.push_back('0');
    assert(!validate(extra.c_str(), extra.size()));
    assert(!validate("", 0));
    assert(!validate("x", 1));
    assert(!validate("1.2", 3));
    assert(!validate("1..00", 5));

    // Expired tokens are rejected; short-lived ones are accepted.
    char expired[200];
    assert(issue_ttl(expired, sizeof(expired), -1));
    assert(!validate(expired, strlen(expired)));
    char live[200];
    assert(issue_ttl(live, sizeof(live), 60));
    assert(validate(live, strlen(live)));

    // Distinct nonces: many tokens must not collide.
    std::string first;
    for (int i = 0; i < 200; ++i) {
        char next[200];
        assert(issue(next, sizeof(next)));
        assert(validate(next, strlen(next)));
        if (i == 0) first = next;
        else assert(first != next);
    }
    // Small output buffers fail closed instead of truncating a token.
    char tiny[8];
    assert(!issue(tiny, sizeof(tiny)));
    // The MAC must be 64 hex characters now that HMAC-SHA-256 is used.
    const char* last_dot = strrchr(token, '.');
    assert(last_dot != NULL && strlen(last_dot + 1) == 64);
    // g_ready's fast path must not bypass credential binding after reload.
    assert(csrf_token_init(base, "admin", "changed"));
    assert(!csrf_token_validate(token, len, "admin", "changed"));
    assert(!csrf_token_validate(token, len, "other", "secret"));
    assert(!csrf_token_validate(token, len, "admin", ""));
    assert(!csrf_token_validate(token, len, NULL, "secret"));
    assert(!csrf_token_issue(token, sizeof(token), "admin", NULL));
    char changed[200];
    assert(csrf_token_issue(changed, sizeof(changed), "admin", "changed"));
    assert(csrf_token_validate(changed, strlen(changed), "admin", "changed"));
    assert(!validate(changed, strlen(changed)));
    // Old and new snapshots cannot overwrite one another's global key.
    assert(validate(token, len));
    // Length framing distinguishes credentials containing delimiters.
    assert(csrf_token_issue(changed, sizeof(changed), "admin:x", "y"));
    assert(!csrf_token_validate(changed, strlen(changed), "admin", "x:y"));
    puts("CSRF token module regression: PASS");
}
'''


def check_callsite_snapshots():
    # Source guard: config updates and both HTTP operations must share the
    # administrator lock. Module tests cannot prove the production lock wiring.
    config = (ROOT / 'src/KConfigParser.cpp').read_text(encoding='utf-8')
    update = config[config.index('void on_admin_event('):config.index('void on_ssl_client_event(')]
    assert update.index('conf.admin_lock.Lock()') < update.index('conf.admin_passwd =')
    assert 'defer(conf.admin_lock.Unlock())' in update
    work = (ROOT / 'src/work.cpp').read_text(encoding='utf-8')
    check = work[work.index('static bool manage_csrf_token_ok('):
                 work.index('static bool manage_api_write_needs_csrf(')]
    manage = (ROOT / 'src/KHttpManage.cpp').read_text(encoding='utf-8')
    issue = manage[manage.index('KHttpManage::handler.add(_KS("/csrf_token")'):
                   manage.index('std::string body =', manage.index('KHttpManage::handler.add(_KS("/csrf_token")'))]
    for text, operation in [(check, 'csrf_token_validate('), (issue, 'csrf_token_issue(')]:
        assert text.index('conf.admin_lock.Lock()') < text.index('csrf_token_init(') < text.index(operation)
        assert 'defer(conf.admin_lock.Unlock())' in text
        assert 'conf.admin_user.c_str(), conf.admin_passwd.c_str())' in text[text.index(operation):]
    print('CSRF production credential snapshot guards: PASS')


def main():
    check_callsite_snapshots()
    if os.name == 'nt':
        cxx = 'g++'
    else:
        cxx = 'g++'
    with tempfile.TemporaryDirectory(prefix='kangle-csrf-') as directory:
        directory = Path(directory)
        source = directory / 'csrf.cpp'
        source.write_text(MAIN, encoding='utf-8')
        binary = directory / ('csrf' + ('.exe' if os.name == 'nt' else ''))
        command = [cxx, '-std=c++11', '-Wall', '-Wextra', '-Werror',
                   '-Wno-unknown-pragmas', '-Wno-unused-parameter', '-UNDEBUG',
                   '-I', str(ROOT / 'include'), '-I', str(ROOT / 'khttpd/include'),
                   '-I', str(ROOT / 'kasync/include'),
                   str(source), str(ROOT / 'src/KCsrfToken.cpp'), str(ROOT / 'src/KSha256.cpp'),
                   '-o', str(binary)]
        command += (['-D__USE_MINGW_ANSI_STDIO=1', '-ladvapi32']
                    if os.name == 'nt' else ['-pthread'])
        subprocess.run(command, check=True, timeout=120)
        subprocess.run([str(binary), str(directory)], check=True, timeout=60)

        def run(base, mode, token=None):
            args = [str(binary), str(base), mode]
            if token is not None:
                args.append(token)
            return subprocess.run(args, check=True, timeout=60,
                                  capture_output=True, text=True).stdout.strip()

        # Many independent processes race to publish, each also races 16 threads.
        shared = directory / 'shared'
        shared.mkdir()
        workers = [subprocess.Popen([str(binary), str(shared), 'race'],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   text=True) for _ in range(12)]
        tokens = []
        try:
            for worker in workers:
                out, err = worker.communicate(timeout=60)
                assert worker.returncode == 0, (worker.returncode, out, err)
                tokens.append(out.strip())
        finally:
            for worker in workers:
                if worker.poll() is None:
                    worker.kill()
                    worker.communicate(timeout=10)
        for token in tokens:
            run(shared, 'validate', token)
        changed = run(shared, 'changed', tokens[0])
        run(shared, 'changed-validate', changed)
        assert (shared / '.csrf_secret').stat().st_size == 32
        assert not list(shared.glob('.csrf_secret.tmp-*'))

        # Existing malformed/insecure entries must never trigger fallback.
        for size in [0, 1, 31, 33, 4096]:
            bad = directory / ('bad-' + str(size))
            bad.mkdir()
            key = bad / '.csrf_secret'
            key.write_bytes(b'x' * size)
            key.chmod(0o600)
            assert run(bad, 'fail') == 'FAIL_CLOSED'
            assert key.read_bytes() == b'x' * size
        bad = directory / 'directory-key'
        bad.mkdir()
        (bad / '.csrf_secret').mkdir()
        assert run(bad, 'fail') == 'FAIL_CLOSED'
        assert run(directory / 'missing-parent', 'fail') == 'FAIL_CLOSED'
        if os.name == 'nt':
            # A correct-size but inherited broad ACL file is not a private key.
            bad = directory / 'inherited-acl'
            bad.mkdir()
            (bad / '.csrf_secret').write_bytes(b'x' * 32)
            subprocess.run(['icacls', str(bad / '.csrf_secret'), '/grant',
                            '*S-1-1-0:(R)'], check=True, timeout=30,
                           capture_output=True)
            assert run(bad, 'fail') == 'FAIL_CLOSED'
            print('POSIX mode/symlink/EROFS controls: SKIP (Windows)')
        else:
            bad = directory / 'public-key'
            bad.mkdir()
            (bad / '.csrf_secret').write_bytes(b'x' * 32)
            (bad / '.csrf_secret').chmod(0o644)
            assert run(bad, 'fail') == 'FAIL_CLOSED'
            bad = directory / 'symlink-key'
            bad.mkdir()
            (bad / '.csrf_secret').symlink_to(shared / '.csrf_secret')
            assert run(bad, 'fail') == 'FAIL_CLOSED'
            # /sys is a genuinely read-only filesystem on Linux; skip elsewhere
            # rather than misrepresenting chmod/EACCES as an EROFS test.
            import errno
            readonly = Path('/sys')
            probe = readonly / ('.csrf-probe-' + str(os.getpid()))
            try:
                fd = os.open(str(probe), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except OSError as exc:
                if exc.errno == errno.EROFS and not (readonly / '.csrf_secret').exists():
                    token = run(readonly, 'issue')
                    run(readonly, 'validate', token)
                    changed = run(readonly, 'changed', token)
                    run(readonly, 'changed-validate', changed)
                else:
                    print('Readonly fallback control: SKIP (no EROFS filesystem)')
            else:
                os.close(fd)
                probe.unlink()
                print('Readonly fallback control: SKIP (writable /sys)')
        print('CSRF concurrent initialization and fail-closed controls: PASS')


if __name__ == '__main__':
    main()
