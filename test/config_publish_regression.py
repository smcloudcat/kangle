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

from config_security_fixture import assert_security, named_acl, snapshot
from manage_form_csrf_regression import start_server
from management_fixture import Management
from runtime_fixture import copy_server, stop_server

if sys.flags.optimize:
    raise SystemExit('settings fault regression requires Python assertions')


def run(binary, root, recovery, previous, page):
    for name in ('etc', 'ext', 'bin', 'var', 'tmp', 'log', 'www'):
        (root / name).mkdir()
    with socket.socket() as reserve:
        reserve.bind(('127.0.0.1', 0))
        admin = Management(root, reserve.getsockname()[1])
    config, io = root / 'etc/config.xml', root / 'ext/io.xml'
    journal = root / 'etc/config.xml.settings-txn'
    config.write_text(f'''<config><worker_thread>2</worker_thread>{admin.xml}
<!-- preserve this comment --><max_post_size>8M</max_post_size>
<access_log>original.log</access_log><hostname>original.example.test</hostname>
<cache default="0" memory="0" disk="0"/></config>''', encoding='utf-8')
    io.write_bytes(b'<!--#start 20 -->\n<config><io worker="2" max="5" buffer="64K"/>'
                   b'<log level="3"/><compress gzip_level="5"/></config>')
    config.chmod(0o600)
    named_acl(io)
    security = tuple(snapshot(path) for path in (config, io))
    originals = config.read_bytes(), io.read_bytes()
    # Settings are grouped by the first submitted node owned by each file.
    first_file, last_file = (config, io) if page == 2 else (io, config)
    original_files = dict(zip((config, io), originals))
    api = '/core.whm?whm_call=config_submit&format=json'
    fields = {
        4: dict(item=4, worker_io=7, max_post_size='16M'),
        2: dict(item=2, level=4, access_log='updated.log'),
        5: dict(item=5, gzip_level=8, hostname='updated.example.test'),
    }[page]
    xml_fields = {4: ('io', 'worker', '7', 'max_post_size', '8M', '16M'),
                  2: ('log', 'level', '4', 'access_log', 'original.log', 'updated.log'),
                  5: ('compress', 'gzip_level', '8', 'hostname', 'original.example.test', 'updated.example.test')}[page]
    original_extension_value = ET.fromstring(originals[1]).find(xml_fields[0]).get(xml_fields[1])
    original_live = None

    def live():
        return {key: value for key, value in admin.result('config&item=%d' % page).items()
                if key != 'config_revision'}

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
        assert_security((config, io), security)
        assert not journal.exists() and not Path(str(journal) + '.tmp').exists()
        assert not config.with_suffix('.xml.tmp').exists() and not io.with_suffix('.xml.tmp').exists()

    def verify_originals():
        verify_files()
        assert live() == original_live

    def restart(program):
        with process(program) as proc:
            admin.wait_ready(proc)
            verify_originals()
        verify_files()

    for fault in ('first', 'last', 'undo', 'commit', 'resume'):
        injection = 'last' if fault == 'resume' else fault
        with process(binary, injection) as proc:
            admin.wait_ready(proc)
            if original_live is None:
                original_live = live()
            verify_originals()
            if injection in ('first', 'last'):
                try:
                    admin.post(api, fields)
                    raise AssertionError('interrupted save returned an HTTP response')
                except (http.client.RemoteDisconnected, http.client.IncompleteRead, ConnectionResetError):
                    assert proc.wait(timeout=5) == (81 if injection == 'first' else 82)
            elif fault == 'undo':
                assert 'partial save' in admin.submit(api, fields, success=False)
                values = live()
                runtime_fields = {4: ('worker_io', 'max_post_size'), 2: ('level', 'access_log'),
                                  5: ('gzip_level', 'hostname')}[page]
                expected_extension = str(original_live[runtime_fields[0]]) if page == 2 else xml_fields[2]
                assert str(values[runtime_fields[0]]) == expected_extension
                assert values[runtime_fields[1]] == (xml_fields[5] if page == 2 else xml_fields[4])
                assert 'partial save' in admin.submit(api, dict(item=0, queue_time_out=9), success=False)
                for blocked in (dict(item=1, memory='1M'), dict(item=2, level=5),
                                dict(item=5, hostname='blocked.example.test'), dict(item=6, manage_host='localhost')):
                    assert 'partial save' in admin.submit(api, blocked, success=False)
                assert 'configuration reload failed' in admin.submit('/core.whm?whm_call=reload&format=json', {}, success=False)
                assert 'settings recovery pending; refusing reload until restart' in admin.server_log.read_text(encoding='utf-8')
                assert admin.post('/reload', {})[0] == 503
            else:
                assert 'failed to save' in admin.submit(api, fields, success=False)
                verify_originals()
            if fault != 'commit':
                assert_security((config, io), security)
                for index, path in enumerate((config, io)):
                    temporary = path.with_suffix('.xml.tmp')
                    if temporary.exists():
                        assert_security((temporary,), (security[index],))
                assert journal.stat().st_mode & 0o777 == 0o600
                expected_extension = xml_fields[2] if injection == 'last' or first_file == io else original_extension_value
                assert ET.parse(io).find(xml_fields[0]).get(xml_fields[1]) == expected_extension
                expected = xml_fields[5] if injection == 'last' or first_file == config else xml_fields[4]
                assert ET.parse(config).findtext(xml_fields[3]) == expected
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
            assert last_file.read_bytes() == original_files[last_file]
            assert first_file.read_bytes() == published[0 if first_file == config else 1]
            assert journal.read_bytes() == published[2]
            print('PASS: rejected changed file, retained journal and interrupted recovery after one restore')
        restart(recovery)
        print('PASS: page %d %s fault, exact original bytes, runtime values and journal cleanup' % (page, fault))
        if previous and fault in ('first', 'last', 'resume'):
            # Never let a binary without recovery support open a pending set.
            verify_files()
            restart(previous)
            restart(recovery)
            print('PASS: %s recovery -> previous binary -> candidate, same configuration and runtime values' % fault)


