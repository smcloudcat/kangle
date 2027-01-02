"""Collect direct native version evidence and build-input hashes, not a full SBOM."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile


VENDOR_FILES = {'sqlite3.c', 'sqlite3.h', 'sqlite3ext.h', 'shell.c'}
PROVIDERS = {'bundled', 'system', 'windows-sdk'}


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def sqlite_definitions(path):
    source = Path(path).read_text(encoding='utf-8')
    result = {}
    for name in ('SQLITE_VERSION', 'SQLITE_SOURCE_ID'):
        match = re.search(r'^#define\s+' + name + r'\s+"([^"]+)"', source, re.MULTILINE)
        if not match:
            raise ValueError('missing ' + name + ' in ' + str(path))
        result[name] = match.group(1)
    return result


def validate_vendor(directory):
    directory = Path(directory)
    record = json.loads((directory / 'PROVENANCE.json').read_text(encoding='utf-8'))
    if set(record.get('files', {})) != VENDOR_FILES:
        raise ValueError('SQLite provenance must cover all four upstream files')
    for name, expected in record['files'].items():
        if not isinstance(expected, str) or not re.fullmatch('[0-9a-f]{64}', expected):
            raise ValueError('invalid vendor hash: ' + name)
        if sha256(directory / name) != expected:
            raise ValueError('SQLite vendor hash mismatch: ' + name)
    for name in ('sqlite3.c', 'sqlite3.h'):
        definitions = sqlite_definitions(directory / name)
        if (definitions['SQLITE_VERSION'] != record['version'] or
                definitions['SQLITE_SOURCE_ID'] != record['source_id']):
            raise ValueError('SQLite provenance identity mismatch: ' + name)
    return record


def validate_runtime(runtime):
    if not isinstance(runtime, dict) or runtime.get('schema_version') != 1:
        raise ValueError('unsupported runtime dependency schema')
    for section in ('program', 'build'):
        if not isinstance(runtime.get(section), dict):
            raise ValueError('missing runtime section: ' + section)
    if runtime['build'].get('configured_selector') not in {'iocp', 'epoll', 'iouring', 'kqueue'}:
        raise ValueError('missing configured selector')
    components = runtime.get('components')
    if not isinstance(components, list):
        raise ValueError('missing runtime components')
    indexed = {}
    for component in components:
        if not isinstance(component, dict) or not isinstance(component.get('name'), str):
            raise ValueError('invalid runtime component')
        name = component['name']
        if not name or name in indexed:
            raise ValueError('empty or duplicate runtime component: ' + name)
        indexed[name] = component
    if not {'sqlite', 'zlib'} <= indexed.keys():
        raise ValueError('required native components missing')
    sqlite = indexed['sqlite']
    if sqlite.get('provider') not in PROVIDERS:
        raise ValueError('unknown SQLite provider')
    for key in ('header_version', 'runtime_version', 'header_source_id', 'runtime_source_id'):
        if not isinstance(sqlite.get(key), str) or not sqlite[key]:
            raise ValueError('missing SQLite ' + key)
    if sqlite['header_version'] != sqlite['runtime_version']:
        raise ValueError('SQLite header/runtime version mismatch')
    if sqlite['provider'] == 'bundled' and sqlite['header_source_id'] != sqlite['runtime_source_id']:
        raise ValueError('bundled SQLite source-id mismatch')
    return indexed


def read_runtime(binary):
    # An empty working directory also detects accidental service-root creation.
    with tempfile.TemporaryDirectory(prefix='kangle-native-probe-') as tmp:
        result = subprocess.run([str(binary), '--dependencies'], cwd=tmp,
                                check=True, capture_output=True, text=True,
                                encoding='utf-8', timeout=10)
        if result.stderr.strip() or any(Path(tmp).iterdir()):
            raise ValueError('dependency probe produced stderr or service files')
    runtime = json.loads(result.stdout)
    validate_runtime(runtime)
    return runtime


def artifact(path):
    path = Path(path).resolve(strict=True)
    if not path.is_file() or path.stat().st_size == 0:
        raise ValueError('missing or empty dependency artifact: ' + str(path))
    return {'path': str(path), 'size': path.stat().st_size, 'sha256': sha256(path)}


def distribution_package(path):
    """Record local Debian package revisions, without assessing patch status."""
    query = shutil.which('dpkg-query')
    if not query:
        return {'status': 'not-collected', 'reason': 'dpkg-query unavailable'}
    records = {}
    for candidate in dict.fromkeys((str(Path(path).resolve()), str(path))):
        owner = subprocess.run([query, '-S', candidate], capture_output=True,
                               text=True, timeout=10)
        if owner.returncode:
            continue
        packages = {line.partition(': ')[0] for line in owner.stdout.splitlines() if ': ' in line}
        for package in sorted(packages):
            result = subprocess.run([query, '-W', '-f=${binary:Package}\t${Version}\t${Architecture}\n',
                                     package], capture_output=True, text=True, timeout=10)
            if result.returncode == 0:
                for line in result.stdout.splitlines():
                    fields = line.split('\t')
                    if len(fields) == 3:
                        key = tuple(fields)
                        if key not in records:
                            records[key] = dict(zip(('name', 'version', 'architecture'), fields))
                            records[key]['owned_paths'] = []
                        records[key]['owned_paths'].append(candidate)
    if records:
        return {'status': 'collected', 'packages': [records[key] for key in sorted(records)],
                'patch_status': 'not-assessed'}
    return {'status': 'not-collected', 'reason': 'no dpkg owner found'}


def collect(binary, metadata_path):
    binary = Path(binary).resolve(strict=True)
    metadata = json.loads(Path(metadata_path).read_text(encoding='utf-8'))
    if metadata.get('schema_version') != 1:
        raise ValueError('unsupported build dependency schema')
    if Path(metadata['binary']).resolve(strict=True) != binary:
        raise ValueError('binary does not match the configured build')
    sqlite_build = metadata['sqlite']
    if sqlite_build['provider'] not in PROVIDERS:
        raise ValueError('unknown build SQLite provider')
    source = Path(metadata['source_directory']).resolve(strict=True)
    vendor = validate_vendor(source / 'third_party/sqlite')
    paths = {'binary': binary, 'sqlite_header': sqlite_build['header'],
             'sqlite_build_library': sqlite_build['library']}
    if metadata.get('vhs_sqlite_module'):
        paths['vhs_sqlite_module'] = metadata['vhs_sqlite_module']
    before = {name: artifact(path) for name, path in paths.items()}
    runtime = read_runtime(binary)
    sqlite = validate_runtime(runtime)['sqlite']
    if sqlite['provider'] != sqlite_build['provider']:
        raise ValueError('SQLite provider does not match the configured build')
    definitions = sqlite_definitions(sqlite_build['header'])
    if (definitions['SQLITE_VERSION'] != sqlite['header_version'] or
            definitions['SQLITE_SOURCE_ID'] != sqlite['header_source_id']):
        raise ValueError('SQLite header changed since the binary was compiled')
    if sqlite['provider'] == 'bundled' and (sqlite['runtime_version'] != vendor['version'] or
                                          sqlite['runtime_source_id'] != vendor['source_id']):
        raise ValueError('bundled runtime does not match vendored SQLite')
    after = {name: artifact(path) for name, path in paths.items()}
    if before != after:
        raise ValueError('native artifacts changed during inventory collection')
    package = (distribution_package(sqlite_build['library']) if sqlite['provider'] == 'system'
               else {'status': 'not-applicable'})
    return {
        'schema_version': 1,
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'scope': 'partial-direct-native-dependencies',
        'limitations': [
            'Not a full native SBOM, vulnerability scan, or signed build attestation.',
            'Library paths and hashes are current build inputs, not runtime loader path evidence.',
            'The vhs_sqlite module hash is recorded; its runtime dependencies are not probed separately.',
            'Distribution revisions are recorded without determining security patch applicability.',
        ],
        'runtime': runtime,
        'build_metadata': metadata,
        'artifacts': after,
        'sqlite_vendor': vendor,
        'sqlite_source_ids_match': sqlite['header_source_id'] == sqlite['runtime_source_id'],
        'sqlite_distribution': package,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', required=True, type=Path)
    parser.add_argument('--build-metadata', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    inventory = collect(args.binary, args.build_metadata)
    inputs = {Path(value['path']).resolve() for value in inventory['artifacts'].values()}
    inputs.add(args.build_metadata.resolve())
    try:
        args.output.resolve().relative_to(args.build_metadata.resolve().parent)
    except ValueError:
        raise ValueError('inventory output must be inside the selected build directory')
    if args.output.resolve() in inputs or (args.output.exists() and
                                          any(args.output.samefile(path) for path in inputs)):
        raise ValueError('inventory output must not overwrite dependency inputs')
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(inventory, ensure_ascii=True, indent=2) + '\n', encoding='utf-8')
    print('PASS: native dependency inventory: ' + str(args.output))


if __name__ == '__main__':
    main()
