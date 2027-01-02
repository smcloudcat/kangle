"""Exercise exclusive staging independently of configuration serialization."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from config_security_fixture import assert_security, named_acl, private_acl, snapshot

if sys.flags.optimize:
    raise SystemExit('file security regression requires Python assertions')


def run(binary, root):
    source, temporary = root / 'config.xml', root / 'config.xml.tmp'

    def stage(success=True, program=binary, **kwargs):
        status = subprocess.run([program, str(source), str(temporary), 'updated'],
                                timeout=10, **kwargs).returncode
        assert status == (0 if success else 1), 'unexpected stage result: %d' % status

    stage()
    assert temporary.read_bytes() == b'updated'
    if os.name == 'nt':
        assert 'D:P' in snapshot(temporary) and ';;;WD)' not in snapshot(temporary)
    else:
        assert snapshot(temporary)[0] == 0o600
    temporary.unlink()
    source.write_bytes(b'original')
    cases = ('protected', 'inherited') if os.name == 'nt' else ('0600', '0640')
    if sys.platform.startswith('linux'):
        cases += ('acl',)
    for case in cases:
        if os.name == 'nt':
            private_acl(source, protected=case == 'protected')
        else:
            source.chmod(int(case, 8) if case != 'acl' else 0o640)
            groups = os.getgroups()
            if groups:
                os.chown(source, -1, groups[0])
            if case == 'acl':
                named_acl(source)
        expected = snapshot(source)
        stage()
        assert_security((source, temporary), (expected, expected))
        assert source.read_bytes() == b'original' and temporary.read_bytes() == b'updated'
        temporary.unlink()
    print('PASS: exclusive new private files, exact mode/owner/group/ACL on staged files')

    temporary.write_bytes(b'existing temporary file')
    stage(False)
    assert temporary.read_bytes() == b'existing temporary file'
    temporary.unlink()
    temporary.mkdir()
    stage(False)
    temporary.rmdir()
    if os.name != 'nt':
        victim = root / 'victim'
        victim.write_bytes(b'victim')
        for kind in ('symbolic', 'hard'):
            if kind == 'symbolic':
                temporary.symlink_to(victim)
            else:
                os.link(victim, temporary)
            stage(False)
            assert victim.read_bytes() == b'victim' and source.read_bytes() == b'original'
            temporary.unlink()
        source.unlink()
        source.symlink_to(victim)
        stage(False)
        source.unlink()
        source.symlink_to(root / 'missing')
        stage(False)
        source.unlink()
        source.mkdir()
        stage(False)
        source.rmdir()
        os.mkfifo(source)
        stage(False)
        source.unlink()
        assert not temporary.exists()
    if sys.platform.startswith('linux'):
        named_acl(root, default=True)
        stage()
        assert snapshot(temporary)[0] == 0o600 and snapshot(temporary)[3] is None
        temporary.unlink()
        source.write_bytes(b'original')
        os.removexattr(root, 'system.posix_acl_default')
        os.removexattr(source, 'system.posix_acl_access')
        source.chmod(0o640)
        # The new inode must not retain permissions inherited from its directory.
        named_acl(root, default=True)
        stage()
        assert_security((source, temporary), (snapshot(source), snapshot(source)))
        temporary.unlink()
        os.removexattr(root, 'system.posix_acl_default')

        if os.geteuid() == 0:
            os.chown(source, 65534, 65534)
            named_acl(source)
            stage()
            assert_security((source, temporary), (snapshot(source), snapshot(source)))
            temporary.unlink()
            # A writer allowed to replace a file but unable to retain ownership
            # must fail without publishing a differently owned replacement.
            os.chown(source, 0, 0)
            source.chmod(0o644)
            root.chmod(0o777)
            program = root / 'security-fixture'
            shutil.copyfile(binary, program)
            program.chmod(0o755)
            expected = snapshot(source)

            def unprivileged():
                os.setgroups([])
                os.setgid(65534)
                os.setuid(65534)

            stage(False, program=str(program), preexec_fn=unprivileged)
            assert not temporary.exists() and source.read_bytes() == b'original'
            assert_security((source,), (expected,))
            root.chmod(0o700)
            print('PASS: different owner/group retained; unauthorized ownership changes fail closed')
    print('PASS: occupied names, links, inherited default ACL and non-regular sources are handled safely')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory(prefix='kangle-file-security-') as tmp:
        run(str(Path(sys.argv[1]).resolve(strict=True)), Path(tmp))
