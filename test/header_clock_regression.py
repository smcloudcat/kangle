#!/usr/bin/env python3
"""Inject wall-clock jumps into temporary Linux servers, never the controller."""
import argparse
from contextlib import ExitStack
import os
from pathlib import Path
import select
import struct
import subprocess
import sys
import tempfile
import time

from header_read_deadline_regression import Probe
from header_read_timeout_regression import Server


def require_hook(log, offset):
    marker = ('APPLIED offset_us=%d' % offset).encode('ascii')
    assert marker in log.splitlines(), 'server did not apply the requested wall-clock jump: %d' % offset


def checks(binary, cc):
    assert sys.platform.startswith('linux'), 'LD_PRELOAD clock regression requires Linux'
    with tempfile.TemporaryDirectory(prefix='kangle-header-clock-') as tmp, ExitStack() as cleanup:
        root = Path(tmp)
        hook = root / 'clock.so'
        subprocess.run([cc, '-std=c11', '-Wall', '-Wextra', '-Werror', '-fPIC', '-shared',
                        str(Path(__file__).with_name('socket_clock_preload.c')), '-o', str(hook)], check=True)
        servers = []
        probes = []
        for rw_timeout, offset in ((1, 120000000), (90, -120000000)):
            control = root / ('clock-%d' % rw_timeout)
            control.write_bytes(struct.pack('=q', 0))
            env = os.environ.copy()
            env['LD_PRELOAD'] = str(hook)
            env['KANGLE_CLOCK_CONTROL'] = str(control)
            server = Server(binary, rw_timeout, env=env)
            cleanup.callback(server.close)
            server.wait_ready()
            servers.append((server, control, offset))
            for transition in (None, 'expire', 'complete'):
                probe = Probe(server, 'jump=%+d s, rw=%d, %s' % (
                    offset // 1000000, rw_timeout, transition or 'first request'), transition)
                cleanup.callback(probe.close)
                probes.append(probe)
        jump_at = time.monotonic() + 2
        jumped = False
        while True:
            active = {probe.sock: probe for probe in probes if not probe.done}
            if not active:
                break
            if not jumped and time.monotonic() >= jump_at:
                for _, control, offset in servers:
                    with control.open('r+b', buffering=0) as stream:
                        assert stream.write(struct.pack('=q', offset)) == 8
                jumped = True
            readable, _, _ = select.select(list(active), [], [], .1)
            for sock in readable:
                active[sock].readable()
            for probe in active.values():
                if not probe.done:
                    probe.step()
            for server, _, _ in servers:
                assert server.proc.poll() is None, 'server exited during clock injection'
        assert jumped, 'clock injection was not exercised'
        for server, _, offset in servers:
            require_hook((server.root / 'console.log').read_bytes(), offset)
            server.wait_ready()
    print('PASS: 6 active-header/keep-alive scenarios under +/-120 s wall jumps; both services available', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('binary', type=Path)
    parser.add_argument('--cc', required=True)
    args = parser.parse_args()
    checks(str(args.binary.resolve(strict=True)), args.cc)


if __name__ == '__main__':
    main()
