"""Negative controls for native release package and CTest verification."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
from unittest.mock import patch
import unittest

import ci_release_regression as gate


class ReleaseGate(unittest.TestCase):
    def listing(self, binary, selector):
        return {'tests': [{'name': name, 'command': ['python', str(binary)]}
                          for name in gate.required_tests(selector)]}

    def test_profiles_keep_portable_coverage(self):
        self.assertEqual(len(gate.required_tests('epoll')), 33)
        self.assertEqual(gate.required_tests('epoll'), gate.required_tests('iouring'))
        self.assertEqual(gate.required_tests('epoll') - gate.required_tests('iocp'), gate.LINUX_ONLY)
        self.assertTrue({'body_budget', 'io_budget', 'header_clock_core', 'header_read_deadline',
                         'config_permissions', 'settings_transaction', 'vhs_sqlite_reload',
                         'manage_rate'} <= gate.required_tests('iocp'))
        with self.assertRaises(ValueError):
            gate.required_tests('unknown')

    def test_profile_selection_cannot_mutate_shared_requirements(self):
        expected = frozenset(gate.REQUIRED)
        binary = Path(tempfile.gettempdir()) / 'current-kangle'
        for selector in ('epoll', 'iouring', 'iocp'):
            with self.subTest(selector=selector):
                profile = gate.required_tests(selector)
                profile.add('not-a-required-test')
                self.assertEqual(gate.REQUIRED, expected)
                listing = self.listing(binary, selector)
                for name in ('test_kangle', 'test_kangle_http_protocol'):
                    listing['tests'].append({'name': name, 'command': ['python', str(binary)]})
                gate.check_listing(listing, binary, selector, True)
                self.assertEqual(gate.REQUIRED, expected)

    def test_preflight_failure_cannot_leave_a_stale_passing_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            build = Path(tmp)
            (build / 'Testing').mkdir()
            report = build / 'Testing/required.xml'
            cache = build / 'CMakeCache.txt'
            report.write_text('<testsuite/>', encoding='utf-8')
            cache.write_text('CMAKE_CONFIGURATION_TYPES:STRING=Debug;RelWithDebInfo\n', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'multi-config'):
                gate.run(build, '', 'epoll', 'cmake', 'ctest', False)
            self.assertFalse(report.exists())
            report.write_text('<testsuite/>', encoding='utf-8')
            cache.write_text('CMAKE_BUILD_TYPE:STRING=Release\n', encoding='utf-8')
            (build / 'kangle').write_bytes(b'fixture')
            with patch.object(gate.subprocess, 'check_output', return_value=json.dumps({'tests': []})):
                with self.assertRaisesRegex(RuntimeError, 'not registered'):
                    gate.run(build, '', 'epoll', 'cmake', 'ctest', False)
            self.assertFalse(report.exists())

    def test_listing_rejects_missing_wrong_disabled_and_duplicate(self):
        binary = Path(tempfile.gettempdir()) / 'current kangle'
        listing = self.listing(binary, 'epoll')
        self.assertEqual(gate.check_listing(listing, binary, 'epoll'), gate.REQUIRED)
        for mutation in ('missing', 'wrong', 'disabled', 'duplicate'):
            with self.subTest(mutation=mutation):
                invalid = deepcopy(listing)
                test = next(test for test in invalid['tests'] if test['name'] == 'header_clock')
                if mutation == 'missing':
                    invalid['tests'].remove(test)
                elif mutation == 'wrong':
                    test['command'] = ['python', str(binary.with_name('old kangle'))]
                elif mutation == 'disabled':
                    test['properties'] = [{'name': 'DISABLED', 'value': True}]
                else:
                    invalid['tests'].append(deepcopy(test))
                with self.assertRaises(RuntimeError):
                    gate.check_listing(invalid, binary, 'epoll')

    def test_portable_services_cannot_be_silently_omitted(self):
        binary = Path(tempfile.gettempdir()) / 'current-kangle'
        listing = self.listing(binary, 'iocp')
        with self.assertRaises(RuntimeError):
            gate.check_listing(listing, binary, 'iocp', portable_services=True)
        for name in ('test_kangle', 'test_kangle_http_protocol'):
            listing['tests'].append({'name': name, 'command': ['python', str(binary)]})
        self.assertEqual(len(gate.check_listing(listing, binary, 'iocp', True)), 32)

    def test_results_require_every_run_without_skips_or_duplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = Path(tmp) / 'report.xml'
            report.write_text('<testsuite><testcase name="one" status="run"/></testsuite>', encoding='utf-8')
            gate.check_results(report, {'one'})
            for case in ('', '<testcase name="one" status="notrun"/>',
                         '<testcase name="one" status="run"><skipped/></testcase>',
                         '<testcase name="one" status="run"><failure/></testcase>',
                         '<testcase name="one" status="run"><error/></testcase>',
                         '<testcase name="one" status="run"/>' * 2):
                report.write_text('<testsuite>' + case + '</testsuite>', encoding='utf-8')
                with self.subTest(case=case), self.assertRaises(RuntimeError):
                    gate.check_results(report, {'one'})

    def stage(self, root, selector):
        exe, module = ('.exe', '.dll') if selector == 'iocp' else ('', '.so')
        for name in ('bin/kangle' + exe, 'bin/extworker' + exe, 'bin/vhs_sqlite' + module,
                     'bin/webdav' + module, 'etc/config-default.xml', 'include/ksapi.h',
                     'include/khttp.h', 'include/kasync_config.h', 'webadmin/core.whm', 'webadmin/lang.xml'):
            path = root / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(b'fixture')

    def test_package_requires_modules_sdk_and_no_test_or_vue_leaks(self):
        for selector in ('epoll', 'iocp'):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                self.stage(root, selector)
                gate.check_install(root, selector)
                for name in ('bin/nested/helper_regression_test.exe', 'webadmin/index.html',
                             'webadmin/assets/old.js'):
                    path = root / name
                    path.parent.mkdir(exist_ok=True, parents=True)
                    path.write_bytes(b'leak')
                    with self.assertRaises(RuntimeError):
                        gate.check_install(root, selector)
                    path.unlink()
                    if path.parent.name == 'assets':
                        path.parent.rmdir()
                (root / 'include/khttp.h').unlink()
                with self.assertRaises(RuntimeError):
                    gate.check_install(root, selector)

    def test_package_binary_and_requested_selector_must_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stage = root / 'stage'
            self.stage(stage, 'epoll')
            binary = root / 'kangle'
            binary.write_bytes(b'fixture')
            header = stage / 'include/kasync_config.h'
            header.write_text('#define LINUX\n/* #undef LINUX_IOURING */\n', encoding='utf-8')
            with patch.object(gate.subprocess, 'check_output', return_value='async event: epoll\n'):
                gate.check_build(binary, stage, 'epoll')
                with self.assertRaises(RuntimeError):
                    gate.check_build(binary, stage, 'iouring')
                (stage / 'bin/kangle').write_bytes(b'old binary')
                with self.assertRaises(RuntimeError):
                    gate.check_build(binary, stage, 'epoll')


if __name__ == '__main__':
    unittest.main(verbosity=2)
