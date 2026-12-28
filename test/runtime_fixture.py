"""Platform helpers for isolated integration-test installations."""
import os
from pathlib import Path
import shutil
import subprocess
import time


def exe_name(name):
    return name + ('.exe' if os.name == 'nt' else '')


def module_name(name):
    return name + ('.dll' if os.name == 'nt' else '.so')


def copy_server(binary, bindir):
    target = os.path.join(bindir, exe_name('kangle'))
    shutil.copy2(binary, target)
    copy_runtime(binary, bindir)
    return target


def wait_for_start(proc, server_log):
    # Accept can start before the last configuration callback. Match this PID
    # so a restart never reuses a previous process's readiness marker.
    path = Path(server_log)
    marker = ('Start success [pid=%d].' % proc.pid).encode('ascii')
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise AssertionError('server exited during startup: %d' % proc.returncode)
        if path.is_file() and marker in path.read_bytes():
            return
        time.sleep(.05)
    raise AssertionError('server did not report startup completion: %s' % path)


def stop_server(proc, binary, timeout=10):
    if proc.poll() is None:
        if os.name == 'nt':
            # SIGTERM means TerminateProcess on Windows; use Kangle's signal
            # pipe instead so configuration and child-process cleanup run.
            try:
                subprocess.run([binary, '-q'], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=timeout)
            except subprocess.TimeoutExpired:
                pass
        else:
            proc.terminate()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def copy_runtime(binary, bindir):
    libraries = ('sqlite3.dll',) if os.name == 'nt' else ('libstdc++.so.6', 'libgcc_s.so.1')
    for name in libraries:
        source = os.path.join(os.path.dirname(binary), name)
        if os.path.isfile(source):
            shutil.copy2(source, os.path.join(bindir, name))
