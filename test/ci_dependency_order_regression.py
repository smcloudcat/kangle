"""Validate Linux CI dependency order, including negative structural controls.

Run with system Python (apt's python3-yaml), not the isolated h2 venv.
This checks workflow contracts and local prerequisites, not a full CI run.
"""
from copy import deepcopy
from pathlib import Path
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import unittest

if sys.flags.optimize:
    raise SystemExit('CI dependency contracts require assertions; disable -O/-OO and PYTHONOPTIMIZE')

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / '.github/workflows/kangle.yml'


def validate_console(workflow):
    steps = workflow['jobs']['console']['steps']

    def named(name):
        matches = [i for i, step in enumerate(steps) if step.get('name') == name]
        assert len(matches) == 1, 'expected exactly one frontend step: ' + name
        return matches[0]

    install = named('install locked frontend dependencies')
    audit = named('audit locked frontend dependencies')
    checks = named('frontend type checks and component regressions')
    build = named('isolated production frontend build')
    inventory = named('frontend dependency inventory')
    retain = named('retain frontend build and dependency inventory')
    assert install < audit < checks < build < inventory < retain, 'frontend dependency order'
    assert steps[install]['run'] == 'npm --prefix console ci --no-audit --no-fund'
    assert steps[audit]['run'] == (
        'npm --prefix console audit --package-lock-only --ignore-scripts '
        '--audit-level=low --registry=https://registry.npmjs.org'), 'audit the complete official lock'
    assert not steps[audit].get('continue-on-error'), 'dependency audit must fail closed'
    assert steps[checks]['run'].splitlines() == [
        'npm --prefix console run type-check -- --force', 'npm --prefix console test']
    assert steps[build]['run'] == (
        'npm --prefix console run build -- --outDir ../build/console'), 'isolated frontend output'
    assert steps[inventory]['run'] == (
        'npm --prefix console sbom --sbom-format cyclonedx > build/console-sbom.cdx.json')
    assert steps[retain].get('uses', '').startswith('actions/upload-artifact@')
    retained = steps[retain].get('with', {})
    assert retained.get('if-no-files-found') == 'error', 'require both frontend artifacts'
    assert retained.get('path', '').splitlines() == ['build/console/', 'build/console-sbom.cdx.json']


