"""Exercise installed native packages without touching an existing service root."""
import argparse
from contextlib import closing, contextmanager
import hashlib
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
import xml.etree.ElementTree as ET

if sys.flags.optimize:
    raise SystemExit('installed package acceptance requires Python assertions')

from ci_release_regression import check_build, check_install
from config_security_fixture import assert_security, named_acl, private_acl, snapshot
from manage_form_csrf_regression import start_server
from management_fixture import Management
from runtime_fixture import exe_name, module_name, stop_server

API = '/core.whm?whm_call=config_submit&format=json'
PAYLOADS = {'www': b'original installed site', 'changed': b'updated installed site'}


def digest(path):
    value = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(block)
    return value.hexdigest()


def package_inventory(package, selector):
    check_install(package, selector)
    files = {}
    for path in sorted(package.rglob('*')):
        if path.is_symlink():
            raise ValueError('acceptance requires a self-contained package, not symlinks: ' + str(path))
        if path.is_file():
            files[path.relative_to(package).as_posix()] = digest(path)
    return files


def check_rollback_ready(root):
    pending = sorted(path.relative_to(root).as_posix() for folder in ('etc', 'ext')
                     for path in (root / folder).rglob('*')
                     if path.name.endswith(('.settings-txn', '.settings-txn.tmp', '.xml.tmp')))
    if pending:
        raise RuntimeError('recover pending configuration with the candidate before rollback: ' + ', '.join(pending))


