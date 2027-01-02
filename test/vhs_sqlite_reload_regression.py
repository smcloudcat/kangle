"""SQLite read errors must preserve live sites and make reload fail."""
import argparse
from contextlib import closing
import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlencode

from management_fixture import Management
from runtime_fixture import copy_server, stop_server


class Server:
    def __init__(self, binary, module, root, startup_fault=None):
        self.root = root
        for name in ('bin', 'etc', 'ext', 'var', 'tmp', 'www', 'changed'):
            (root / name).mkdir()
        with socket.socket() as business, socket.socket() as manage:
            business.bind(('127.0.0.1', 0))
            manage.bind(('127.0.0.1', 0))
            self.port = business.getsockname()[1]
            self.management = Management(root, manage.getsockname()[1])
        self.exe = copy_server(str(binary), str(root / 'bin'))
        shutil.copy2(module, root / 'bin' / module.name)
        (root / 'www/index.txt').write_bytes(b'original')
        (root / 'changed/index.txt').write_bytes(b'changed')
        self.database = root / 'etc/vhs.db'
        self.execute('''CREATE TABLE vhost(name PRIMARY KEY, uid, gid, doc_root, status, inherit);
            CREATE TABLE vhost_info(vhost, type, name, value, id);
            INSERT INTO vhost VALUES ('db-a', NULL, NULL, 'www', 0, 1);
            INSERT INTO vhost VALUES ('db-b', NULL, NULL, 'www', 0, 1);
            INSERT INTO vhost_info VALUES ('db-a', 0, 'a.test', '', 1);
            INSERT INTO vhost_info VALUES ('db-a', 0, 'alias.test', '', 2);
            INSERT INTO vhost_info VALUES ('db-b', 0, 'b.test', '', 3);''')
        (root / 'etc/config.xml').write_text(f'''<config>
            <worker_thread>2</worker_thread><auth_delay>0</auth_delay>
            <listen ip="127.0.0.1" port="{self.port}" type="http"/>
            {self.management.xml}
            <cache default="0" memory="0" disk="0"/>
            <request action="vhs"/><response action="allow"/>
            <vhs><mime_type ext="txt" type="text/plain"/></vhs>
            <vh name="file" doc_root="www" inherit="1"><host>file.test</host></vh>
            <vh_database driver="bin/{module.name}" dbname="etc/vhs.db"/>
            </config>''', encoding='utf-8')
        self.fault = root / 'fault'
        if startup_fault:
            self.inject(*startup_fault)
        environment = dict(os.environ, KANGLE_TEST_SQLITE_FAULT=str(self.fault))
        self.log = (root / 'console.log').open('wb')
        self.proc = subprocess.Popen([self.exe, '-n', '-g'], cwd=root, env=environment,
                                     stdout=self.log, stderr=self.log)
        if startup_fault:
            return
        try:
            self.management.wait_ready(self.proc)
            self.expect_original_sites()
        except BaseException:
            self.close()
            raise

    def execute(self, sql):
        with closing(sqlite3.connect(self.database)) as database:
            database.executescript(sql)

    def get(self, host):
        with closing(http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)) as connection:
            connection.request('GET', '/index.txt', headers={'Host': host})
            response = connection.getresponse()
            return response.status, response.read()

    def expect_original_sites(self):
        for host in ('a.test', 'alias.test', 'b.test', 'file.test'):
            assert self.get(host) == (200, b'original'), host

    def reload(self, query='reload', *, success=True):
        status, body = self.management.post('/core.whm?format=json&whm_call=' + query, {})
        reply = json.loads(body)
        assert status == 200 and (str(reply['status']) == '200') == success, (query, status, reply)
        return reply

    def inject(self, mode, code, after):
        self.fault.write_text(f'{mode} {code} {after}\n', encoding='ascii')

    def native_reload(self, *, site=False, expected=503):
        path = '/reload'
        if site:
            path += '?' + urlencode({'file': '@vhd|db-a'})
        status, _ = self.management.post(path, {})
        assert status == expected, (path, status, expected)

    def clear_fault(self):
        self.fault.unlink()

    def close(self):
        try:
            stop_server(self.proc, self.exe)
        finally:
            self.log.close()


