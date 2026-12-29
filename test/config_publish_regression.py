"""Linux only: run against the separately linked test/settings_faults fixture."""
import argparse
from contextlib import contextmanager
import filecmp
import http.client
import os
from pathlib import Path
import socket
import sys
import tempfile
from unittest.mock import patch
import xml.etree.ElementTree as ET

from manage_form_csrf_regression import start_server
from management_fixture import Management
from runtime_fixture import copy_server, stop_server

if sys.flags.optimize:
    raise SystemExit('settings fault regression requires Python assertions')


def run(binary, root, recovery, previous):
    for name in ('etc', 'ext', 'bin', 'var', 'tmp', 'log', 'www'):
        (root / name).mkdir()
    with socket.socket() as reserve:
        reserve.bind(('127.0.0.1', 0))
        admin = Management(root, reserve.getsockname()[1])
    config, io = root / 'etc/config.xml', root / 'ext/io.xml'
    journal = root / 'etc/config.xml.settings-txn'
    config.write_text(f'''<config><worker_thread>2</worker_thread>{admin.xml}
<!-- preserve this comment --><max_post_size>8M</max_post_size>
<cache default="0" memory="0" disk="0"/></config>''', encoding='utf-8')
    io.write_bytes(b'<!--#start 20 -->\n<config><io worker="2" max="5" buffer="64K"/></config>')
    originals = config.read_bytes(), io.read_bytes()
    api = '/core.whm?whm_call=config_submit&format=json'
    fields = dict(item=4, worker_io=7, max_post_size='16M')

    @contextmanager
    def process(program, fault=''):
        executable = copy_server(str(program), str(root / 'bin'))
        with patch.dict(os.environ, KANGLE_TEST_SETTINGS_FAULT=fault):
            proc = start_server(executable, root)
        try:
            yield proc
        finally:
            stop_server(proc, executable)
            proc._kangle_log.close()

    def verify_files():
        assert (config.read_bytes(), io.read_bytes()) == originals
        assert not journal.exists() and not Path(str(journal) + '.tmp').exists()
        assert not config.with_suffix('.xml.tmp').exists() and not io.with_suffix('.xml.tmp').exists()

    def verify_originals():
        verify_files()
        live = admin.result('config&item=4')
        assert int(live['worker_io']) == 2 and live['max_post_size'] == '8M'

    def restart(program):
        with process(program) as proc:
            admin.wait_ready(proc)
            verify_originals()
        verify_files()

    for fault in ('first', 'last', 'undo', 'commit', 'resume'):
        injection = 'last' if fault == 'resume' else fault
        with process(binary, injection) as proc:
            admin.wait_ready(proc)
            verify_originals()
            if injection in ('first', 'last'):
                try:
                    admin.post(api, fields)
                    raise AssertionError('interrupted save returned an HTTP response')
                except (http.client.RemoteDisconnected, http.client.IncompleteRead, ConnectionResetError):
                    assert proc.wait(timeout=5) == (81 if injection == 'first' else 82)
            elif fault == 'undo':
                assert 'partial save' in admin.submit(api, fields, success=False)
                live = admin.result('config&item=4')
                assert int(live['worker_io']) == 7 and live['max_post_size'] == '8M'
                assert 'partial save' in admin.submit(api, dict(item=0, queue_time_out=9), success=False)
                assert 'recovery pending' in admin.submit('/core.whm?whm_call=reload&format=json', {}, success=False)
                assert admin.post('/reload', {})[0] == 503
            else:
                assert 'failed to save' in admin.submit(api, fields, success=False)
                verify_originals()
            if fault != 'commit':
                assert journal.stat().st_mode & 0o777 == 0o600
                assert ET.parse(io).find('io').get('worker') == '7'
                expected = '16M' if injection == 'last' else '8M'
                assert ET.parse(config).findtext('max_post_size') == expected
        if fault == 'resume':
            # An independent edit must stop recovery before *any* file is restored.
            published = config.read_bytes(), io.read_bytes(), journal.read_bytes()
            edited = published[0] + b'\n<!-- unrelated edit -->\n'
            config.write_bytes(edited)
            with process(recovery) as proc:
                status = proc.wait(timeout=10)
                assert status == 1, f'expected startup refusal (1) for edited config, got {status}'
            assert config.read_bytes() == edited
            assert (io.read_bytes(), journal.read_bytes()) == published[1:]
            config.write_bytes(published[0])
            # Now interrupt recovery itself after its first reverse replacement.
            with process(binary, 'first') as proc:
                assert proc.wait(timeout=10) == 81
            assert config.read_bytes() == originals[0]
            assert (io.read_bytes(), journal.read_bytes()) == published[1:]
            print('PASS: rejected changed file, retained journal and interrupted recovery after one restore')
        restart(recovery)
        print('PASS: %s fault, verified exact original bytes, runtime values and journal cleanup' % fault)
        if previous and fault in ('first', 'last', 'resume'):
            # Never let a binary without recovery support open a pending set.
            verify_files()
            restart(previous)
            restart(recovery)
            print('PASS: %s recovery -> previous binary -> candidate, same configuration and runtime values' % fault)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('fixture', type=Path)
    parser.add_argument('--recover-with', type=Path, help='normal candidate server for recovery')
    parser.add_argument('--rollback-to', type=Path, help='previous server to exercise after recovery')
    args = parser.parse_args()
    fixture = args.fixture.resolve(strict=True)
    recovery = args.recover_with.resolve(strict=True) if args.recover_with else fixture
    if args.recover_with and filecmp.cmp(fixture, recovery, shallow=False):
        parser.error('--recover-with must be different from the fault fixture')
    previous = args.rollback_to.resolve(strict=True) if args.rollback_to else None
    if previous and (not args.recover_with or any(filecmp.cmp(previous, program, shallow=False)
                                                 for program in (fixture, recovery))):
        parser.error('--rollback-to requires a distinct previous server and --recover-with')
    with tempfile.TemporaryDirectory(prefix='kangle-publish-') as tmp:
        run(fixture, Path(tmp), recovery, previous)
