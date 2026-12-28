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


def validate(workflow):
    job = workflow['jobs']['build']
    assert job.get('env', {}).get('KANGLE_BUILD') == '${{ github.workspace }}/build/io_uring'
    assert job['env'].get('CMAKE_POLICY_VERSION_MINIMUM') == '3.5', 'CMake 4 compatibility for both builds'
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
    assert 'cmake -S . -B "$KANGLE_BUILD" -DLINUX_IOURING=ON' in steps[cmake]['run']
    assert 'cmake --build "$KANGLE_BUILD"' in steps[make]['run']
    release = named('required release regressions and clean install')
    assert make < release and steps[release].get('run', '').strip() == (
        'python3 -B test/ci_release_regression.py "$KANGLE_BUILD"'), 'release checks require the fresh build'
    faults = named('isolated epoll and settings recovery regressions')
    assert release < faults, 'separate test fixture after the native package checks'
    fixture = steps[faults].get('run', '')
    configure = next((line for line in fixture.splitlines() if line.startswith(
        'cmake -S test/settings_faults -B "$RUNNER_TEMP/settings-faults"')), '')
    assert '-DKANGLE_RECOVERY_BINARY=$KANGLE_BUILD/kangle' in shlex.split(configure), 'exercise the normal build on recovery'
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


class DependencyOrder(unittest.TestCase):
    def setUp(self):
        # BaseLoader preserves GitHub's `on` key as text (YAML 1.1 treats it as bool).
        self.workflow = yaml.load(WORKFLOW.read_text(encoding='utf-8'), Loader=yaml.BaseLoader)

    def test_workflow(self):
        validate(self.workflow)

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
