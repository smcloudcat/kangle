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
    assert(argc == 2);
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
    assert(!csrf_token_issue(token, sizeof(token)));
    assert(!csrf_token_validate("1.00.00", 7));
    assert(csrf_token_init(base, "admin", "secret"));
    assert(csrf_token_init(base, "admin", "secret")); // idempotent

    std::string secret = std::string(base) + "/.csrf_secret";
    struct stat st;
    assert(stat(secret.c_str(), &st) == 0);
    assert(st.st_size == 32);
#ifndef _WIN32
    assert((st.st_mode & 0777) == 0600);
#endif

    assert(csrf_token_issue(token, sizeof(token)));
    size_t len = strlen(token);
    assert(len > 20 && len < sizeof(token));
    assert(csrf_token_validate(token, len));
    // A valid token repeated stays valid for its lifetime; no server state.
    assert(csrf_token_validate(token, len));

    // Any single-character change must be rejected.
    for (size_t i = 0; i < len; ++i) {
        std::string tampered(token, len);
        tampered[i] = tampered[i] == 'a' ? 'b' : 'a';
        assert(!csrf_token_validate(tampered.c_str(), tampered.size()));
    }
    // Truncation, trailing bytes, empty, and malformed separators fail.
    assert(!csrf_token_validate(token, len - 1));
    std::string extra(token, len);
    extra.push_back('0');
    assert(!csrf_token_validate(extra.c_str(), extra.size()));
    assert(!csrf_token_validate("", 0));
    assert(!csrf_token_validate("x", 1));
    assert(!csrf_token_validate("1.2", 3));
    assert(!csrf_token_validate("1..00", 5));

    // Expired tokens are rejected; short-lived ones are accepted.
    char expired[200];
    assert(csrf_token_issue_ttl(expired, sizeof(expired), -1));
    assert(!csrf_token_validate(expired, strlen(expired)));
    char live[200];
    assert(csrf_token_issue_ttl(live, sizeof(live), 60));
    assert(csrf_token_validate(live, strlen(live)));

    // Distinct nonces: many tokens must not collide.
    std::string first;
    for (int i = 0; i < 200; ++i) {
        char next[200];
        assert(csrf_token_issue(next, sizeof(next)));
        assert(csrf_token_validate(next, strlen(next)));
        if (i == 0) first = next;
        else assert(first != next);
    }
    // Small output buffers fail closed instead of truncating a token.
    char tiny[8];
    assert(!csrf_token_issue(tiny, sizeof(tiny)));
    // The MAC must be 64 hex characters now that HMAC-SHA-256 is used.
    const char* last_dot = strrchr(token, '.');
    assert(last_dot != NULL && strlen(last_dot + 1) == 64);
    puts("CSRF token module regression: PASS");
}
'''


def main():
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
        subprocess.run(command, check=True, timeout=120)
        subprocess.run([str(binary), str(directory)], check=True, timeout=60)


if __name__ == '__main__':
    main()
