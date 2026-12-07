#!/usr/bin/env python3
"""Check that cmd /u preserves Unicode in the imported MSVC environment.

Run on Windows: python -B -X utf8 test/msvc_asan_environment_regression.py
Uses the runner's automatic MSVC discovery; does not compile application code.
"""
import os
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from msvc_asan_regression import compiler_environment


@unittest.skipUnless(os.name == 'nt', 'MSVC environment requires Windows')
class MsvcEnvironmentRegression(unittest.TestCase):
    def test_non_ascii_environment_roundtrip(self):
        # Force vcvars import even when launched from a developer prompt.
        key = 'KANGLE_ASAN_UNICODE_PROBE'
        value = 'G:/\u6d4b\u8bd5/\u00b7/\u00e9'
        import shutil
        real_which = shutil.which

        def discover(command, *args, **kwargs):
            return None if command == 'cl.exe' else real_which(command, *args, **kwargs)

        with mock.patch.dict(os.environ, {key: value}), \
                mock.patch('msvc_asan_regression.shutil.which', side_effect=discover):
            env = compiler_environment(None)
        self.assertEqual(env[key], value)
        self.assertIn('INCLUDE', {name.upper() for name in env})


if __name__ == '__main__':
    unittest.main()