def validate(workflow):
    job = workflow['jobs']['build']
    assert job.get('env', {}).get('KANGLE_BUILD') == '${{ github.workspace }}/build/${{ matrix.selector }}'
    assert job['env'].get('CMAKE_POLICY_VERSION_MINIMUM') == '3.5', 'CMake 4 compatibility for both builds'
    assert str(job.get('strategy', {}).get('fail-fast')).lower() == 'false', 'both backends must report results'
    assert job.get('strategy', {}).get('matrix', {}).get('include') == [
        {'selector': 'epoll', 'runtime': 'epoll', 'iouring': 'OFF', 'sqlite': 'BUNDLED'},
        {'selector': 'io_uring', 'runtime': 'iouring', 'iouring': 'ON', 'sqlite': 'SYSTEM'}], 'complete native Linux matrix'
    steps = job['steps']

    def named(name):
        matches = [i for i, step in enumerate(steps) if step.get('name') == name]
        assert len(matches) == 1, 'expected exactly one step: ' + name
        return matches[0]

    prepare = named('prepare')
    submodule = named('submodule')
    standalone = named('standalone safety regressions')
    cmake = named('cmake')
    make = named('make')
    assert 'cmake -S . -B "$KANGLE_BUILD" -DLINUX_IOURING=${{ matrix.iouring }}' in steps[cmake]['run']
    assert 'cmake --build "$KANGLE_BUILD"' in steps[make]['run']
    assert '-DKANGLE_SQLITE_PROVIDER=${{ matrix.sqlite }}' in steps[cmake]['run'], 'exercise both SQLite providers'
    source = named('verify clean recursive source')
    assert submodule < source < standalone, 'source inventory must follow recursive checkout'
    assert steps[source].get('run') == (
        'python3 -B tools/source_inventory.py --source . --require-clean --output "$KANGLE_BUILD/Testing/source.json"')
    assert not steps[source].get('continue-on-error'), 'dirty source must block release'
    inventory = named('native dependency inventory')
    assert make < inventory, 'native inventory requires the fresh build'
    assert steps[inventory].get('run', '') == (
        'python3 -B tools/native_dependency_inventory.py --binary "$KANGLE_BUILD/kangle" '
        '--build-metadata "$KANGLE_BUILD/native-build-.json" '
        '--output "$KANGLE_BUILD/Testing/native-dependencies.json"'), 'retain native evidence for this build'
    assert not steps[inventory].get('continue-on-error'), 'native inventory must fail closed'
    release = named('required release regressions and clean install')
    assert make < release and steps[release].get('run', '').strip() == (
        'python3 -B test/ci_release_regression.py "$KANGLE_BUILD" --selector "${{ matrix.runtime }}"'), 'release checks require the requested fresh build'
    stage = named('stage native release package')
    assert release < stage
    assert steps[stage].get('run') == 'cmake --install "$KANGLE_BUILD" --prefix "$KANGLE_BUILD/install"'
    installed = named('installed package reinstall and startup acceptance')
    assert stage < installed, 'installed acceptance requires a complete staged package'
    assert steps[installed].get('shell') == 'bash', 'require pipefail for retained installed-package diagnostics'
    assert steps[installed].get('run') == (
        '"$RUNNER_TEMP/kangle-test-venv/bin/python" -B test/install_rollback_regression.py '
        '"$KANGLE_BUILD/install" --selector "${{ matrix.runtime }}" '
        '2>&1 | tee "$KANGLE_BUILD/Testing/installed-package.log"')
    assert not steps[installed].get('continue-on-error') and not steps[installed].get('if'), 'installed acceptance must run and fail closed'
    faults = named('isolated epoll and settings recovery regressions')
    assert steps[faults].get('if') == "matrix.selector == 'epoll'", 'fault fixture belongs to the epoll row'
    assert release < faults, 'separate test fixture after the native package checks'
    fixture = steps[faults].get('run', '')
    configure = next((line for line in fixture.splitlines() if line.startswith(
        'cmake -S test/settings_faults -B "$RUNNER_TEMP/settings-faults"')), '')
    assert '-DKANGLE_RECOVERY_BINARY=$KANGLE_BUILD/kangle' in shlex.split(configure), 'exercise the normal build on recovery'
    assert '-DKANGLE_SQLITE_PROVIDER=BUNDLED' in shlex.split(configure), 'exercise the bundled server in the fault fixture'
    assert 'ctest --test-dir "$RUNNER_TEMP/settings-faults" --no-tests=error' in fixture
    csrf_service = named('management CSRF service regressions')
    assert make < csrf_service, 'CSRF service probe requires the built binary'
    assert 'test/csrf_service_regression.py' in steps[csrf_service].get('run', '')
    assert '$KANGLE_BUILD/kangle' in steps[csrf_service].get('run', '')
    host_service = named('management Host service regressions')
    assert cmake < make < host_service, 'management Host service requires fresh production build'
    assert steps[host_service].get('run', '').strip() == (
        '"$RUNNER_TEMP/kangle-test-venv/bin/python" -B '
        'test/manage_host_service_regression.py "$KANGLE_BUILD/kangle"'
    ), 'management Host service requires explicit fresh binary argument'
    checkouts = [i for i, step in enumerate(steps)
                 if step.get('uses', '').startswith('actions/checkout@')]
    nodes = [i for i, step in enumerate(steps)
             if step.get('uses', '').startswith('actions/setup-node@')]
    assert len(checkouts) == len(nodes) == 1, 'one checkout and Node setup required'
    assert checkouts[0] < prepare < submodule < standalone < cmake, 'dependency order'
    assert nodes[0] < standalone, 'Node must precede management JavaScript regressions'
    init = 'git submodule update --init --recursive'
    assert steps[submodule].get('run', '').strip() == init, 'recursive submodule setup'
    assert sum(step.get('run', '').count(init) for step in steps) == 1, 'duplicate initialization'
    assert not steps[checkouts[0]].get('with', {}).get('submodules'), 'duplicate checkout initialization'
    commands = steps[prepare].get('run', '').splitlines()
    installs = [shlex.split(line) for line in commands if 'apt-get -y install ' in line]
    assert len(installs) == 1, 'explicit apt dependency installation required'
    required = {'gcc', 'g++', 'libpcre2-dev', 'libsqlite3-dev', 'python3-venv', 'python3-yaml', 'cmake', 'openssl'}
    assert required <= set(installs[0]), 'missing compiler/PCRE2/SQLite/Python/build dependency'
    assert 'libpcre3-dev' not in installs[0], 'Ubuntu 26.04 no longer provides libpcre3-dev'
    assert commands.index('sudo apt-get update') < next(
        i for i, command in enumerate(commands) if 'apt-get -y install ' in command)
    assert 'python3 -m venv' in steps[prepare]['run'], 'integration Python venv'
    assert "pip install 'h2>=3.2,<5'" in steps[prepare]['run'], 'integration h2 dependency'
    run = steps[standalone].get('run', '')
    expected = ('ci_dependency_order', 'bootstrap_credentials', 'kfile_log', 'manage_security',
                'upstream_read', 'cache_move', 'log_rotate', 'disk_index_failure',
                'disk_scan_terminal', 'disk_checkpoint', 'loopback_benchmark', 'async_download', 'csrf_token',
                'whm_request')
    for name in expected:
        assert 'test/' + name + '_regression.py' in run, 'missing standalone regression: ' + name
    assert 'module/whm/trust_boundary_regression.py' in run
    assert 'test/dav_put_file_regression.cpp' in run
    for script in ('ci_release_gate_regression.py', 'source_inventory_regression.py'):
        assert 'test/' + script in run, 'missing release gate negative controls'
    retain = steps[named('retain service regression diagnostics')]
    assert retain.get('with', {}).get('name') == 'kangle-${{ matrix.selector }}-service-regressions', 'unique matrix evidence'
    assert retain['with'].get('path', '').splitlines() == [
        '${{ env.KANGLE_BUILD }}/Testing/', '${{ env.KANGLE_BUILD }}/install/']
    after = named('verify source after native acceptance')
    assert installed < after < named('retain service regression diagnostics')
    assert '--require-clean' in steps[after].get('run', '') and 'Testing/source-after.json' in steps[after]['run']


