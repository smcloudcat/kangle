"""Exercise direct native inventory contracts and the actual side-effect-free CLI."""
import argparse
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
import native_dependency_inventory as inventory

ARGS = None


def example_runtime():
    return {
        'schema_version': 1, 'program': {'name': 'fixture', 'version': '1'},
        'build': {'configured_selector': 'epoll'},
        'components': [
            {'name': 'sqlite', 'provider': 'bundled', 'header_version': '1.2.3',
             'runtime_version': '1.2.3', 'header_source_id': 'fixture',
             'runtime_source_id': 'fixture'},
            {'name': 'zlib', 'runtime_version': '1'},
        ],
    }


class NativeInventory(unittest.TestCase):
    def test_actual_vendor(self):
        record = inventory.validate_vendor(ROOT / 'third_party/sqlite')
        self.assertEqual(record['version'], '3.55.0')
        self.assertEqual(record['version_number'], 3055000)

    def test_runtime_validation_and_negative_controls(self):
        inventory.validate_runtime(example_runtime())
        mutations = ('schema', 'missing_components', 'duplicate', 'provider', 'version',
                     'source_id', 'missing_version', 'missing_selector', 'missing_zlib', 'bad_component')
        for mutation in mutations:
            with self.subTest(mutation=mutation):
                runtime = example_runtime()
                sqlite = runtime['components'][0]
                if mutation == 'schema':
                    runtime['schema_version'] = 2
                elif mutation == 'missing_components':
                    del runtime['components']
                elif mutation == 'duplicate':
                    runtime['components'].append(deepcopy(sqlite))
                elif mutation == 'provider':
                    sqlite['provider'] = 'guess'
                elif mutation == 'version':
                    sqlite['runtime_version'] = '0.0.0'
                elif mutation == 'source_id':
                    sqlite['runtime_source_id'] = 'old binary'
                elif mutation == 'missing_version':
                    sqlite['runtime_version'] = ''
                elif mutation == 'missing_selector':
                    runtime['build']['configured_selector'] = ''
                elif mutation == 'missing_zlib':
                    runtime['components'].pop()
                else:
                    runtime['components'].append('not an object')
                with self.assertRaises(ValueError):
                    inventory.validate_runtime(runtime)

    def test_distribution_source_id_difference_is_recordable(self):
        runtime = example_runtime()
        runtime['components'][0].update(provider='system', runtime_source_id='distribution patch')
        inventory.validate_runtime(runtime)

    def test_distribution_revisions_are_not_a_patch_verdict(self):
        def query(command, **unused):
            if command[1] == '-S':
                return SimpleNamespace(returncode=0, stdout='libsqlite3-0:amd64: /library\nlibsqlite3-dev:amd64: /library\n')
            package = command[-1]
            return SimpleNamespace(returncode=0, stdout=package + '\t3.45.1-distribution-revision\tamd64\n')

        with patch.object(inventory.shutil, 'which', return_value='/dpkg-query'):
            with patch.object(inventory.subprocess, 'run', side_effect=query):
                result = inventory.distribution_package('/library')
        self.assertEqual(result['patch_status'], 'not-assessed')
        self.assertEqual({item['name'] for item in result['packages']},
                         {'libsqlite3-0:amd64', 'libsqlite3-dev:amd64'})
        with patch.object(inventory.shutil, 'which', return_value=None):
            self.assertEqual(inventory.distribution_package('/library')['status'], 'not-collected')

    def test_vendor_negative_controls(self):
        with tempfile.TemporaryDirectory(prefix='kangle-vendor-negative-') as tmp:
            directory = Path(tmp)
            header = '#define SQLITE_VERSION "1.2.3"\n#define SQLITE_SOURCE_ID "fixture"\n'
            for name in inventory.VENDOR_FILES:
                (directory / name).write_text(header, encoding='utf-8')
            record = {'version': '1.2.3', 'source_id': 'fixture',
                      'files': {name: inventory.sha256(directory / name) for name in inventory.VENDOR_FILES}}
            provenance = directory / 'PROVENANCE.json'
            provenance.write_text(json.dumps(record), encoding='utf-8')
            inventory.validate_vendor(directory)
            for mutation in ('hash', 'missing_file', 'version', 'source_id', 'invalid_hash'):
                with self.subTest(mutation=mutation):
                    altered = deepcopy(record)
                    if mutation == 'hash':
                        altered['files']['sqlite3.c'] = '0' * 64
                    elif mutation == 'missing_file':
                        del altered['files']['shell.c']
                    elif mutation == 'invalid_hash':
                        altered['files']['shell.c'] = '../escape'
                    else:
                        altered[mutation] = 'wrong'
                    provenance.write_text(json.dumps(altered), encoding='utf-8')
                    with self.assertRaises(ValueError):
                        inventory.validate_vendor(directory)

    def test_actual_binary_and_artifact_hashes(self):
        report = inventory.collect(ARGS.binary, ARGS.metadata)
        self.assertEqual(report['scope'], 'partial-direct-native-dependencies')
        self.assertTrue(report['limitations'])
        self.assertEqual(report['artifacts']['binary']['sha256'], inventory.sha256(ARGS.binary))
        self.assertIn('sqlite_build_library', report['artifacts'])
        self.assertTrue(report['runtime']['program']['version'])
        self.assertEqual(report['sqlite_distribution'].get('patch_status', 'not-assessed'), 'not-assessed')

    def test_build_runtime_negative_controls(self):
        baseline = json.loads(ARGS.metadata.read_text(encoding='utf-8'))
        runtime = inventory.read_runtime(ARGS.binary)
        for mutation in ('wrong_binary', 'wrong_provider', 'stale_header', 'stale_runtime', 'missing_library'):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory(prefix='kangle-build-negative-') as tmp:
                metadata = deepcopy(baseline)
                altered = deepcopy(runtime)
                if mutation == 'wrong_binary':
                    metadata['binary'] = str(ARGS.metadata)
                elif mutation == 'wrong_provider':
                    metadata['sqlite']['provider'] = ('system' if metadata['sqlite']['provider'] == 'bundled'
                                                      else 'bundled')
                elif mutation == 'stale_header':
                    altered['components'][0]['header_source_id'] = 'old header'
                elif mutation == 'stale_runtime':
                    altered['components'][0]['runtime_version'] = '0.0.0'
                else:
                    metadata['sqlite']['library'] = str(Path(tmp) / 'missing-library')
                path = Path(tmp) / 'metadata.json'
                path.write_text(json.dumps(metadata), encoding='utf-8')
                with patch.object(inventory, 'read_runtime', return_value=altered):
                    with self.assertRaises((ValueError, FileNotFoundError)):
                        inventory.collect(ARGS.binary, path)

    def test_changed_artifact_is_rejected(self):
        original = inventory.artifact
        count = 0

        def changed(path):
            nonlocal count
            result = original(path)
            count += 1
            if count > 4:
                result['sha256'] = hashlib.sha256(b'changed').hexdigest()
            return result

        with patch.object(inventory, 'artifact', side_effect=changed):
            with self.assertRaisesRegex(ValueError, 'changed during'):
                inventory.collect(ARGS.binary, ARGS.metadata)

    def test_inventory_output_cannot_overwrite_inputs(self):
        with tempfile.TemporaryDirectory(prefix='kangle-inventory-output-') as tmp:
            root = Path(tmp)
            build = root / 'build'
            build.mkdir()
            binary = build / 'server'
            binary.write_bytes(b'original binary')
            metadata = build / 'native-build.json'
            metadata.write_bytes(b'original metadata')
            alias = build / 'hardlink-to-server'
            os.link(str(binary), str(alias))
            report = {'artifacts': {'binary': {'path': str(binary)}}}

            def run(output):
                command = ['native-inventory', '--binary', str(binary), '--build-metadata',
                           str(metadata), '--output', str(output)]
                with patch.object(inventory, 'collect', return_value=report), \
                        patch.object(sys, 'argv', command), patch('builtins.print'):
                    inventory.main()

            for output in (binary, metadata, alias, root / 'outside-build.json'):
                with self.subTest(output=output), self.assertRaises(ValueError):
                    run(output)
            self.assertEqual(binary.read_bytes(), b'original binary')
            self.assertEqual(metadata.read_bytes(), b'original metadata')
            output = build / 'Testing' / 'inventory.json'
            run(output)
            run(output)
            self.assertEqual(json.loads(output.read_text(encoding='utf-8')), report)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('binary', type=lambda value: Path(value).resolve(strict=True))
    parser.add_argument('metadata', type=lambda value: Path(value).resolve(strict=True))
    ARGS, remaining = parser.parse_known_args()
    unittest.main(argv=[sys.argv[0]] + remaining, verbosity=2)
