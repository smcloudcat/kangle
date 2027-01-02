"""Verify a native release package and every required CTest result."""
import argparse
import filecmp
import json
from pathlib import Path
import re
import subprocess
import tempfile
import xml.etree.ElementTree as ET


SERVER_TESTS = {
    'startup_ready', 'reload_stability', 'reload_control', 'config_roundtrip', 'settings_transaction',
    'config_permissions', 'manage_rate', 'vhs_sqlite_reload', 'native_dependencies',
    'connection_list_limit', 'idle_reclaim', 'connect_timeout',
    'queue_budget', 'queue_wait', 'queue_lifecycle',
    'rate_budget', 'io_budget', 'body_budget', 'header_field_limits', 'header_read_timeout', 'header_read_deadline',
    'header_clock',
}
REQUIRED = SERVER_TESTS | {
    'gzip_decompress_regression', 'protocol_regression', 'dav_lock_regression',
    'html_escape_regression', 'socket_clock_regression', 'vhs_sqlite_results', 'config_file_security',
    'request_rate_core', 'header_timeout_observer', 'sqlite_provider', 'header_clock_core',
}
LINUX_ONLY = {'idle_reclaim', 'socket_clock_regression', 'header_clock'}


def required_tests(selector):
    if selector not in ('epoll', 'iouring', 'iocp'):
        raise ValueError('unsupported release selector: ' + selector)
    return REQUIRED - LINUX_ONLY if selector == 'iocp' else REQUIRED.copy()


def check_install(stage, selector='epoll'):
    windows = selector == 'iocp'
    exe, module = ('.exe', '.dll') if windows else ('', '.so')
    for path in ('bin/kangle' + exe, 'bin/extworker' + exe,
                 'bin/vhs_sqlite' + module, 'bin/webdav' + module,
                 'etc/config-default.xml', 'include/ksapi.h', 'include/khttp.h',
                 'include/kasync_config.h', 'webadmin/core.whm', 'webadmin/lang.xml'):
        if not (stage / path).is_file() or not (stage / path).stat().st_size:
            raise RuntimeError('missing or empty installed file: ' + path)
    for path in stage.rglob('*'):
        name = path.name.lower()
        if name.startswith(('test_', 'testdso', 'api_functional_fixture', 'vhs_sqlite_fault_fixture')) or '_regression_test' in name:
            raise RuntimeError('unexpected test artifact: ' + str(path.relative_to(stage)))
    if (stage / 'webadmin/index.html').exists() or (stage / 'webadmin/assets').exists():
        raise RuntimeError('unexpected Vue console in the native package')


def check_listing(listing, binary, selector, portable_services=False):
    required = required_tests(selector)
    if portable_services:
        required |= {'test_kangle', 'test_kangle_http_protocol'}
    names = [test['name'] for test in listing['tests']]
    if len(names) != len(set(names)):
        raise RuntimeError('duplicate CTest names')
    missing = required - set(names)
    if missing:
        raise RuntimeError('required CTest cases not registered: ' + ', '.join(sorted(missing)))
    for test in listing['tests']:
        if test['name'] not in required:
            continue
        properties = {item['name']: item['value'] for item in test.get('properties', [])}
        if properties.get('DISABLED'):
            raise RuntimeError('required CTest is disabled: ' + test['name'])
        if test['name'] in SERVER_TESTS or test['name'] in {'test_kangle', 'test_kangle_http_protocol'}:
            command = test.get('command', [])
            if not any(Path(arg).resolve() == binary.resolve() for arg in command):
                raise RuntimeError('CTest does not use this build: ' + test['name'])
    return required


def check_build(binary, stage, selector):
    installed = stage / 'bin' / binary.name
    # Standard CI packages do not rewrite the binary at install time.
    if not binary.is_file() or not filecmp.cmp(binary, installed, shallow=False):
        raise RuntimeError('installed kangle does not match ' + str(binary))
    header = (stage / 'include/kasync_config.h').read_text(encoding='utf-8').splitlines()
    if ('#define LINUX_IOURING' in header) == ('/* #undef LINUX_IOURING */' in header):
        raise RuntimeError('missing or inconsistent selector definition in kasync_config.h')
    linux = '#define LINUX' in header
    expected = ('iouring' if '#define LINUX_IOURING' in header else 'epoll') if linux else 'iocp'
    if expected != selector:
        raise RuntimeError('installed SDK selector does not match requested ' + selector)
    version = subprocess.check_output([str(installed), '-v'], cwd=stage, text=True, timeout=10)
    if not any(line.split()[:3] == ['async', 'event:', expected] for line in version.splitlines()):
        raise RuntimeError('installed selector does not match kasync_config.h: expected ' + expected)
    print('PASS: installed kangle matches the build and SDK selector: ' + expected, flush=True)


def check_results(report, required):
    cases = list(ET.parse(report).iter('testcase'))
    names = [case.get('name') for case in cases]
    if len(names) != len(set(names)):
        raise RuntimeError('duplicate CTest results')
    passed = {case.get('name') for case in cases
              if case.get('status') == 'run' and case.find('skipped') is None
              and case.find('failure') is None and case.find('error') is None}
    if required - passed:
        raise RuntimeError('required CTest cases did not pass: ' + ', '.join(sorted(required - passed)))


def run(build, config, selector, cmake, ctest, portable_services):
    report = build / 'Testing' / 'required.xml'
    report.parent.mkdir(exist_ok=True)
    if report.exists():
        report.unlink()
    cache = (build / 'CMakeCache.txt').read_text(encoding='utf-8')
    if 'CMAKE_CONFIGURATION_TYPES:' in cache and not config:
        raise ValueError('multi-config builds require --config')
    configuration = ['-C', config] if config else []
    binary = build / config / 'kangle.exe' if selector == 'iocp' else build / 'kangle'
    binary = binary.resolve(strict=True)
    listing = json.loads(subprocess.check_output([ctest, '--show-only=json-v1'] + configuration, cwd=build))
    required = check_listing(listing, binary, selector, portable_services)
    with tempfile.TemporaryDirectory(prefix='kangle-ci-install-') as tmp:
        command = [cmake, '--install', str(build), '--prefix', tmp]
        if config:
            command += ['--config', config]
        subprocess.run(command, check=True)
        check_install(Path(tmp), selector)
        check_build(binary, Path(tmp), selector)
    subprocess.run([ctest] + configuration + ['--no-tests=error', '--output-on-failure',
                    '--output-junit', str(report), '-R',
                    '^(' + '|'.join(re.escape(name) for name in sorted(required)) + ')$'], cwd=build, check=True)
    check_results(report, required)
    print('PASS: clean install and %d required CTest cases (%s)' % (len(required), selector))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('build', type=Path)
    parser.add_argument('--config', default='')
    parser.add_argument('--selector', choices=('epoll', 'iouring', 'iocp'))
    parser.add_argument('--cmake', default='cmake')
    parser.add_argument('--ctest', default='ctest')
    parser.add_argument('--portable-services', action='store_true')
    args = parser.parse_args()
    build = args.build.resolve(strict=True)
    selector = args.selector
    if selector is None:
        metadata = json.loads((build / ('native-build-%s.json' % args.config)).read_text(encoding='utf-8'))
        runtime = json.loads(subprocess.check_output([metadata['binary'], '--dependencies'], text=True, timeout=10))
        selector = runtime['build']['configured_selector']
    run(build, args.config, selector, args.cmake, args.ctest, args.portable_services)


if __name__ == '__main__':
    main()