def validate_windows(workflow):
    job = workflow['jobs']['windows-iocp']
    assert job.get('runs-on') == 'windows-2022', 'match the VS 2022 generator'
    assert job.get('env', {}).get('KANGLE_BUILD') == '${{ github.workspace }}/build/iocp'
    steps = job['steps']

    def named(name):
        matches = [i for i, step in enumerate(steps) if step.get('name') == name]
        assert len(matches) == 1, 'expected exactly one Windows step: ' + name
        return matches[0]

    checkout = [i for i, step in enumerate(steps) if step.get('uses', '').startswith('actions/checkout@')]
    assert len(checkout) == 1 and steps[checkout[0]].get('with', {}).get('submodules') == 'recursive'
    prepare = named('prepare integration Python')
    sdk = named('prepare pinned native dependencies')
    standalone = named('standalone release gate regressions')
    source = named('verify clean recursive source')
    build = named('complete IOCP build and release acceptance')
    installed = named('installed package reinstall and startup acceptance')
    retain = named('retain IOCP release evidence')
    assert checkout[0] < prepare < sdk < standalone < source < build < installed < retain
    assert "pip install 'h2>=3.2,<5' pyyaml" in steps[prepare].get('run', '')
    assert steps[sdk].get('run') == (
        './tools/prepare-windows-ci.ps1 -VcpkgRoot "$env:RUNNER_TEMP/kangle-vcpkg" '
        '-Metadata "$env:KANGLE_BUILD/Testing/windows-sdk.json"')
    assert steps[standalone].get('run', '').splitlines() == [
        'python -B -X utf8 test/ci_release_gate_regression.py',
        "if ($LASTEXITCODE -ne 0) { throw 'Release gate negative controls failed' }",
        'python -B -X utf8 test/source_inventory_regression.py',
        "if ($LASTEXITCODE -ne 0) { throw 'Source inventory negative controls failed' }"], 'each native command must fail closed'
    assert '--require-clean' in steps[source].get('run', '')
    assert 'tools/source_inventory.py' in steps[source].get('run', '')
    run = steps[build].get('run', '')
    for argument in ('./build-windows.ps1', '-BuildDirectory "$env:KANGLE_BUILD"',
                     '-DependencyRoot "$env:RUNNER_TEMP/kangle-vcpkg/installed/x64-windows-static-md"',
                     '-SQLiteProvider BUNDLED', '-PortableServices', '-OpenSSLExecutable $openssl'):
        assert argument in run, 'incomplete Windows native acceptance: ' + argument
    for step in (steps[sdk], steps[source], steps[build]):
        assert not step.get('continue-on-error'), 'Windows release checks must fail closed'
    assert steps[installed].get('run', '').splitlines() == [
        'python -B -X utf8 test/install_rollback_regression.py "$env:KANGLE_BUILD/install" --selector iocp '
        '2>&1 | Tee-Object -FilePath "$env:KANGLE_BUILD/Testing/installed-package.log"',
        "if ($LASTEXITCODE -ne 0) { throw 'Installed package acceptance failed' }"]
    assert not steps[installed].get('continue-on-error') and not steps[installed].get('if'), 'Windows installed acceptance must run and fail closed'
    upload = steps[retain]
    assert upload.get('if') == 'always()'
    assert upload.get('with', {}).get('if-no-files-found') == 'error'
    assert upload['with'].get('path', '').splitlines() == [
        '${{ env.KANGLE_BUILD }}/Testing/', '${{ env.KANGLE_BUILD }}/install/']
    after = named('verify source after IOCP acceptance')
    assert installed < after < retain
    assert '--require-clean' in steps[after].get('run', '') and 'Testing/source-after.json' in steps[after]['run']


