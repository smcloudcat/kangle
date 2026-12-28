"""Linux only: run against the separately linked test/settings_faults fixture."""
from contextlib import contextmanager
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


def run(binary, root):
    for name in ('etc', 'ext', 'bin', 'var', 'tmp', 'log', 'www'):
        (root / name).mkdir()
    executable = copy_server(str(binary), str(root / 'bin'))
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
    def service(fault=''):
        with patch.dict(os.environ, KANGLE_TEST_SETTINGS_FAULT=fault):
            proc = start_server(executable, root)
        try:
            admin.wait_ready(proc)
            yield proc
        finally:
            stop_server(proc, executable)
            proc._kangle_log.close()

    def verify_originals():
        assert (config.read_bytes(), io.read_bytes()) == originals
        assert not journal.exists() and not Path(str(journal) + '.tmp').exists()
        assert not config.with_suffix('.xml.tmp').exists() and not io.with_suffix('.xml.tmp').exists()
        live = admin.result('config&item=4')
        assert int(live['worker_io']) == 2 and live['max_post_size'] == '8M'

    for fault in ('first', 'last', 'undo', 'commit'):
        with service(fault) as proc:
            verify_originals()
            if fault in ('first', 'last'):
                try:
                    admin.post(api, fields)
                    raise AssertionError('interrupted save returned an HTTP response')
                except (http.client.RemoteDisconnected, http.client.IncompleteRead, ConnectionResetError):
                    assert proc.wait(timeout=5) == (81 if fault == 'first' else 82)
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
                expected = '16M' if fault == 'last' else '8M'
                assert ET.parse(config).findtext('max_post_size') == expected
        with service():
            verify_originals()
        print('PASS: %s fault, verified exact original bytes, runtime values and journal cleanup' % fault)


if __name__ == '__main__':
    with tempfile.TemporaryDirectory(prefix='kangle-publish-') as tmp:
        run(Path(sys.argv[1]).resolve(strict=True), Path(tmp))
