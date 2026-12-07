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
#include <cassert>
#include <cstdio>
#include <cstring>
#include <string>
#include <sys/stat.h>
int main(int argc, char** argv) {
    assert(argc == 2);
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
                   str(source), str(ROOT / 'src/KCsrfToken.cpp'), str(ROOT / 'src/kmd5.cpp'),
                   '-o', str(binary)]
        subprocess.run(command, check=True, timeout=120)
        subprocess.run([str(binary), str(directory)], check=True, timeout=60)


if __name__ == '__main__':
    main()