class DependencyOrder(unittest.TestCase):
    def setUp(self):
        # BaseLoader preserves GitHub's `on` key as text (YAML 1.1 treats it as bool).
        self.workflow = yaml.load(WORKFLOW.read_text(encoding='utf-8'), Loader=yaml.BaseLoader)

    def test_workflow(self):
        validate(self.workflow)

    def test_console_workflow(self):
        validate_console(self.workflow)

    def test_windows_workflow(self):
        validate_windows(self.workflow)

    def test_native_matrix_negative_controls(self):
        for mutation in ('missing_epoll', 'wrong_provider', 'cancel_sibling', 'shared_artifact',
                         'missing_source', 'dirty_allowed', 'missing_windows', 'wrong_runner',
                         'missing_recursive', 'missing_sdk', 'missing_services', 'ignored_build',
                         'masked_standalone_failure'):
            with self.subTest(mutation=mutation):
                workflow = deepcopy(self.workflow)
                linux = workflow['jobs']['build']
                windows = workflow['jobs']['windows-iocp']
                validator = validate
                if mutation == 'missing_epoll':
                    linux['strategy']['matrix']['include'].pop(0)
                elif mutation == 'wrong_provider':
                    linux['strategy']['matrix']['include'][0]['sqlite'] = 'AUTO'
                elif mutation == 'cancel_sibling':
                    linux['strategy']['fail-fast'] = 'true'
                elif mutation == 'shared_artifact':
                    step = next(step for step in linux['steps'] if step.get('name') == 'retain service regression diagnostics')
                    step['with']['name'] = 'shared'
                elif mutation in ('missing_source', 'dirty_allowed'):
                    step = next(step for step in linux['steps'] if step.get('name') == 'verify clean recursive source')
                    if mutation == 'missing_source':
                        linux['steps'].remove(step)
                    else:
                        step['continue-on-error'] = True
                else:
                    validator = validate_windows
                    if mutation == 'missing_windows':
                        # Preserve a job-shaped object to exercise the contract's assertion.
                        workflow['jobs']['windows-iocp'] = {}
                    elif mutation == 'wrong_runner':
                        windows['runs-on'] = 'ubuntu-latest'
                    elif mutation == 'missing_recursive':
                        windows['steps'][0]['with']['submodules'] = 'false'
                    elif mutation == 'masked_standalone_failure':
                        step = next(step for step in windows['steps'] if step.get('name') == 'standalone release gate regressions')
                        step['run'] = '\n'.join(line for line in step['run'].splitlines() if '$LASTEXITCODE' not in line)
                    else:
                        step = next(step for step in windows['steps'] if step.get('name') == 'complete IOCP build and release acceptance')
                        if mutation == 'missing_sdk':
                            windows['steps'].remove(next(step for step in windows['steps'] if step.get('name') == 'prepare pinned native dependencies'))
                        elif mutation == 'missing_services':
                            step['run'] = step['run'].replace('-PortableServices', '')
                        else:
                            step['continue-on-error'] = True
                with self.assertRaises(AssertionError):
                    validator(workflow)

    def test_console_negative_controls(self):
        mutations = ('missing_audit', 'ignored_audit', 'production_only_audit',
                     'wrong_registry', 'unlocked_install', 'late_audit',
                     'shared_output', 'missing_inventory', 'missing_retained_inventory')
        for mutation in mutations:
            with self.subTest(mutation=mutation):
                workflow = deepcopy(self.workflow)
                steps = workflow['jobs']['console']['steps']
                audit = next(step for step in steps if step.get('name') == 'audit locked frontend dependencies')
                if mutation == 'missing_audit':
                    steps.remove(audit)
                elif mutation == 'ignored_audit':
                    audit['continue-on-error'] = True
                elif mutation == 'production_only_audit':
                    audit['run'] += ' --omit=dev'
                elif mutation == 'wrong_registry':
                    audit['run'] = audit['run'].replace('registry.npmjs.org', 'registry.example.test')
                elif mutation == 'unlocked_install':
                    install = next(step for step in steps if step.get('name') == 'install locked frontend dependencies')
                    install['run'] = install['run'].replace(' ci ', ' install ')
                elif mutation == 'late_audit':
                    steps.remove(audit)
                    steps.append(audit)
                elif mutation == 'shared_output':
                    build = next(step for step in steps if step.get('name') == 'isolated production frontend build')
                    build['run'] = build['run'].replace('../build/console', '../webadmin')
                elif mutation == 'missing_inventory':
                    steps.remove(next(step for step in steps if step.get('name') == 'frontend dependency inventory'))
                else:
                    retained = next(step for step in steps if step.get('name') ==
                                    'retain frontend build and dependency inventory')
                    retained['with']['path'] = 'build/console/'
                with self.assertRaises(AssertionError):
                    validate_console(workflow)

    def test_installed_package_negative_controls(self):
        for job, validator in (('build', validate), ('windows-iocp', validate_windows)):
            for mutation in ('missing', 'early', 'ignored', 'conditional', 'wrong_package', 'wrong_selector', 'masked_failure', 'wrong_shell'):
                with self.subTest(job=job, mutation=mutation):
                    workflow = deepcopy(self.workflow)
                    steps = workflow['jobs'][job]['steps']
                    step = next(step for step in steps if step.get('name') ==
                                'installed package reinstall and startup acceptance')
                    if mutation == 'missing':
                        steps.remove(step)
                    elif mutation == 'early':
                        steps.remove(step)
                        steps.insert(0, step)
                    elif mutation == 'ignored':
                        step['continue-on-error'] = True
                    elif mutation == 'conditional':
                        step['if'] = 'false'
                    elif mutation == 'wrong_package':
                        step['run'] = step['run'].replace('/install"', '/previous-install"')
                    elif mutation == 'wrong_selector':
                        step['run'] = step['run'].replace('--selector ', '--wrong-selector ')
                    elif mutation == 'wrong_shell':
                        if job == 'build':
                            step.pop('shell')
                        else:
                            step['run'] = step['run'].replace('$LASTEXITCODE', '$?')
                    elif job == 'windows-iocp':
                        step['run'] = step['run'].splitlines()[0]
                    else:
                        step['run'] += ' || true'
                    with self.assertRaises(AssertionError):
                        validator(workflow)

    def test_negative_controls(self):
        mutations = ('late_prepare', 'late_submodule', 'late_node', 'missing_gcc',
                     'missing_pcre2', 'legacy_pcre', 'missing_sqlite', 'missing_yaml',
                     'duplicate_submodule', 'missing_async', 'missing_policy',
                     'early_host_service', 'missing_host_binary', 'missing_csrf_token',
                     'csrf_before_build', 'missing_checkpoint', 'missing_release', 'missing_faults',
                     'shared_output', 'wrong_build', 'wrong_recovery_binary')
        for mutation in mutations:
            with self.subTest(mutation=mutation):
                workflow = deepcopy(self.workflow)
                steps = workflow['jobs']['build']['steps']
                standalone = next(step for step in steps if step.get('name') == 'standalone safety regressions')
                if mutation == 'shared_output':
                    workflow['jobs']['build']['env']['KANGLE_BUILD'] = '${{ github.workspace }}/build'
                elif mutation == 'missing_policy':
                    del workflow['jobs']['build']['env']['CMAKE_POLICY_VERSION_MINIMUM']
                elif mutation == 'wrong_build':
                    next(step for step in steps if step.get('name') == 'make')['run'] = 'cmake --build build'
                elif mutation == 'wrong_recovery_binary':
                    fixture = next(step for step in steps if step.get('name') ==
                                   'isolated epoll and settings recovery regressions')
                    fixture['run'] = fixture['run'].replace('$KANGLE_BUILD/kangle', 'build/kangle')
                elif mutation == 'missing_faults':
                    steps.remove(next(step for step in steps if step.get('name') ==
                                      'isolated epoll and settings recovery regressions'))
                elif mutation == 'missing_release':
                    steps.remove(next(step for step in steps if step.get('name') ==
                                      'required release regressions and clean install'))
                elif mutation == 'missing_checkpoint':
                    standalone['run'] = standalone['run'].replace(
                        'test/disk_checkpoint_regression.py', 'test/not_checkpoint.py')
                elif mutation in ('early_host_service', 'missing_host_binary'):
                    host = next(step for step in steps if step.get('name') == 'management Host service regressions')
                    if mutation == 'early_host_service':
                        steps.remove(host)
                        make = next(step for step in steps if step.get('name') == 'make')
                        steps.insert(steps.index(make), host)
                    else:
                        host['run'] = host['run'].replace(' "$KANGLE_BUILD/kangle"', '')
                elif mutation in ('missing_csrf_token', 'csrf_before_build'):
                    csrf = next(step for step in steps if step.get('name') == 'management CSRF service regressions')
                    if mutation == 'missing_csrf_token':
                        steps.remove(csrf)
                    else:
                        steps.remove(csrf)
                        make = next(step for step in steps if step.get('name') == 'make')
                        steps.insert(steps.index(make), csrf)
                elif mutation.startswith('late_'):
                    target = mutation[len('late_'):]
                    step = next(step for step in steps if step.get('name') == target or
                                (target == 'node' and step.get('uses', '').startswith('actions/setup-node@')))
                    steps.remove(step)
                    steps.insert(steps.index(standalone) + 1, step)
                elif mutation == 'legacy_pcre':
                    prepare = next(step for step in steps if step.get('name') == 'prepare')
                    prepare['run'] = prepare['run'].replace(' libpcre2-dev', ' libpcre2-dev libpcre3-dev')
                elif mutation.startswith('missing_') and mutation != 'missing_async':
                    package = {'missing_gcc': 'gcc', 'missing_pcre2': 'libpcre2-dev',
                               'missing_sqlite': 'libsqlite3-dev', 'missing_yaml': 'python3-yaml'}[mutation]
                    prepare = next(step for step in steps if step.get('name') == 'prepare')
                    prepare['run'] = prepare['run'].replace(' ' + package + ' ', ' ')
                elif mutation == 'duplicate_submodule':
                    steps.append({'run': 'git submodule update --init --recursive'})
                else:
                    standalone['run'] = standalone['run'].replace('test/async_download_regression.py', 'removed.py')
                with self.assertRaises(AssertionError):
                    validate(workflow)

    def test_native_inventory_negative_controls(self):
        for mutation in ('missing', 'early', 'ignored', 'wrong_output', 'no_system', 'no_bundled'):
            with self.subTest(mutation=mutation):
                workflow = deepcopy(self.workflow)
                steps = workflow['jobs']['build']['steps']
                inventory = next(step for step in steps if step.get('name') == 'native dependency inventory')
                if mutation == 'missing':
                    steps.remove(inventory)
                elif mutation == 'early':
                    steps.remove(inventory)
                    steps.insert(0, inventory)
                elif mutation == 'ignored':
                    inventory['continue-on-error'] = True
                elif mutation == 'wrong_output':
                    inventory['run'] = inventory['run'].replace('/Testing/', '/unretained/')
                elif mutation == 'no_system':
                    step = next(step for step in steps if step.get('name') == 'cmake')
                    step['run'] = step['run'].replace(' -DKANGLE_SQLITE_PROVIDER=${{ matrix.sqlite }}', '')
                else:
                    step = next(step for step in steps if step.get('name') == 'isolated epoll and settings recovery regressions')
                    step['run'] = step['run'].replace(' -DKANGLE_SQLITE_PROVIDER=BUNDLED', '')
                with self.assertRaises(AssertionError):
                    validate(workflow)

    def test_optimized_python_rejected(self):
        for flag, optimize in (('-O', None), ('-OO', None), (None, '1'), (None, '2')):
            with self.subTest(flag=flag, PYTHONOPTIMIZE=optimize):
                env = os.environ.copy()
                env.pop('PYTHONOPTIMIZE', None)
                if optimize:
                    env['PYTHONOPTIMIZE'] = optimize
                command = [sys.executable, '-B']
                if flag:
                    command.append(flag)
                result = subprocess.run(command + [str(Path(__file__).resolve())], env=env,
                                        capture_output=True, text=True, timeout=30)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('CI dependency contracts require assertions', result.stderr)
                self.assertNotIn('Ran ', result.stderr)

    def test_local_prerequisites(self):
        for command in ('gcc', 'g++', 'node'):
            self.assertIsNotNone(shutil.which(command), 'missing standalone tool: ' + command)
        for path in ('khttpd/src/KStream.cpp', 'third_party/sqlite/sqlite3.c',
                     'third_party/sqlite/sqlite3.h'):
            self.assertTrue((ROOT / path).is_file(), 'missing standalone source: ' + path)
        with sqlite3.connect(':memory:') as connection:
            self.assertEqual(connection.execute('SELECT 1').fetchone(), (1,))


if __name__ == '__main__':
    unittest.main(verbosity=2)
