"""Real saves retain configuration access controls, including failure paths."""
import os
from pathlib import Path
import socket
import sys
import tempfile

from config_security_fixture import assert_security, named_acl, private_acl, snapshot
from manage_form_csrf_regression import start_server
from management_fixture import Management
from runtime_fixture import copy_server, stop_server

if sys.flags.optimize:
    raise SystemExit('configuration permission regression requires Python assertions')


def run(binary, root):
    for name in ('etc', 'ext', 'bin', 'var', 'tmp', 'log', 'www'):
        (root / name).mkdir()
    executable = copy_server(binary, str(root / 'bin'))
    with socket.socket() as reserve:
        reserve.bind(('127.0.0.1', 0))
        admin = Management(root, reserve.getsockname()[1])
    config, extension = root / 'etc/config.xml', root / 'ext/io.xml'
    config.write_text('''<config><worker_thread>2</worker_thread>
<cache default="0" memory="16M" disk="0"/><access_log>original.log</access_log></config>''',
                      encoding='utf-8')
    extension.write_text('<!--#start 20 -->\n<config>' + admin.xml + '<log level="3"/></config>',
                         encoding='utf-8')
    files = (config, extension)
    api = '/core.whm?whm_call=config_submit&format=json'
    proc = start_server(executable, root)
    counter = 0
    try:
        admin.wait_ready(proc)
        cases = ('protected', 'inherited') if os.name == 'nt' else ('0600', '0640')
        if sys.platform.startswith('linux'):
            cases += ('acl',)
        for case in cases:
            for path in files:
                if os.name == 'nt':
                    private_acl(path, protected=case == 'protected')
                else:
                    path.chmod(int(case, 8) if case != 'acl' else 0o640)
                    groups = os.getgroups()
                    if os.geteuid() == 0:
                        os.chown(path, 65534, 65534)
                    elif groups:
                        os.chown(path, -1, groups[0])
                    if case == 'acl':
                        named_acl(path)
            expected = tuple(snapshot(path) for path in files)
            counter += 1
            admin.submit(api, dict(item=1, memory='%dM' % (16 + counter)))
            admin.submit(api, dict(item=6, manage_host='localhost|case%d.example.test' % counter))
            admin.submit(api, dict(item=2, access_log='access-%d.log' % counter, level=counter + 3))
            assert_security(files, expected)
            print('PASS: %s access controls survive default, credential-extension and multi-file saves' % case)

            before = tuple(path.read_bytes() for path in files)
            blocked = Path(str(extension) + '.tmp')
            blocked.mkdir()
            try:
                admin.submit(api, dict(item=2, access_log='rejected.log', level=2), success=False)
            finally:
                blocked.rmdir()
            assert tuple(path.read_bytes() for path in files) == before
            assert_security(files, expected)

            if os.name == 'nt':
                with extension.open('rb'):
                    admin.submit(api, dict(item=2, access_log='rejected.log', level=2), success=False)
                assert tuple(path.read_bytes() for path in files) == before
                assert_security(files, expected)
            else:
                victim = root / 'victim'
                victim.write_bytes(b'never truncate another file')
                victim.chmod(0o600)
                for link in ('symbolic', 'hard'):
                    temporary = Path(str(extension) + '.tmp')
                    if link == 'symbolic':
                        temporary.symlink_to(victim)
                    else:
                        os.link(victim, temporary)
                    counter += 1
                    admin.submit(api, dict(item=6, manage_host='localhost|case%d.example.test' % counter))
                    assert victim.read_bytes() == b'never truncate another file'
                    assert victim.stat().st_mode & 0o777 == 0o600
                    assert_security(files, expected)
                victim.unlink()
            assert not Path(str(config) + '.settings-txn').exists()
            assert all(not Path(str(path) + '.tmp').exists() for path in files)
        disk = tuple(path.read_bytes() for path in files)
        admin.submit('/core.whm?whm_call=reload&format=json', {})
        assert_security(files, expected)
    finally:
        stop_server(proc, executable)
        proc._kangle_log.close()
    proc = start_server(executable, root)
    try:
        admin.wait_ready(proc)
        assert tuple(path.read_bytes() for path in files) == disk
        assert_security(files, expected)
    finally:
        stop_server(proc, executable)
        proc._kangle_log.close()
    print('PASS: failures, rollback, hostile temporary names, reload and restart retain file security')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory(prefix='kangle-config-permissions-') as tmp:
        run(str(Path(sys.argv[1]).resolve(strict=True)), Path(tmp))
