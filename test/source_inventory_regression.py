"""Exercise source provenance against real, disposable Git repositories."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
import source_inventory as inventory


class SourceInventory(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='kangle-source-inventory-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.repository('source')

    def git(self, root, *args):
        return subprocess.check_output(['git', '-C', str(root)] + list(args), stderr=subprocess.PIPE)

    def repository(self, name):
        root = self.root / name
        root.mkdir()
        self.git(root, 'init', '-q')
        self.git(root, 'config', 'user.name', 'Release Fixture')
        self.git(root, 'config', 'user.email', 'fixture@invalid.example')
        (root / 'tracked.txt').write_text('original\n', encoding='utf-8')
        self.git(root, 'add', 'tracked.txt')
        self.git(root, 'commit', '-qm', 'fixture')
        return root

    def test_clean_revision_and_worktree_root(self):
        record = inventory.collect(self.source)
        inventory.require_clean(record)
        self.assertEqual(record['revision'], self.git(self.source, 'rev-parse', 'HEAD').decode().strip())
        with self.assertRaises(ValueError):
            inventory.collect(self.source / '.git')

    def test_dirty_tracked_and_staged_sources_fail_closed(self):
        for staged in (False, True):
            with self.subTest(staged=staged):
                (self.source / 'tracked.txt').write_text('changed\n', encoding='utf-8')
                if staged:
                    self.git(self.source, 'add', 'tracked.txt')
                record = inventory.collect(self.source)
                self.assertNotEqual(record['working_diff_sha256'], hashlib.sha256(b'').hexdigest())
                with self.assertRaises(ValueError):
                    inventory.require_clean(record)

    def test_untracked_inputs_are_hashed_and_block_release(self):
        (self.source / 'candidate.cpp').write_bytes(b'candidate')
        record = inventory.collect(self.source)
        self.assertEqual(record['untracked'], [{'path': 'candidate.cpp',
                                               'sha256': hashlib.sha256(b'candidate').hexdigest()}])
        with self.assertRaises(ValueError):
            inventory.require_clean(record)

    def module(self):
        child = self.repository('child')
        self.git(self.source, '-c', 'protocol.file.allow=always', 'submodule', 'add', '-q', str(child), 'protocol')
        self.git(self.source, 'commit', '-qam', 'add fixture module')
        module = self.source / 'protocol'
        self.git(module, 'config', 'user.name', 'Release Fixture')
        self.git(module, 'config', 'user.email', 'fixture@invalid.example')
        return module

    def test_recursive_module_must_be_clean_and_match_gitlink(self):
        child = self.module()
        inventory.require_clean(inventory.collect(self.source))
        self.git(self.source, 'config', 'submodule.protocol.ignore', 'all')
        (child / 'tracked.txt').write_bytes(b'dirty child')
        self.assertEqual(self.git(self.source, 'status', '--porcelain'), b'')
        record = inventory.collect(self.source)
        self.assertEqual(record['submodules'][0]['state'], 'matched')
        with self.assertRaises(ValueError):
            inventory.require_clean(record)
        self.git(child, 'add', 'tracked.txt')
        self.git(child, 'commit', '-qm', 'new fixture revision')
        record = inventory.collect(self.source)
        self.assertEqual(record['submodules'][0]['state'], 'mismatched')
        with self.assertRaises(ValueError):
            inventory.require_clean(record)

    def test_nested_module_cannot_hide_behind_clean_parents(self):
        child = self.module()
        grandchild = self.repository('grandchild')
        self.git(child, '-c', 'protocol.file.allow=always', 'submodule', 'add', '-q', str(grandchild), 'nested')
        self.git(child, 'commit', '-qam', 'add nested fixture module')
        self.git(self.source, 'add', 'protocol')
        self.git(self.source, 'commit', '-qm', 'update fixture module')
        inventory.require_clean(inventory.collect(self.source))
        self.git(self.source, 'config', 'submodule.protocol.ignore', 'all')
        self.git(child, 'config', 'submodule.nested.ignore', 'all')
        (child / 'nested/tracked.txt').write_bytes(b'dirty nested input')
        self.assertEqual(self.git(self.source, 'status', '--porcelain'), b'')
        self.assertEqual(self.git(child, 'status', '--porcelain'), b'')
        record = inventory.collect(self.source)
        nested = record['submodules'][0]['source']['submodules'][0]
        self.assertEqual(nested['state'], 'matched')
        self.assertFalse(nested['source']['clean'])
        with self.assertRaises(ValueError):
            inventory.require_clean(record)

    def test_uninitialized_module_is_not_a_clean_recursive_checkout(self):
        revision = self.git(self.source, 'rev-parse', 'HEAD').decode().strip()
        self.git(self.source, 'update-index', '--add', '--cacheinfo', '160000,%s,missing-module' % revision)
        self.git(self.source, 'commit', '-qm', 'fixture missing module')
        record = inventory.collect(self.source)
        self.assertEqual(record['submodules'][0]['state'], 'uninitialized')
        with self.assertRaises(ValueError):
            inventory.require_clean(record)

    def test_cli_keeps_failed_evidence_and_protects_source_files(self):
        (self.source / 'untracked.cpp').write_bytes(b'candidate')
        output = self.root / 'source.json'
        command = [sys.executable, '-B', str(ROOT / 'tools/source_inventory.py'),
                   '--source', str(self.source), '--output', str(output), '--require-clean']
        result = subprocess.run(command, capture_output=True, text=True, timeout=20)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(output.is_file())
        command[command.index(str(output))] = str(self.source / 'tracked.txt')
        result = subprocess.run(command, capture_output=True, text=True, timeout=20)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.source / 'tracked.txt').read_text(encoding='utf-8'), 'original\n')

    def test_clean_cli_can_write_and_refresh_ignored_build_evidence(self):
        (self.source / '.gitignore').write_text('/build/\n', encoding='utf-8')
        self.git(self.source, 'add', '.gitignore')
        self.git(self.source, 'commit', '-qm', 'fixture build output')
        output = self.source / 'build/Testing/source.json'
        command = [sys.executable, '-B', str(ROOT / 'tools/source_inventory.py'),
                   '--source', str(self.source), '--output', str(output), '--require-clean']
        for _ in range(2):
            result = subprocess.run(command, capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            record = json.loads(output.read_text(encoding='utf-8'))
            self.assertTrue(record['source']['clean'])
            self.assertEqual(self.git(self.source, 'status', '--porcelain'), b'')

    def test_ignored_shadow_header_blocks_release(self):
        (self.source / 'include').mkdir()
        (self.source / 'include/global.h.in').write_bytes(b'template')
        (self.source / '.gitignore').write_text('/include/global.h\n', encoding='utf-8')
        self.git(self.source, 'add', '.')
        self.git(self.source, 'commit', '-qm', 'fixture template')
        inventory.require_clean(inventory.collect(self.source))
        (self.source / 'include/global.h').write_bytes(b'wrong platform')
        self.assertEqual(self.git(self.source, 'status', '--porcelain'), b'')
        record = inventory.collect(self.source)
        self.assertEqual(record['shadow_headers'], ['include/global.h'])
        with self.assertRaises(ValueError):
            inventory.require_clean(record)

    def test_output_hardlink_cannot_overwrite_source(self):
        output = self.root / 'hardlink.json'
        os.link(str(self.source / 'tracked.txt'), str(output))
        result = subprocess.run([sys.executable, '-B', str(ROOT / 'tools/source_inventory.py'),
                                 '--source', str(self.source), '--output', str(output)],
                                capture_output=True, text=True, timeout=20)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('must not be a link', result.stderr)
        self.assertEqual((self.source / 'tracked.txt').read_text(encoding='utf-8'), 'original\n')


if __name__ == '__main__':
    unittest.main(verbosity=2)
