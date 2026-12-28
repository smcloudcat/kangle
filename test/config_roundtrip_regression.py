"""Management forms must preserve settings they do not edit."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import socket
import struct
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
import zlib

from manage_form_csrf_regression import start_server
from management_fixture import Management
from runtime_fixture import copy_server, stop_server

if sys.flags.optimize:
    raise SystemExit('configuration regression requires Python assertions')


def check_recovery(executable, root, management, files, original, verify):
    # Model the on-disk boundaries without timing a kill between two renames.
    # Both versions are the real bytes emitted by the server in this test.
    config, override = files
    updated = tuple(path.read_bytes() for path in files)
    journal = config.with_suffix('.xml.settings-txn')
    data = bytearray(b'KST1' + struct.pack('<I', 2))
    for index, name in ((1, b'ext|io.xml_'), (0, b'default')):
        data += struct.pack('<IIII', len(name), len(original[index]), len(updated[index]), zlib.crc32(updated[index]))
        data += name + original[index]
    data += struct.pack('<I', zlib.crc32(data))

    def start(recover):
        proc = start_server(executable, root)
        try:
            if recover:
                management.wait_ready(proc)
                verify()
                assert not journal.exists()
                assert tuple(path.read_bytes() for path in files) == original, 'not restored byte for byte'
            else:
                assert proc.wait(timeout=8) != 0, 'ambiguous settings should block startup'
                assert journal.exists(), 'lost recovery journal'
        finally:
            stop_server(proc, executable)
            proc._kangle_log.close()

    journal.write_bytes(data[:-1])
    journal.chmod(0o600)
    start(False)
    assert tuple(path.read_bytes() for path in files) == updated
    journal.write_bytes(data)
    # An unrelated edit to the last recovery target must stop the entire pass.
    external = updated[1] + b'\n<!-- external edit -->'
    override.write_bytes(external)
    start(False)
    assert (config.read_bytes(), override.read_bytes()) == (updated[0], external)
    override.write_bytes(updated[1])
    blocked = override.with_suffix('.xml.tmp')
    blocked.mkdir()
    try:
        start(False)
        assert (config.read_bytes(), override.read_bytes()) == (original[0], updated[1])
        assert journal.read_bytes() == data
    finally:
        blocked.rmdir()
    start(True)
    # Crash after the first rename with the second .tmp still staged.
    override.write_bytes(updated[1])
    staged = config.with_suffix('.xml.tmp')
    staged.write_bytes(updated[0])
    journal.write_bytes(data)
    journal.chmod(0o600)
    start(True)
    assert not staged.exists()
    print('PASS: interrupted publication, damaged journal, external edit, interrupted recovery and restart')


def run(binary, root):
    for name in ('etc', 'ext', 'bin', 'var', 'tmp', 'log', 'www'):
        (root / name).mkdir()
    executable = copy_server(binary, str(root / 'bin'))
    with socket.socket() as reserve:
        reserve.bind(('127.0.0.1', 0))
        port = reserve.getsockname()[1]
    management = Management(root, port)
    submit = management.submit
    api = '/core.whm?whm_call=config_submit&format=json'
    config = root / 'etc/config.xml'
    # Include a real rate budget, with room for all checks in one burst.
    config.write_text(f'''<config><worker_thread>2</worker_thread>
{management.xml}
<timeout rw="30" connect="10" queue="5"/>
<connect max="100" max_per_ip="20" max_keep_alive="80" req_rate="50" req_burst="250"/>
<min_free_thread>2</min_free_thread><max_post_size>8M</max_post_size>
<io worker="1" max="1" buffer="32K"/>
<cache default="0" memory="0" disk="0"/>
<request action="allow"/><response action="allow"/></config>''', encoding='utf-8')
    # A lower index wins. Saving must target the owner, not the shadowed node.
    override = root / 'ext/io.xml'
    override.write_text('''<!--#start 20 -->
<config><io worker="2" max="5" buffer="64K" future_option="preserved"/></config>''', encoding='utf-8')

    def revision(item):
        token = management.result('config&item=%d' % item)['config_revision']
        assert token and ("name='config_revision' value='%s'" % token).encode() in management.get('/config?item=%d' % item)
        return token

    def check_concurrent_edits():
        service, resource, io = (revision(item) for item in (0, 3, 4))
        assert 'config_revision' not in management.result('config&item=1')
        submit(api, dict(item=0, config_revision=service, queue_time_out=5))
        assert revision(0) == service, 'no-op invalidated another editor'
        ready = threading.Barrier(2, timeout=5)

        def edit(value):
            ready.wait()
            status, body = management.post(api, dict(item=0, config_revision=service, queue_time_out=value))
            assert status == 200, status
            return str(json.loads(body)['status'])

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(edit, (6, 7)))
        assert sorted(r.split()[0] for r in results) == ['200', '409'], results
        winner = (6, 7)[results.index('200')]
        check_timeout(winner)
        assert revision(0) != service and revision(3) == resource and revision(4) == io
        rejected = submit('/configsubmit?item=0', dict(config_revision=service, queue_time_out=9), success=False)
        assert b'configuration changed;' in rejected
        check_timeout(winner)
        submit('/configsubmit?item=0', dict(config_revision=revision(0), queue_time_out=5))
        check_timeout(5)
        assert b'config_revision' not in config.read_bytes()
        print('PASS: concurrent saves had one winner; stale native form rejected, unrelated pages unaffected')

    def check_timeout(seconds):
        timeout = ET.parse(config).find('timeout').attrib
        assert timeout == dict(rw='30', connect='10', queue=str(seconds)), timeout
        assert int(management.result('config&item=0')['queue_time_out']) == seconds

    def verify(worker, limit, buffer_size):
        tree = ET.parse(config)
        assert tree.find('io').attrib == dict(worker='1', max='1', buffer='32K')
        io = ET.parse(override).find('io').attrib
        connect = tree.find('connect').attrib
        assert io == dict(worker=str(worker), max='0', buffer=buffer_size,
                          future_option='preserved'), io
        assert connect['max'] == str(limit) and connect['max_per_ip'] == '20', connect
        assert connect.get('req_rate') == '50' and connect.get('req_burst') == '250', connect
        assert 'unexpected' not in connect, connect
        assert ('io_buffer:' + buffer_size).encode() in management.get('/config?item=4'), 'runtime buffer'
        values = management.result('config&item=3')
        assert int(values['max']) == limit, 'runtime limit'
        assert (int(values['req_rate']), int(values['req_burst'])) == (50, 250), 'runtime rate'

    def verify_settings():
        resource = management.result('config&item=3')
        io = management.result('config&item=4')
        live = (int(resource['max']), int(resource['min_free_thread']), int(io['worker_io']), io['max_post_size'])
        tree = ET.parse(config)
        disk = (int(tree.find('connect').get('max')), int(tree.findtext('min_free_thread')),
                int(ET.parse(override).find('io').get('worker')), tree.findtext('max_post_size'))
        assert live == disk == (140, 0, 5, '8M'), (live, disk)
        assert tree.findtext('worker_thread') == '2'
        assert int(management.result('config&item=0')['worker_thread']) == 2
        check_timeout(3)

    for restart in (False, True):
        proc = start_server(executable, root)
        try:
            management.wait_ready(proc)
            if not restart:
                home = management.get('/')
                assert b'/left_menu' in home and b'/main' in home, 'native management entry'
                check_concurrent_edits()
                native = dict(time_out=30, connect_time_out=10, worker_thread=2)
                submit('/configsubmit?item=0', native)
                check_timeout(5)
                for invalid in ('-1', '5s', '2147483648'):
                    submit(api, dict(item=0, queue_time_out=invalid), success=False)
                    check_timeout(5)
                submit(api, dict(item=0, queue_time_out=0))
                check_timeout(0)
                submit('/configsubmit?item=0', dict(native, queue_time_out=3))
                check_timeout(3)
                for whm, worker, limit in ((False, 3, 120), (True, 4, 140)):
                    for item, fields in ((4, dict(worker_io=worker, max_io=0, max_post_size='8M')),
                                         (3, dict(max=limit, max_per_ip=20, max_keep_alive=80,
                                                  worker_dns=8, fiber_stack_size=0, min_free_thread=0,
                                                  unexpected='ignore'))):
                        if whm:
                            fields.pop('max_io' if item == 4 else 'max_per_ip')
                            submit(api, dict(fields, item=item))
                        else:
                            submit('/configsubmit?item=%d' % item, fields)
                    verify(worker, limit, '64K')
                # Force a real reload and observe a changed value before saving again.
                io_token = revision(4)
                tree = ET.parse(override)
                tree.find('io').set('buffer', '128K')
                override.write_bytes(b'<!--#start 20 -->\n' + ET.tostring(tree.getroot()))
                stamp = time.time() + 5
                os.utime(override, (stamp, stamp))
                conflict = dict(item=4, worker_io=9, config_revision=io_token)
                assert submit(api, conflict, success=False).startswith('409 ')
                submit('/core.whm?whm_call=reload&format=json', {})
                assert io_token != revision(4)
                assert submit(api, conflict, success=False).startswith('409 ')
                verify(4, 140, '128K')
                submit('/configsubmit?item=4', dict(worker_io=5, max_io=0, max_post_size='8M'))
                verify_settings()
                # A directory at the staging path reliably fails even as root.
                # The IO node belongs to ext/io.xml; max_post_size is in etc/config.xml.
                blocked = config.with_suffix('.xml.tmp')
                before = (config.read_bytes(), override.read_bytes())
                io_token = revision(4)
                blocked.mkdir()
                try:
                    submit(api, dict(item=3, max=160, min_free_thread=9), success=False)
                    submit(api, dict(item=4, worker_io=7, max_post_size='16M'), success=False)
                    submit(api, dict(item=0, queue_time_out=8, worker_thread=4), success=False)
                finally:
                    blocked.rmdir()
                verify_settings()
                assert (config.read_bytes(), override.read_bytes()) == before, 'failed write touched an original file'
                assert not override.with_suffix('.xml.tmp').exists(), 'abandoned staging file'
                journal = config.with_suffix('.xml.settings-txn')
                blocked_journal = config.with_suffix('.xml.settings-txn.tmp')
                blocked_journal.mkdir()
                try:
                    submit(api, dict(item=4, worker_io=7, max_post_size='16M'), success=False)
                finally:
                    blocked_journal.rmdir()
                verify_settings()
                assert not journal.exists() and (config.read_bytes(), override.read_bytes()) == before
                assert not blocked.exists() and not override.with_suffix('.xml.tmp').exists()
                if os.name == 'nt':
                    # Deny replacement of the second file after the first was published.
                    with config.open('rb'):
                        submit(api, dict(item=4, worker_io=7, max_post_size='16M'), success=False)
                    verify_settings()
                    assert (config.read_bytes(), override.read_bytes()) == before, 'rollback changed original bytes'
                    assert not journal.exists()
                    assert not blocked.exists() and not override.with_suffix('.xml.tmp').exists()
                assert io_token == revision(4), 'failed save invalidated the form'
            else:
                assert submit(api, dict(item=4, worker_io=9, config_revision=io_token), success=False).startswith('409 ')
                verify_settings()
            verify(5, 140, '128K')
            check_timeout(3)
            if restart:
                submit(api, dict(item=4, worker_io=7, max_post_size='16M', config_revision=revision(4)))
                verify(7, 140, '128K')
                assert ET.parse(config).findtext('max_post_size') == '16M'
                assert management.result('config&item=4')['max_post_size'] == '16M'
                assert not journal.exists() and not blocked_journal.exists()
        finally:
            stop_server(proc, executable)
            proc._kangle_log.close()
    check_recovery(executable, root, management, (config, override), before, verify_settings)
    print('PASS: configuration roundtrip, single/multi-file staging failures, restart and retry')
    if os.name == 'nt':
        print('PASS: failed second replacement restored original file bytes')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory(prefix='kangle-config-roundtrip-') as tmp:
        run(str(Path(sys.argv[1]).resolve(strict=True)), Path(tmp))