class Installation:
    def __init__(self, root, *, database_attributes=None, legacy_database=False):
        self.root = root / 'service'
        self.root.mkdir()
        self.retired = root / 'retired-assets'
        self.retired.mkdir()
        for name in ('etc', 'ext', 'var', 'tmp', 'log', 'www', 'changed'):
            (self.root / name).mkdir()
        # Management seeds source assets; leave those outside the served tree.
        helper = root / 'management-helper'
        helper.mkdir()
        with socket.socket() as business, socket.socket() as manage:
            business.bind(('127.0.0.1', 0))
            manage.bind(('127.0.0.1', 0))
            self.port = business.getsockname()[1]
            self.admin = Management(helper, manage.getsockname()[1])
        self.admin.server_log = self.root / 'var/server.log'
        self.config = self.root / 'etc/config.xml'
        self.extension = self.root / 'ext/io.xml'
        self.database = self.root / 'etc/vhs.db'
        self.files = (self.config, self.extension)
        self.sequence = 0
        self.checks = 0
        for name, content in PAYLOADS.items():
            (self.root / name / 'index.txt').write_bytes(content)
        database_node = ET.Element('vh_database', driver='bin/' + module_name('vhs_sqlite'), dbname='etc/vhs.db')
        database_node.attrib.update(database_attributes or {})
        database_xml = ET.tostring(database_node, encoding='unicode')
        self.config.write_text(f'''<config><worker_thread>2</worker_thread><auth_delay>0</auth_delay>
<listen ip="127.0.0.1" port="{self.port}" type="http"/>{self.admin.xml}
<max_post_size>8M</max_post_size><cache default="0" memory="16M" disk="0"/>
<request action="vhs"/><response action="allow"/>
<vhs><mime_type ext="txt" type="text/plain"/>{database_xml if legacy_database else ''}</vhs>
<vh name="file" doc_root="www" inherit="1"><host>file.test</host></vh>
{'' if legacy_database else database_xml}
</config>''', encoding='utf-8')
        self.extension.write_text('''<!--#start 20 -->
<config><io worker="2" max="0" buffer="64K" future_option="preserved"/></config>''', encoding='utf-8')
        with closing(sqlite3.connect(self.database)) as database:
            database.executescript('''CREATE TABLE vhost(name PRIMARY KEY, uid, gid, doc_root, status, inherit);
CREATE TABLE vhost_info(vhost, type, name, value, id);
INSERT INTO vhost VALUES ('db-a', NULL, NULL, 'www', 0, 1);
INSERT INTO vhost VALUES ('db-b', NULL, NULL, 'www', 0, 1);
INSERT INTO vhost_info VALUES ('db-a', 0, 'a.test', '', 1);
INSERT INTO vhost_info VALUES ('db-a', 0, 'alias.test', '', 2);
INSERT INTO vhost_info VALUES ('db-b', 0, 'b.test', '', 3);''')
        for path in self.files:
            private_acl(path)
        if os.name != 'nt':
            self.database.chmod(0o600)
        if sys.platform.startswith('linux'):
            named_acl(self.extension)
        self.security = tuple(snapshot(path) for path in self.files)
        self.database_security = snapshot(self.database)
        self.backup = tuple(path.read_bytes() for path in self.files)
        self.database_backup = root / 'vhs-backup.db'
        with closing(sqlite3.connect(self.database)) as source:
            with closing(sqlite3.connect(self.database_backup)) as target:
                source.backup(target)

    def check(self, condition, message):
        self.checks += 1
        if not condition:
            raise AssertionError(message)

    @property
    def binary(self):
        return self.root / 'bin' / exe_name('kangle')

    def install(self, package, inventory):
        check_rollback_ready(self.root)
        self.sequence += 1
        for name in ('bin', 'webadmin', 'include'):
            destination = self.root / name
            if destination.exists():
                destination.rename(self.retired / ('%d-%s' % (self.sequence, name)))
            shutil.copytree(package / name, destination)
            actual = {path.relative_to(self.root).as_posix(): digest(path)
                      for path in destination.rglob('*') if path.is_file()}
            expected = {name_: value for name_, value in inventory.items() if name_.startswith(name + '/')}
            self.check(actual == expected, 'installed assets do not match the selected package: ' + name)
        shutil.copy2(package / 'etc/config-default.xml', self.root / 'etc/config-default.xml')

    @contextmanager
    def running(self):
        proc = start_server(self.binary, self.root)
        try:
            self.admin.wait_ready(proc)
            yield
        finally:
            stop_server(proc, str(self.binary))
            proc._kangle_log.close()
        self.check(proc.returncode == 0, 'service did not stop gracefully')

    def settings(self, worker, maximum):
        values = self.admin.result('config&item=4')
        self.check(int(values['worker_io']) == worker and values['max_post_size'] == maximum,
                   'installed service did not load the expected settings')
        self.check(ET.parse(self.extension).find('io').get('future_option') == 'preserved',
                   'unknown configuration attribute was lost')
        assert_security(self.files, self.security)
        assert_security((self.database,), (self.database_security,))

    def sites(self, changed=False):
        for host in ('a.test', 'alias.test', 'b.test', 'file.test'):
            with closing(http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)) as connection:
                connection.request('GET', '/index.txt', headers={'Host': host})
                response = connection.getresponse()
                content = PAYLOADS['changed' if changed and host in ('a.test', 'alias.test') else 'www']
                self.check((response.status, response.read()) == (200, content), 'site mismatch: ' + host)

    def rejected_save(self):
        before = tuple(path.read_bytes() for path in self.files)
        blocked = Path(str(self.config) + '.tmp')
        blocked.mkdir()
        try:
            result = self.admin.submit(API, dict(item=4, worker_io=9, max_post_size='32M'), success=False)
            self.check('failed to save' in result, 'staging failure was not reported')
            self.check(tuple(path.read_bytes() for path in self.files) == before, 'failed save changed configuration')
        finally:
            blocked.rmdir()
        check_rollback_ready(self.root)

    def pending_rollback_control(self):
        journal = Path(str(self.config) + '.settings-txn')
        journal.write_bytes(b'fixture pending transaction; never launch a service with this marker')
        try:
            try:
                check_rollback_ready(self.root)
            except RuntimeError:
                self.check(True, 'pending rollback was blocked')
            else:
                raise AssertionError('rollback accepted a pending transaction')
        finally:
            journal.unlink()

    def database_check(self, changed):
        with closing(sqlite3.connect(self.database)) as database:
            self.check(database.execute('PRAGMA quick_check').fetchall() == [('ok',)], 'database integrity failed')
            rows = database.execute('SELECT name,doc_root FROM vhost ORDER BY name').fetchall()
            self.check(rows == [('db-a', 'changed' if changed else 'www'), ('db-b', 'www')],
                       'database rows were not preserved')

    def restore_backup(self):
        check_rollback_ready(self.root)
        for path, content, security in zip(self.files, self.backup, self.security):
            temporary = Path(str(path) + '.restore')
            temporary.write_bytes(content)
            if os.name == 'nt':
                private_acl(temporary)
            else:
                shutil.copystat(path, temporary)
            assert_security((temporary,), (security,))
            os.replace(temporary, path)
        with closing(sqlite3.connect(self.database_backup)) as source:
            with closing(sqlite3.connect(self.database)) as target:
                source.backup(target)
        self.check(tuple(path.read_bytes() for path in self.files) == self.backup,
                   'configuration backup was not restored exactly')
        assert_security(self.files, self.security)
        assert_security((self.database,), (self.database_security,))

    def refused_startup(self):
        proc = start_server(self.binary, self.root)
        marker = ('Start success [pid=%d].' % proc.pid).encode('ascii')
        try:
            try:
                code = proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                diagnostics = {'still_running': proc.poll() is None,
                               'reported_ready': self.admin.server_log.is_file() and
                               marker in self.admin.server_log.read_bytes()}
                for host in ('file.test', 'a.test'):
                    try:
                        with closing(http.client.HTTPConnection('127.0.0.1', self.port, timeout=2)) as connection:
                            connection.request('GET', '/index.txt', headers={'Host': host})
                            response = connection.getresponse()
                            diagnostics[host] = response.status
                            response.read()
                    except OSError as error:
                        diagnostics[host] = type(error).__name__
                raise AssertionError('broken candidate did not refuse startup: ' +
                                     json.dumps(diagnostics, sort_keys=True)) from None
            self.check(code != 0, 'broken candidate reported successful startup')
            log = self.admin.server_log.read_bytes()
            self.check(b'initial configuration load failed' in log, 'missing startup failure diagnostic')
            self.check(marker not in log, 'broken candidate reported readiness')
        finally:
            stop_server(proc, str(self.binary))
            proc._kangle_log.close()


