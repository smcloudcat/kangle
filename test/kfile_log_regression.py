#!/usr/bin/env python3
"""Compile and execute the actual KFile::vfprintf body without submodules.

This focused test checks formatting bounds; protocol_regression.cpp additionally
exercises the real KFile OS handle when the full project can be built.
Usage: python test/kfile_log_regression.py [C++ compiler]
"""
from pathlib import Path
import os
import subprocess
import sys
import tempfile

root = Path(__file__).resolve().parents[1]
source = (root / 'include/KFileName.h').read_text(encoding='utf-8')
start = source.index('\tint vfprintf(const char *fmt, va_list ap)')
end = source.index('\n\tint read(', start)
methods = source[start:end]
harness = r'''
#include <cassert>
#include <cstdarg>
#include <cstdio>
#include <cstring>
#include <string>
class KFile {
public:
    std::string output;
    int write(const char* buffer, int length) {
        assert(length >= 0 && length <= 511);
        output.assign(buffer, length);
        return length;
    }
METHODS
};
int main() {
    for (int length : {0, 1, 510, 511, 512, 513, 65536}) {
        KFile file;
        std::string input(length, 'x');
        int expected = length < 512 ? length : 511;
        assert(file.fprintf("%s", input.c_str()) == expected);
        std::string wanted = input.substr(0, expected);
        if (length >= 512) {
            std::string marker = "...[truncated]";
            wanted.replace(wanted.size() - marker.size(), marker.size(), marker);
        }
        assert(file.output == wanted);
    }
    KFile file;
    assert(file.fprintf("%s:%d", "value", 42) == 8);
    assert(file.output == "value:42");
    puts("KFile formatting boundary tests passed");
}
'''.replace('METHODS', methods)
with tempfile.TemporaryDirectory(prefix='kangle-log-regression-') as directory:
    cpp = Path(directory) / 'log_test.cpp'
    exe = Path(directory) / ('log_test.exe' if os.name == 'nt' else 'log_test')
    cpp.write_text(harness, encoding='utf-8')
    subprocess.run([sys.argv[1] if len(sys.argv) > 1 else 'g++',
                    '-std=c++17', '-Wall', '-Wextra', '-Werror',
                    str(cpp), '-o', str(exe)], check=True)
    subprocess.run([str(exe)], check=True)

work = (root / 'src/work.cpp').read_text(encoding='utf-8')
start = work.index('klog(KLOG_NOTICE, "[ADMIN_SUCCESS]')
end = work.index(';', start)
assert 'raw_url.param' not in work[start:end], 'admin query must not be logged'
print('Admin success log excludes query parameters')
