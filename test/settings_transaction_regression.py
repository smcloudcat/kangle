"""Rejected settings must never reach callbacks or a later unrelated save."""
from concurrent.futures import ThreadPoolExecutor
import base64
import json
import os
from pathlib import Path
import secrets
import socket
import sys
import tempfile
import threading
import xml.etree.ElementTree as ET

from manage_form_csrf_regression import request, start_server
from management_fixture import Management
from runtime_fixture import copy_server, stop_server

if sys.flags.optimize:
    raise SystemExit('settings transaction regression requires Python assertions')

API = '/core.whm?whm_call=config_submit&format=json'
PAGES = (1, 2, 5, 6)


def run(binary, root):
    for name in ('etc', 'ext', 'bin', 'var', 'tmp', 'log', 'www'):
        (root / name).mkdir()
    executable = copy_server(binary, str(root / 'bin'))
    with socket.socket() as reserve:
        reserve.bind(('127.0.0.1', 0))
        admin = Management(root, reserve.getsockname()[1])
    config, extension = root / 'etc/config.xml', root / 'ext/io.xml'
    tree = ET.fromstring(f'''<config><worker_thread>2</worker_thread>{admin.xml}
<cache default="0" memory="16M" disk="0" max_cache_size="2M" refresh_time="17" future_cache="keep"/>
<access_log>original-access.log</access_log><access_log_handle></access_log_handle>
<log_handle_concurrent>2</log_handle_concurrent><hostname>original.example.test</hostname>
<path_info>1</path_info><io worker="1" max="0" buffer="32K"/>
<firewall bl_time="11" wl_time="22" block_ip_cmd="" report_url="" future_firewall="keep"/>
<request action="allow"/><response action="allow"/></config>''')
    admin_node = tree.find('admin')
    tree.remove(admin_node)
    admin_node.set('manage_host', '')
    admin_node.set('future_admin', 'keep')
    override = ET.fromstring('''<config>
<log level="3" rotate_time="" rotate_size="12M" error_rotate_size="13M" logs_day="4" logs_size="14M" radio="0" log_handle="0" future_log="keep"/>
<compress gzip_level="5" br_level="3" zstd_level="3" only_cache="0" min_length="333" future_compress="keep"/>
</config>''')
    override.append(admin_node)
    config.write_bytes(ET.tostring(tree))
    extension.write_bytes(b'<!--#start 20 -->\n' + ET.tostring(override))
    extension.chmod(0o600)
    files = (config, extension)
    journal = Path(str(config) + '.settings-txn')

    def raw_files():
        return tuple(path.read_bytes() for path in files)

    def disk_settings():
        roots = [ET.parse(path).getroot() for path in files]
        return [{node.tag: (dict(node.attrib), (node.text or '').strip())
                 for node in tree if node.tag != 'io'} for tree in roots]

    def live_settings():
        return {page: {key: value for key, value in admin.result('config&item=%d' % page).items()
                       if key != 'config_revision'} for page in PAGES}

    def revisions():
        return {page: admin.result('config&item=%d' % page)['config_revision'] for page in range(7)}

    def clean():
        assert not journal.exists() and not Path(str(journal) + '.tmp').exists()
        assert all(not Path(str(path) + '.tmp').exists() for path in files)

    def reload():
        admin.submit('/core.whm?whm_call=reload&format=json', {})

    changes = {
        1: dict(memory='32M', unexpected='ignore'),
        2: dict(access_log='rejected-access.log', log_handle_concurrent=9, level=4,
                unexpected='ignore'),
        5: dict(hostname='rejected.example.test', gzip_level=8, path_info=0,
                unexpected='ignore'),
        6: dict(manage_host='localhost|rejected.example.test', crypt='plain', unexpected='ignore'),
    }
    proc = start_server(executable, root)
    try:
        admin.wait_ready(proc)
        initial_live, initial_disk = live_settings(), disk_settings()
        for page in PAGES:
            before = raw_files()
            current = admin.result('config&item=%d' % page).get('config_revision')
            blocked = Path(str(extension if page == 6 else config) + '.tmp')
            blocked.mkdir()
            try:
                for native in (False, True):
                    endpoint = '/configsubmit?item=%d' % page if native else API
                    payload = dict(changes[page], item=page)
                    failure = admin.submit(endpoint, payload, success=False)
                    assert ('failed to save' in failure if isinstance(failure, str)
                            else b'failed to save' in failure), failure
                    assert raw_files() == before, 'failed staging modified an original'
                    assert live_settings() == initial_live, 'rejected page %d changed runtime' % page
                    if current:
                        assert admin.result('config&item=%d' % page)['config_revision'] == current
            finally:
                blocked.rmdir()
            clean()
            admin.submit(API, dict(item=4, worker_io=2 if page in (1, 5) else 1))
            assert disk_settings() == initial_disk, 'unrelated save persisted rejected settings'
            reload()
            assert live_settings() == initial_live, 'reload activated rejected settings'
            print('PASS: page %d staging failure, native/WHM, unrelated save and reload' % page)

        before = raw_files()
        blocked = Path(str(extension) + '.tmp')
        blocked.mkdir()
        try:
            admin.submit(API, dict(item=6, password=secrets.token_hex(24)), success=False)
            assert raw_files() == before and live_settings() == initial_live
            admin.submit('/core.whm?whm_call=change_admin_password&format=json',
                         dict(admin_user='fixture', admin_passwd=secrets.token_hex(24)), success=False)
            assert raw_files() == before and live_settings() == initial_live
        finally:
            blocked.rmdir()
        clean()
        print('PASS: both credential endpoints retain the working password after failed staging')

        tokens = revisions()
        for page in PAGES:
            assert ("name='config_revision' value='%s'" % tokens[page]).encode() in admin.get('/config?item=%d' % page)
        # The submitted values are already present, including explicitly empty policy.
        before = raw_files()
        for page, fields in ((1, dict(memory='16M')), (2, dict(level=3)),
                             (5, dict(gzip_level=5)), (6, dict(manage_host=''))):
            admin.submit(API, dict(fields, item=page, config_revision=tokens[page], unexpected='ignore'))
            assert raw_files() == before, 'page %d no-op rewrote files' % page
            assert revisions() == tokens, 'page %d no-op invalidated forms' % page

        if os.name == 'nt':
            for page in PAGES:
                before, live, tokens = raw_files(), live_settings(), revisions()
                # Readers without FILE_SHARE_DELETE reject a real replacement.
                with (extension if page == 6 else config).open('rb'):
                    admin.submit(API, dict(changes[page], item=page), success=False)
                assert raw_files() == before and live_settings() == live
                assert revisions() == tokens
                clean()
            print('PASS: Windows first/second replacement failures preserve exact bytes and runtime')

        for page, field, values in ((1, 'memory', ('20M', '24M')), (2, 'level', (4, 5)),
                                    (5, 'hostname', ('first.example.test', 'second.example.test')),
                                    (6, 'manage_host', ('localhost|first.example.test', 'localhost|second.example.test'))):
            tokens = revisions()
            barrier = threading.Barrier(2, timeout=5)

            def edit(value):
                barrier.wait()
                status, body = admin.post(API, dict(item=page, config_revision=tokens[page], **{field: value}))
                assert status == 200
                return str(json.loads(body)['status'])

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(edit, values))
            assert sorted(value.split()[0] for value in results) == ['200', '409'], results
            current = revisions()
            assert current[page] != tokens[page]
            assert all(current[other] == token for other, token in tokens.items() if other != page)
            stale = admin.submit('/configsubmit?item=%d' % page,
                                 dict(config_revision=tokens[page], **{field: values[0]}), success=False)
            assert b'configuration changed;' in stale
            print('PASS: page %d one concurrent winner, stale native form rejected, other revisions unchanged' % page)

        # Partial updates preserve hidden/forward-compatible fields and do not store request metadata.
        roots = [ET.parse(path).getroot() for path in files]
        for root_node in roots:
            for node in root_node:
                assert not {'item', 'config_revision', 'unexpected'} & set(node.attrib)
        assert roots[0].find('cache').get('future_cache') == 'keep'
        assert roots[1].find('log').get('future_log') == 'keep'
        assert roots[1].find('log').get('rotate_size') == '12M'
        assert roots[0].findtext('access_log') == 'original-access.log'
        assert roots[0].findtext('log_handle_concurrent') == '2'
        assert roots[1].find('compress').get('future_compress') == 'keep'
        assert roots[1].find('compress').get('min_length') == '333'
        assert roots[1].find('admin').get('future_admin') == 'keep'
        assert roots[1].find('admin').get('password') == admin.credentials['password']
        assert roots[0].find('firewall').get('future_firewall') == 'keep'
        assert roots[0].findtext('path_info') == '1', 'partial WHM update cleared an omitted checkbox'
        clean()

        # Native unchecked boxes are omitted; partial WHM requests omit unchanged fields.
        admin.submit('/configsubmit?item=5', dict(hostname='native.example.test'))
        assert int(admin.result('config&item=5')['path_info']) == 0
        admin.submit(API, dict(item=5, hostname='partial.example.test'))
        assert int(admin.result('config&item=5')['path_info']) == 0
        assert admin.submit('/core.whm?whm_call=change_admin_password&format=json',
                            dict(user='fixture', password=secrets.token_hex(24), config_revision='stale'),
                            success=False).startswith('409 ')

        # A real password change commits only the explicit fields and preserves policy.
        password = secrets.token_hex(24)
        policy = dict(roots[1].find('admin').attrib)
        admin.submit(API, dict(item=6, password=password, unexpected='ignore', crypt='plain'))
        admin.auth = {'Authorization': 'Basic ' + base64.b64encode(('fixture:' + password).encode()).decode()}
        admin.credentials['password'] = password
        stored = ET.parse(extension).find('admin').attrib
        assert stored['password'].startswith('sha256$') and stored['crypt'] == 'sha256'
        assert all(stored[key] == value for key, value in policy.items() if key not in ('password', 'crypt'))
        assert password.encode() not in extension.read_bytes()
        assert request(admin.port, 'GET', '/csrf_token', admin.host,
                       {'Authorization': 'Basic ' + base64.b64encode(('fixture:' + policy['password']).encode()).decode()})[0] == 401
        live, disk, tokens = live_settings(), raw_files(), revisions()
        reload()
        assert live_settings() == live and raw_files() == disk
    finally:
        stop_server(proc, executable)
        proc._kangle_log.close()

    proc = start_server(executable, root)
    try:
        admin.wait_ready(proc)
        assert live_settings() == live and raw_files() == disk, 'restart changed accepted settings'
        for page in PAGES:
            failure = admin.submit(API, dict(changes[page], item=page, config_revision=tokens[page]), success=False)
            assert failure.startswith('409 ')
        clean()
    finally:
        stop_server(proc, executable)
        proc._kangle_log.close()
    print('PASS: partial merge, field allowlists, password commit, restart and stale pre-restart forms')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory(prefix='kangle-settings-transaction-') as tmp:
        run(str(Path(sys.argv[1]).resolve(strict=True)), Path(tmp))
