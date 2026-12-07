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
    steps = workflow['jobs']['build']['steps']

    def named(name):
        matches = [i for i, step in enumerate(steps) if step.get('name') == name]
        assert len(matches) == 1, 'expected exactly one step: ' + name
        return matches[0]

    prepare = named('prepare')
    submodule = named('submodule')
    standalone = named('standalone safety regressions')
    cmake = named('cmake')
    make = named('make')
    csrf_service = named('management CSRF service regressions')
    assert make < csrf_service, 'CSRF service probe requires the built binary'
    assert 'test/csrf_service_regression.py' in steps[csrf_service].get('run', '')
    assert '$GITHUB_WORKSPACE/build/kangle' in steps[csrf_service].get('run', '')
    make = named('make')
    host_service = named('management Host service regressions')
    assert cmake < make < host_service, 'management Host service requires fresh production build'
    assert steps[host_service].get('run', '').strip() == (
        '"$RUNNER_TEMP/kangle-test-venv/bin/python" -B '
        'test/manage_host_service_regression.py "$GITHUB_WORKSPACE/build/kangle"'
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
    required = {'gcc', 'g++', 'libsqlite3-dev', 'python3-venv', 'python3-yaml', 'cmake', 'openssl'}
    assert required <= set(installs[0]), 'missing compiler/SQLite/Python/build dependency'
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
                     'missing_sqlite', 'missing_yaml', 'duplicate_submodule', 'missing_async',
                     'early_host_service', 'missing_host_binary', 'missing_csrf_token',
                     'csrf_before_build', 'missing_checkpoint')
        for mutation in mutations:
            with self.subTest(mutation=mutation):
                workflow = deepcopy(self.workflow)
                steps = workflow['jobs']['build']['steps']
                standalone = next(step for step in steps if step.get('name') == 'standalone safety regressions')
                if mutation == 'missing_checkpoint':
                    standalone['run'] = standalone['run'].replace(
                        'test/disk_checkpoint_regression.py', 'test/not_checkpoint.py')
                elif mutation in ('early_host_service', 'missing_host_binary'):
                    host = next(step for step in steps if step.get('name') == 'management Host service regressions')
                    if mutation == 'early_host_service':
                        steps.remove(host)
                        make = next(step for step in steps if step.get('name') == 'make')
                        steps.insert(steps.index(make), host)
                    else:
                        host['run'] = host['run'].replace(' "$GITHUB_WORKSPACE/build/kangle"', '')
                elif mutation in ('missing_csrf_token', 'csrf_before_build'):
                    csrf = next(step for step in steps if step.get('name') == 'management CSRF service regressions')
                    if mutation == 'missing_csrf_token':
                        steps.remove(csrf)
                    else:
                        steps.remove(csrf)
                        make = next(step for step in steps if step.get('name') == 'make')
                        steps.insert(steps.index(make), csrf)
                elif mutation.startswith('late_'):
                    target = mutation.removeprefix('late_')
                    step = next(step for step in steps if step.get('name') == target or
                                (target == 'node' and step.get('uses', '').startswith('actions/setup-node@')))
                    steps.remove(step)
                    steps.insert(steps.index(standalone) + 1, step)
                elif mutation.startswith('missing_') and mutation != 'missing_async':
                    package = {'missing_gcc': 'gcc', 'missing_sqlite': 'libsqlite3-dev',
                               'missing_yaml': 'python3-yaml'}[mutation]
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