def startup_controls(package, inventory, root):
    checks = 0
    cases = (
        ('missing-module', {}, False),
        ('wrong-module-exports', {}, False),
        ('empty-driver', {'driver': ''}, False),
        ('empty-database-name', {'dbname': ''}, False),
        ('legacy-corrupt-module', {}, True),
        ('legacy-empty-database-name', {'dbname': ''}, True),
    )
    for name, attributes, legacy in cases:
        case = root / name
        case.mkdir()
        fixture = Installation(case, database_attributes=attributes, legacy_database=legacy)
        fixture.install(package, inventory)
        module = fixture.root / 'bin' / module_name('vhs_sqlite')
        if name == 'missing-module':
            module.unlink()
        elif name == 'wrong-module-exports':
            shutil.copyfile(fixture.root / 'bin' / module_name('webdav'), module)
        elif name == 'legacy-corrupt-module':
            module.write_bytes(b'invalid test-only module')
        before = tuple(path.read_bytes() for path in fixture.files)
        fixture.refused_startup()
        fixture.check(tuple(path.read_bytes() for path in fixture.files) == before,
                      'failed startup changed configuration: ' + name)
        fixture.database_check(False)
        assert_security(fixture.files, fixture.security)
        checks += fixture.checks
        print('PASS: startup refuses ' + name, flush=True)
    case = root / 'valid-legacy-config'
    case.mkdir()
    fixture = Installation(case, legacy_database=True)
    fixture.install(package, inventory)
    with fixture.running():
        fixture.settings(2, '8M')
        fixture.sites()
    fixture.database_check(False)
    checks += fixture.checks
    print('PASS: valid legacy database configuration still starts and serves sites', flush=True)
    return checks