def run_single(binary, root, recovery, page):
    for name in ('etc', 'ext', 'bin', 'var', 'tmp', 'log', 'www'):
        (root / name).mkdir()
    with socket.socket() as reserve:
        reserve.bind(('127.0.0.1', 0))
        admin = Management(root, reserve.getsockname()[1])
    config = root / 'etc/config.xml'
    config.write_text(f'''<config><worker_thread>2</worker_thread>{admin.xml}
<cache default="0" memory="16M" disk="0"/></config>''', encoding='utf-8')
    before = config.read_bytes()
    fields = dict(item=1, memory='32M') if page == 1 else dict(item=6, manage_host='localhost|rejected.example.test')
    baseline = None
    for program, fault in ((binary, 'replace'), (recovery, '')):
        executable = copy_server(str(program), str(root / 'bin'))
        with patch.dict(os.environ, KANGLE_TEST_SETTINGS_FAULT=fault):
            proc = start_server(executable, root)
        try:
            admin.wait_ready(proc)
            live = {key: value for key, value in admin.result('config&item=%d' % page).items()
                    if key != 'config_revision'}
            if baseline is None:
                baseline = live
                admin.submit('/core.whm?whm_call=config_submit&format=json', fields, success=False)
                actual = {key: value for key, value in admin.result('config&item=%d' % page).items()
                          if key != 'config_revision'}
                assert actual == baseline
            else:
                assert live == baseline
            assert config.read_bytes() == before
            assert not Path(str(config) + '.tmp').exists()
            assert not Path(str(config) + '.settings-txn').exists()
        finally:
            stop_server(proc, executable)
            proc._kangle_log.close()
    print('PASS: page %d single-file replacement failure, unchanged runtime/disk and restart' % page)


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
        root = Path(tmp)
        for page in (4, 2, 5):
            case = root / str(page)
            case.mkdir()
            run(fixture, case, recovery, previous, page)
        for page in (1, 6):
            case = root / str(page)
            case.mkdir()
            run_single(fixture, case, recovery, page)
