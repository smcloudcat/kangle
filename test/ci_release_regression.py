"""Verify the native Linux CI package and mandatory CTest results."""
import filecmp
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET


SERVER_TESTS = {
    'startup_ready', 'reload_stability', 'reload_control', 'config_roundtrip',
    'connection_list_limit', 'idle_reclaim', 'connect_timeout',
    'queue_budget', 'queue_wait', 'queue_lifecycle',
    'rate_budget', 'io_budget', 'body_budget', 'header_field_limits', 'header_read_timeout',
}
REQUIRED = SERVER_TESTS | {
    'gzip_decompress_regression', 'protocol_regression', 'dav_lock_regression',
    'html_escape_regression', 'socket_clock_regression',
}


def check_install(stage):
    for path in ('bin/kangle', 'bin/extworker', 'bin/vhs_sqlite.so', 'bin/webdav.so',
                 'etc/config-default.xml', 'include/ksapi.h', 'include/khttp.h',
                 'include/kasync_config.h', 'webadmin/core.whm', 'webadmin/lang.xml'):
        if not (stage / path).is_file() or not (stage / path).stat().st_size:
            raise RuntimeError('missing or empty installed file: ' + path)
    for path in (stage / 'bin').iterdir():
        if path.name.startswith(('test_', 'testdso', 'api_functional_fixture')) or '_regression_test' in path.name:
            raise RuntimeError('unexpected test artifact: ' + path.name)
    if (stage / 'webadmin/index.html').exists() or (stage / 'webadmin/assets').exists():
        raise RuntimeError('unexpected Vue console in the native package')


def check_build(build, stage, listing):
    binary = build / 'kangle'
    installed = stage / 'bin/kangle'
    for test in listing['tests']:
        if test['name'] in SERVER_TESTS and str(binary) not in test.get('command', []):
            raise RuntimeError('CTest does not use this build: ' + test['name'])
    # The standard Linux CI build links system libraries and has no install RPATH.
    if not binary.is_file() or not filecmp.cmp(binary, installed, shallow=False):
        raise RuntimeError('installed kangle does not match ' + str(binary))
    header = (stage / 'include/kasync_config.h').read_text(encoding='utf-8').splitlines()
    if ('#define LINUX_IOURING' in header) == ('/* #undef LINUX_IOURING */' in header):
        raise RuntimeError('missing or inconsistent selector definition in kasync_config.h')
    expected = 'iouring' if '#define LINUX_IOURING' in header else 'epoll'
    version = subprocess.check_output([str(installed), '-v'], cwd=stage, text=True, timeout=10)
    if not any(line.split()[:3] == ['async', 'event:', expected] for line in version.splitlines()):
        raise RuntimeError('installed selector does not match kasync_config.h: expected ' + expected)
    print('PASS: installed kangle matches the build and SDK selector: ' + expected, flush=True)


def main(build):
    listing = json.loads(subprocess.check_output(['ctest', '--show-only=json-v1'], cwd=build))
    with tempfile.TemporaryDirectory(prefix='kangle-ci-install-') as tmp:
        subprocess.run(['cmake', '--install', str(build), '--prefix', tmp], check=True)
        check_install(Path(tmp))
        check_build(build, Path(tmp), listing)

    missing = REQUIRED - {test['name'] for test in listing['tests']}
    if missing:
        raise RuntimeError('required CTest cases not registered: ' + ', '.join(sorted(missing)))
    report = build / 'Testing' / 'required.xml'
    report.parent.mkdir(exist_ok=True)
    subprocess.run(['ctest', '--output-on-failure', '--output-junit', str(report),
                    '-R', '^(' + '|'.join(sorted(REQUIRED)) + ')$'], cwd=build, check=True)
    passed = {case.get('name') for case in ET.parse(report).iter('testcase')
              if case.get('status') == 'run' and case.find('skipped') is None
              and case.find('failure') is None and case.find('error') is None}
    if REQUIRED - passed:
        raise RuntimeError('required CTest cases did not pass: ' + ', '.join(sorted(REQUIRED - passed)))
    print('PASS: clean install and %d required CTest cases' % len(REQUIRED))


if __name__ == '__main__':
    main(Path(sys.argv[1]).resolve(strict=True))