def run(candidate, previous, selector, root):
    inventories = {name: package_inventory(package, selector)
                   for name, package in (('candidate', candidate), ('previous', previous))}
    binary = 'bin/' + exe_name('kangle')
    for package in dict.fromkeys((candidate, previous)):
        check_build(package / binary, package, selector)
    history = candidate != previous
    if history and inventories['candidate'][binary] == inventories['previous'][binary]:
        raise ValueError('historical rollback requires a different previous binary')
    fixture = Installation(root)
    phases = []

    def phase(name, package, which, worker, maximum, changed):
        fixture.install(package, inventories[which])
        with fixture.running():
            fixture.settings(worker, maximum)
            fixture.sites(changed)
        fixture.database_check(changed)
        phases.append(name)
        print('PASS: ' + name, flush=True)

    phase('initial installed package', previous, 'previous', 2, '8M', False)
    fixture.install(candidate, inventories['candidate'])
    with fixture.running():
        fixture.settings(2, '8M')
        fixture.sites()
        fixture.rejected_save()
        fixture.settings(2, '8M')
        fixture.admin.submit(API, dict(item=4, worker_io=3, max_post_size='12M'))
        fixture.settings(3, '12M')
        with closing(sqlite3.connect(fixture.database)) as database:
            database.execute("UPDATE vhost SET doc_root='changed' WHERE name='db-a'")
            database.commit()
        fixture.admin.submit('/core.whm?format=json&whm_call=reload_vh&name=db-a', {})
        fixture.sites(True)
    accepted = tuple(path.read_bytes() for path in fixture.files)
    fixture.database_check(True)
    phases.append('candidate accepted settings and database update')
    print('PASS: ' + phases[-1], flush=True)
    fixture.pending_rollback_control()
    phase('previous package retains accepted data' if history else 'reinstall retains accepted data',
          previous, 'previous', 3, '12M', True)
    fixture.check(tuple(path.read_bytes() for path in fixture.files) == accepted,
                  'read-only rollback rewrote accepted configuration')
    phase('candidate restart after rollback' if history else 'candidate restart after reinstall',
          candidate, 'candidate', 3, '12M', True)
    fixture.install(candidate, inventories['candidate'])
    (fixture.root / 'bin' / module_name('vhs_sqlite')).write_bytes(b'invalid test-only module')
    fixture.refused_startup()
    fixture.check(tuple(path.read_bytes() for path in fixture.files) == accepted,
                  'failed candidate startup changed configuration')
    fixture.database_check(True)
    phases.append('broken candidate refuses startup')
    print('PASS: ' + phases[-1], flush=True)
    phase('previous package after failed candidate startup' if history else 'reinstall after failed startup',
          previous, 'previous', 3, '12M', True)
    fixture.check(tuple(path.read_bytes() for path in fixture.files) == accepted,
                  'rollback after failed startup rewrote accepted configuration')
    fixture.restore_backup()
    phase('previous package with restored backups' if history else 'reinstall with restored backups',
          previous, 'previous', 2, '8M', False)
    phase('candidate after backup restoration', candidate, 'candidate', 2, '8M', False)
    startup_checks = startup_controls(candidate, inventories['candidate'], root)
    for name, package in (('candidate', candidate), ('previous', previous)):
        fixture.check(package_inventory(package, selector) == inventories[name], 'input package was modified')
    result = {'mode': 'historical-package-rollback' if history else 'same-package-reinstall',
              'selector': selector, 'checks': fixture.checks + startup_checks, 'phases': phases,
              'startup_failure_cases': 7,
              'valid_legacy_startup': True,
              'packages': {name: {'binary_sha256': values[binary],
                                  'sqlite_module_sha256': values['bin/' + module_name('vhs_sqlite')]}
                           for name, values in inventories.items()}}
    print('RESULT: ' + json.dumps(result, sort_keys=True), flush=True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('package', type=Path)
    parser.add_argument('--previous-package', type=Path)
    parser.add_argument('--selector', required=True, choices=('epoll', 'iouring', 'iocp'))
    args = parser.parse_args()
    if (args.selector == 'iocp') != (os.name == 'nt'):
        parser.error('package selector must match the local operating system')
    candidate = args.package.resolve(strict=True)
    previous = args.previous_package.resolve(strict=True) if args.previous_package else candidate
    with tempfile.TemporaryDirectory(prefix='kangle-installed-acceptance-') as directory:
        run(candidate, previous, args.selector, Path(directory))


if __name__ == '__main__':
    main()