def run(binary, module, root):
    server = Server(binary, module, root)
    try:
        for code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_CORRUPT):
            for mode, positions, call in (
                ('s', (0, 1), 'reload'),
                ('l', (0,), 'reload_vh&name=db-a'),
                ('i', (0, 1), 'reload_vh&name=db-a'),
            ):
                for after in positions:
                    server.inject(mode, code, after)
                    server.reload(call, success=False)
                    server.native_reload(site=mode != 's')
                    server.expect_original_sites()
                    server.clear_fault()
                    server.reload(call)
                    server.expect_original_sites()
                    print(f'PASS: mode={mode} code={code} after={after}; sites kept, error reported, retry recovered', flush=True)

        for code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_CORRUPT):
            for mode, after in (('l', 0), ('i', 0), ('i', 1)):
                # Database generations have second resolution; force a real
                # full-source load rather than silently testing a cache hit.
                time.sleep(1.1)
                server.inject(mode, code, after)
                server.reload(success=False)
                server.native_reload()
                server.expect_original_sites()
                server.clear_fault()
                server.reload()
                server.expect_original_sites()
                print(f'PASS: full reload mode={mode} code={code} after={after}; last good sites retained', flush=True)

        # Enumeration must complete before any row is passed to the loader.
        # Otherwise a changed first site is published during a failed scan.
        time.sleep(1.1)
        server.execute("UPDATE vhost SET doc_root='changed' WHERE name='db-a'; DELETE FROM vhost WHERE name='db-b';")
        server.inject('s', sqlite3.SQLITE_IOERR, 1)
        server.reload(success=False)
        server.expect_original_sites()
        server.clear_fault()
        server.reload()
        assert server.get('a.test') == (200, b'changed')
        assert server.get('alias.test') == (200, b'changed')
        assert server.get('b.test')[0] != 200
        assert server.get('file.test') == (200, b'original')
        print('PASS: failed partial enumeration publishes neither edits nor deletions; complete retry publishes both', flush=True)

        server.execute("DELETE FROM vhost_info WHERE vhost='db-a';")
        server.reload('reload_vh&name=db-a')
        assert server.get('a.test')[0] != 200 and server.get('alias.test')[0] != 200
        server.execute("INSERT INTO vhost_info VALUES ('db-a', 0, 'a.test', '', 1);")
        server.reload('reload_vh&name=db-a')
        assert server.get('a.test') == (200, b'changed')
        server.execute("DELETE FROM vhost WHERE name='db-a'; DELETE FROM vhost_info WHERE vhost='db-a';")
        server.reload('del_vh&name=db-a')
        assert server.get('a.test')[0] != 200 and server.get('file.test') == (200, b'original')
        print('PASS: real empty bindings and real single-site deletion remain effective', flush=True)
        server.log.flush()
        diagnostics = (root / 'console.log').read_text(encoding='utf-8', errors='replace')
        assert all(f'code={code}' in diagnostics for code in (5, 6, 10, 11)), 'missing injected failures'
        print('SQLite reload regression: PASS (32 read-error cases, WHM/native errors, partial scan, deletion and retry controls)', flush=True)
    except BaseException:
        server.log.flush()
        print((root / 'console.log').read_text(encoding='utf-8', errors='replace')[-4000:], flush=True)
        raise
    finally:
        server.close()


def failed_startup(binary, module, root):
    for mode, after in (('s', 0), ('l', 0), ('i', 1)):
        case = root / mode
        case.mkdir()
        server = Server(binary, module, case, startup_fault=(mode, sqlite3.SQLITE_BUSY, after))
        try:
            assert server.proc.wait(timeout=10) != 0, 'incomplete startup reported success'
            log = server.management.server_log.read_bytes()
            assert b'initial configuration load failed' in log
            assert b'Start success' not in log
            print(f'PASS: startup mode={mode} after={after}; nonzero exit without readiness', flush=True)
        finally:
            server.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('binary', type=Path)
    parser.add_argument('module', type=Path)
    args = parser.parse_args()
    if sys.flags.optimize:
        parser.error('assertions must be enabled')
    with tempfile.TemporaryDirectory(prefix='kangle-sqlite-reload-') as directory:
        root = Path(directory)
        (root / 'runtime').mkdir()
        run(args.binary.resolve(strict=True), args.module.resolve(strict=True), root / 'runtime')
        failed_startup(args.binary.resolve(strict=True), args.module.resolve(strict=True), root)
