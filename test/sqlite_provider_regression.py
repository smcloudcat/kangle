"""Configure real SQLite provider choices; build and round-trip a bundled database."""
import argparse
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]

PROBE = r'''
#include <stdio.h>
#include <string.h>
#include <sqlite3.h>
int main(int argc, char** argv) {
    sqlite3* db = NULL;
    if (argc != 2 || strcmp(SQLITE_VERSION, sqlite3_libversion()) != 0 ||
        strcmp(SQLITE_SOURCE_ID, sqlite3_sourceid()) != 0) return 1;
    if (sqlite3_open(argv[1], &db) != SQLITE_OK) return 2;
    sqlite3_stmt* query = NULL;
    if (sqlite3_prepare_v2(db, "SELECT value FROM compat WHERE id=1", -1, &query, NULL) != SQLITE_OK) return 3;
    if (sqlite3_step(query) != SQLITE_ROW || strcmp((const char*)sqlite3_column_text(query, 0), "legacy") != 0) return 4;
    if (sqlite3_step(query) != SQLITE_DONE || sqlite3_finalize(query) != SQLITE_OK) return 5;
    const char* sql = "BEGIN; UPDATE compat SET value='bundled' WHERE id=1;"
                      "INSERT INTO compat VALUES(2,'committed'); COMMIT;"
                      "BEGIN; INSERT INTO compat VALUES(3,'rolled-back'); ROLLBACK;";
    if (sqlite3_exec(db, sql, NULL, NULL, NULL) != SQLITE_OK) return 6;
    if (sqlite3_close(db) != SQLITE_OK) return 7;
    puts(sqlite3_libversion());
    return 0;
}
'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cmake', required=True)
    parser.add_argument('--windows-sdk', type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='kangle-sqlite-provider-') as tmp:
        path = Path(tmp)
        source = path / 'source with spaces'
        source.mkdir()
        (source / 'probe.c').write_text(PROBE, encoding='utf-8')
        (source / 'CMakeLists.txt').write_text('''cmake_minimum_required(VERSION 3.12)
project(sqlite_provider_probe C)
include("%s/cmake/KangleSQLite.cmake")
add_executable(sqlite_probe probe.c)
target_link_libraries(sqlite_probe PRIVATE ${SQLITE3_LIB})
file(WRITE "${CMAKE_CURRENT_BINARY_DIR}/provider.txt" "${KANGLE_SQLITE_ORIGIN}|${KANGLE_SQLITE_HEADER_VERSION}")
''' % ROOT.as_posix(), encoding='utf-8')

        def configure(name, options, expected=None, expected_error=None):
            build = path / name
            command = [args.cmake, '-S', str(source), '-B', str(build),
                       '-DCMAKE_POLICY_VERSION_MINIMUM=3.5'] + options
            result = subprocess.run(command, capture_output=True, text=True, timeout=90)
            if expected is None:
                if result.returncode == 0:
                    raise RuntimeError('invalid provider configuration unexpectedly succeeded: ' + name)
                if not expected_error or expected_error not in result.stdout + result.stderr:
                    raise RuntimeError('provider failed for the wrong reason: ' + result.stdout + result.stderr)
                print('PASS: provider rejects ' + name, flush=True)
            else:
                if result.returncode:
                    raise RuntimeError(result.stdout + result.stderr)
                actual = (build / 'provider.txt').read_text(encoding='utf-8')
                if not actual.startswith(expected):
                    raise RuntimeError('unexpected provider: ' + actual)
                print('PASS: ' + name + ': ' + actual, flush=True)
            return build

        build = configure('forced-bundled', ['-DKANGLE_SQLITE_PROVIDER=BUNDLED',
                          '-DSQLite3_INCLUDE_DIR=/missing/header', '-DSQLite3_LIBRARY=/missing/library'],
                          'bundled|3.55.0')
        subprocess.run([args.cmake, '--build', str(build), '--config', 'Release', '--parallel', '2'],
                       check=True, timeout=180)
        binaries = [candidate for candidate in build.rglob('sqlite_probe*')
                    if candidate.is_file() and candidate.name in {'sqlite_probe', 'sqlite_probe.exe'}]
        if len(binaries) != 1:
            raise RuntimeError('missing or ambiguous provider probe')
        database = path / 'compat.db'
        with closing(sqlite3.connect(str(database))) as db, db:
            db.execute('CREATE TABLE compat(id INTEGER PRIMARY KEY, value TEXT NOT NULL)')
            db.execute("INSERT INTO compat VALUES(1,'legacy')")
        result = subprocess.check_output([str(binaries[0]), str(database)], text=True, timeout=10)
        if result.strip() != '3.55.0':
            raise RuntimeError('bundled probe ran the wrong SQLite version: ' + result)
        with closing(sqlite3.connect(str(database))) as db:
            rows = db.execute('SELECT id,value FROM compat ORDER BY id').fetchall()
            if rows != [(1, 'bundled'), (2, 'committed')]:
                raise RuntimeError('SQLite round-trip, commit, or rollback failed: ' + repr(rows))
            if db.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
                raise RuntimeError('SQLite round-trip integrity check failed')
        print('PASS: Python SQLite ' + sqlite3.sqlite_version + ' -> bundled 3.55.0 -> Python SQLite; commit/rollback', flush=True)
        configure('auto-fallback', ['-DKANGLE_SQLITE_PROVIDER=AUTO', '-DCMAKE_DISABLE_FIND_PACKAGE_SQLite3=TRUE',
                                  '-DKANGLE_SQLITE_ROOT=/missing/sdk'], 'bundled|3.55.0')
        configure('required-system-missing', ['-DKANGLE_SQLITE_PROVIDER=SYSTEM',
                                            '-DCMAKE_DISABLE_FIND_PACKAGE_SQLite3=TRUE',
                                            '-DKANGLE_SQLITE_ROOT=/missing/sdk'],
                  expected_error='CMAKE_DISABLE_FIND_PACKAGE_SQLite3')
        configure('invalid-selection', ['-DKANGLE_SQLITE_PROVIDER=TYPO'],
                  expected_error='KANGLE_SQLITE_PROVIDER must be')
        if args.windows_sdk:
            configure('explicit-windows-sdk', ['-DKANGLE_SQLITE_PROVIDER=SYSTEM',
                                              '-DKANGLE_SQLITE_ROOT=' + args.windows_sdk.as_posix()], 'windows-sdk|')


if __name__ == '__main__':
    main()
