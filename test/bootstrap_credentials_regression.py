#!/usr/bin/env python3
"""Compile and exercise the real, dependency-free first-install helper."""
import argparse
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[1]

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--helper', type=pathlib.Path,
                        help='exercise an already compiled helper (for sanitizer builds)')
    args = parser.parse_args()
    if sys.flags.optimize:
        parser.error('Python optimization disables regression assertions; do not use -O or PYTHONOPTIMIZE')
    with tempfile.TemporaryDirectory(prefix='kangle-bootstrap-') as directory:
        base = pathlib.Path(directory)
        exe = args.helper.resolve() if args.helper else base / ('helper.exe' if os.name == 'nt' else 'helper')
        if not args.helper:
            command = ['g++', '-std=c++11', '-Wall', '-Wextra', '-Werror',
                       str(ROOT / 'test/bootstrap_credentials_helper.cpp'), '-o', str(exe)]
            if os.name == 'nt':
                command += ['-ladvapi32']
            subprocess.run(command, check=True, timeout=120)
        sample = base / 'config-default.xml'
        sample.write_bytes((ROOT / 'etc/config-default.xml').read_bytes())
        config = base / 'config.xml'
        def run(success=True, fail=False):
            result = subprocess.run([str(exe), str(config), str(sample), 'fail' if fail else 'ok'],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
            assert (result.returncode == 0) == success, result
            assert not result.stdout and not result.stderr, 'credential helper leaked output'
        run(success=False, fail=True)
        assert not config.exists()
        run()
        initial = config.read_bytes()
        match = re.search(rb"password='([0-9a-f]{64})'", initial)
        assert match, initial
        assert b'__KANGLE_INITIALIZE_ADMIN_PASSWORD__' not in initial
        pending = pathlib.Path(str(config) + '.bootstrap-pending')
        assert pending.is_file(), 'first install must record the rotation reminder'
        assert pending.read_bytes() == match.group(1), 'reminder must hold the generated password'
        if os.name != 'nt':
            assert config.stat().st_mode & 0o777 == 0o600
            assert pending.stat().st_mode & 0o777 == 0o600
        else:
            # Protected DACL must not grant inherited Everyone/Users access.
            acl = subprocess.check_output(['icacls', str(config)], timeout=15).decode('mbcs')
            assert '(I)' not in acl and 'S-1-1-0' not in acl, acl
            pending_acl = subprocess.check_output(['icacls', str(pending)], timeout=15).decode('mbcs')
            assert '(I)' not in pending_acl and 'S-1-1-0' not in pending_acl, pending_acl
        run(fail=True)  # explicit credentials never touch the RNG/reset path
        assert config.read_bytes() == initial
        assert pending.read_bytes() == match.group(1)
        config.unlink()
        run()
        assert config.read_bytes() != initial, 'installations reused credentials'
        second = re.search(rb"password='([0-9a-f]{64})'", config.read_bytes())
        assert second and second.group(1) != match.group(1), 'reminder not replaced'
        assert pending.read_bytes() == second.group(1), 'reminder must track the new credential'
        config.write_bytes(b"<config><admin user='old' password='kangle'/></config>")
        old = config.read_bytes()
        run(fail=True)
        assert config.read_bytes() == old
        assert pending.read_bytes() == second.group(1), 'explicit config must not rewrite the reminder'
        config.unlink()
        shutil.copyfile(sample, config)  # documented manual-copy installation
        marker_copy = config.read_bytes()
        run(success=False, fail=True)
        assert config.read_bytes() == marker_copy
        blocked_tmp = pathlib.Path(str(config) + '.bootstrap.lock')
        blocked_tmp.write_text('must not overwrite')
        run(success=False)
        assert blocked_tmp.read_text() == 'must not overwrite'
        assert config.read_bytes() == marker_copy
        blocked_tmp.unlink()
        run()
        assert re.search(rb"password='[0-9a-f]{64}'", config.read_bytes())
        if os.name != 'nt':
            assert config.stat().st_mode & 0o777 == 0o600
        config.unlink()
        sample.write_text("<config><admin password='kangle'/></config>")
        run(success=False)  # obsolete bundled sample never enables known credentials
        assert not config.exists()
        config.mkdir()
        run(success=False)
        config.rmdir()
        # With the server's encoder the config holds only the derived form; the
        # plaintext lives in the sidecar for the installing account. The sidecar
        # keeps both, because line 1 is what the rotation reminder compares.
        sample.write_bytes((ROOT / 'etc/config-default.xml').read_bytes())
        result = subprocess.run([str(exe), str(config), str(sample), 'ok', 'hashed'],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
        assert result.returncode == 0, result
        assert not result.stdout and not result.stderr, 'credential helper leaked output'
        encoded = config.read_bytes()
        reminder = pending.read_bytes()
        assert reminder.count(b'\n') == 1, reminder
        stored_value, plaintext = reminder.split(b'\n')
        assert re.match(rb'^sha256\$a{32}\$b{64}$', stored_value), stored_value
        assert re.match(rb'^[0-9a-f]{64}$', plaintext), plaintext
        assert b"password='" + stored_value + b"'" in encoded, encoded
        assert plaintext not in encoded, 'the config file must not hold the plaintext'
        assert b'__KANGLE_INITIALIZE_ADMIN_PASSWORD__' not in encoded
        if os.name != 'nt':
            assert config.stat().st_mode & 0o777 == 0o600
            assert pending.stat().st_mode & 0o777 == 0o600
        print('bootstrap credentials regression: PASS')

if __name__ == '__main__':
    main()
