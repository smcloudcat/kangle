#!/usr/bin/env python3
"""Record Git revisions and reject incomplete/dirty recursive release sources."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess


def git(root, *args):
    return subprocess.check_output(['git', '-C', str(root)] + list(args), stderr=subprocess.PIPE)


def collect(root):
    root = Path(root).resolve(strict=True)
    try:
        actual = Path(git(root, 'rev-parse', '--show-toplevel').decode('utf-8').strip()).resolve()
    except subprocess.CalledProcessError as error:
        raise ValueError('source is not a Git worktree: ' + str(root)) from error
    if actual != root:
        raise ValueError('source must be the root of its own Git worktree: ' + str(root))
    head = git(root, 'rev-parse', 'HEAD').decode('ascii').strip()
    status = git(root, 'status', '--porcelain=v1', '-z', '--untracked-files=all')
    diff = git(root, 'diff', '--binary', '--no-ext-diff', '--no-textconv', 'HEAD', '--')
    record = {
        'revision': head,
        'clean': not status,
        'working_diff_sha256': hashlib.sha256(diff).hexdigest(),
        'status': [entry.decode('utf-8', errors='replace') for entry in status.split(b'\0') if entry],
        'untracked': [],
        'shadow_headers': [],
        'submodules': [],
    }
    for name in ('include/global.h', 'include/khttp.h', 'include/kasync_config.h'):
        path = root / name
        if path.exists() and path.with_name(path.name + '.in').is_file():
            record['shadow_headers'].append(name)
            record['clean'] = False
    for name in git(root, 'ls-files', '--others', '--exclude-standard', '-z').split(b'\0'):
        if not name:
            continue
        path = root / name.decode('utf-8')
        content = os.readlink(str(path)).encode('utf-8') if path.is_symlink() else path.read_bytes()
        record['untracked'].append({'path': name.decode('utf-8'),
                                    'sha256': hashlib.sha256(content).hexdigest()})
    for entry in git(root, 'ls-files', '--stage', '-z').split(b'\0'):
        if not entry:
            continue
        metadata, name = entry.split(b'\t', 1)
        mode, expected, stage = metadata.split()
        if mode != b'160000':
            continue
        path = name.decode('utf-8')
        module = {'path': path, 'expected_revision': expected.decode('ascii'), 'state': 'uninitialized'}
        try:
            module['source'] = collect(root / path)
        except (FileNotFoundError, ValueError, subprocess.CalledProcessError):
            record['clean'] = False
        else:
            source = module['source']
            module['state'] = 'matched' if source['revision'] == module['expected_revision'] else 'mismatched'
            if module['state'] != 'matched' or not source['clean'] or stage != b'0':
                record['clean'] = False
        record['submodules'].append(module)
    return record


def require_clean(record):
    if not record['clean']:
        raise ValueError('release source must be clean, with every recursive submodule initialized at its gitlink')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--require-clean', action='store_true')
    args = parser.parse_args()
    source = args.source.resolve(strict=True)
    if args.output.is_symlink() or (args.output.exists() and
                                   (not args.output.is_file() or args.output.stat().st_nlink > 1)):
        raise ValueError('inventory output must not be a link or non-regular file')
    output = args.output.resolve()
    try:
        relative = output.relative_to(source).as_posix()
    except ValueError:
        pass
    else:
        # Only ignored build/output paths may be written inside the source tree.
        ignored = subprocess.run(['git', '-C', str(source), 'check-ignore', '-q', '--', relative]).returncode
        if ignored != 0:
            raise ValueError('inventory output inside the source tree must be Git-ignored')
    record = collect(source)
    payload = {'schema_version': 1, 'scope': 'git-source-revisions-not-a-build-attestation', 'source': record}
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, ensure_ascii=True, indent=2) + '\n', encoding='utf-8')
    if args.require_clean:
        require_clean(record)
    print('PASS: source revisions recorded (clean=%s): %s' % (record['clean'], output))


if __name__ == '__main__':
    main()
