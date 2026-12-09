#!/usr/bin/env python3
"""CTest entry point; uses built targets, never a source-tree installation.

The default suite uses only Python's standard library and loopback origins.
Legacy Go tests are deliberately opt-in: they bind fixed loopback ports and
require a Go toolchain/module cache. Their source and installation are copied
before use; go mod tidy is intentionally never run.
"""
import argparse
import os
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import sys
import tempfile


def file_path(value):
    path = Path(value).resolve()
    if not path.is_file():
        raise argparse.ArgumentTypeError('required file does not exist: ' + str(path))
    return path


def legacy(args, root):
    stage = root / 'artifacts'
    stage.mkdir()
    for artifact in [args.kangle, args.child] + args.artifact:
        if artifact is None:
            raise ValueError('legacy Go tests require --child and all helper artifacts')
        shutil.copy2(str(artifact), str(stage / artifact.name))
    # Prepare() expects colocated artifacts, even with multi-config generators.
    from runtime_fixture import copy_runtime
    copy_runtime(str(args.kangle), str(stage))
    framework = root / 'framework'
    shutil.copytree(str(args.source / 'test/test_framework'), str(framework))
    install = root / 'install'
    install.mkdir()
    shutil.copytree(str(args.source / 'test/www'), str(install / 'www'))
    shutil.copytree(str(args.source / 'webadmin'), str(install / 'webadmin'))
    (install / 'ext').mkdir()
    main = root / ('main.exe' if os.name == 'nt' else 'main')
    subprocess.run([args.legacy_go, 'build', '-mod=readonly', '-o', str(main),
                    'test_framework/main'], cwd=str(framework), check=True, timeout=240)
    log_path = root / 'legacy-go.log'
    proc = None
    try:
        with log_path.open('wb') as log:
            proc = subprocess.Popen([str(main), '-e', str(stage), '-o', str(install),
                                     '-m=false'], cwd=str(root), stdout=log, stderr=log)
            code = proc.wait(timeout=600)
        output = log_path.read_text(encoding='utf-8', errors='replace')
        print(output, flush=True)
        reports = re.findall(r'success_count=\[(\d+)\],failed_count=\[(\d+)\]', output)
        if code != 0 or not reports or int(reports[-1][0]) == 0 or int(reports[-1][1]) != 0:
            raise RuntimeError('legacy Go suite failed or reported no assertions: ' + str(log_path))
    finally:
        binary = install / 'bin' / args.kangle.name
        if binary.is_file():
            try:
                subprocess.run([str(binary), '-q'], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=10)
            except subprocess.TimeoutExpired:
                pass
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=15)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--work-dir', type=Path, required=True)
    parser.add_argument('--kangle', type=file_path, required=True)
    parser.add_argument('--child', type=file_path)
    parser.add_argument('--artifact', type=file_path, action='append', default=[])
    parser.add_argument('--legacy-go')
    parser.add_argument('--http-protocol', action='store_true')
    parser.add_argument('--openssl', type=file_path)
    args = parser.parse_args()
    if sys.flags.optimize:
        parser.error('tests require Python assertions; unset PYTHONOPTIMIZE')
    args.source = args.source.resolve()
    args.work_dir = args.work_dir.resolve()
    # Refuse accidental in-source testing; failures retain all diagnostics.
    if args.work_dir == args.source / 'test' or args.source / 'test' in args.work_dir.parents:
        parser.error('--work-dir must not be inside the source test directory')
    args.work_dir.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix='legacy-' if args.legacy_go else 'portable-',
                                 dir=str(args.work_dir)))
    print('CTest artifacts: ' + str(root), flush=True)
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(args.source / 'test'))
    old_cwd, old_tempdir = Path.cwd(), tempfile.tempdir
    try:
        os.chdir(str(root))
        tempfile.tempdir = str(root)
        if args.legacy_go:
            legacy(args, root)
        else:
            tests = ('host_proxy_integration.py', 'cdn_upstream_integration.py',
                     'cache_date_regression.py', 'gzip_cache_integration.py',
                     'initial_password_regression.py',
                     'manage_form_csrf_regression.py')
            if args.http_protocol:
                if args.openssl is None:
                    parser.error('--http-protocol requires --openssl')
                import h2
                if tuple(int(n) for n in h2.__version__.split('.')[:2]) < (3, 2):
                    raise RuntimeError('HTTP protocol tests require h2>=3.2')
                os.environ['PATH'] = str(args.openssl.parent) + os.pathsep + os.environ.get('PATH', '')
                tests = ('http_protocol_integration.py', 'early_hints_integration.py')
            for name in tests:
                print('RUN: ' + name, flush=True)
                sys.argv = [name, str(args.kangle)]
                # runpy preserves each test's finally cleanup and assertions,
                # while avoiding source-tree __pycache__ and shell dependencies.
                runpy.run_path(str(args.source / 'test' / name), run_name='__main__')
        print('CTest service regressions passed', flush=True)
    finally:
        tempfile.tempdir = old_tempdir
        os.chdir(str(old_cwd))
    # Keep the isolated run directory for inspection (including successful logs).
    # Lifecycle/retention is owned by the build tree, not the source test tree.


if __name__ == '__main__':
    main()
