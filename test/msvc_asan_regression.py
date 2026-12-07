#!/usr/bin/env python3
"""Run dependency-free production DAV PUT and credential tests with MSVC ASan.

Usage (Windows): python test/msvc_asan_regression.py [--vcvars PATH]
All compiler products go into .workbuddy/asan-msvc, never the regular build.
This is AddressSanitizer only: it does not provide UBSan, TSan, leak checking,
or coverage of the POSIX-only DAV cases. No packages are installed.
"""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def compiler_environment(vcvars):
    if not vcvars:
        if shutil.which('cl.exe'):
            return os.environ.copy()
        installer = Path(os.environ.get('ProgramFiles(x86)', 'C:/Program Files (x86)'))
        vswhere = installer / 'Microsoft Visual Studio/Installer/vswhere.exe'
        if not vswhere.is_file():
            raise RuntimeError('Run from an x64 MSVC developer prompt or supply --vcvars')
        install = subprocess.check_output([
            str(vswhere), '-latest', '-products', '*', '-requires',
            'Microsoft.VisualStudio.Component.VC.Tools.x86.x64',
            '-property', 'installationPath'], text=True, timeout=30).strip()
        vcvars = Path(install) / 'VC/Auxiliary/Build/vcvars64.bat'
    if not Path(vcvars).is_file():
        raise RuntimeError('vcvars64.bat not found: ' + str(vcvars))
    # cmd's SET is a built-in: /u emits UTF-16LE regardless of the active
    # console/Python code page, preserving non-ASCII environment paths.
    output = subprocess.check_output(
        'cmd.exe /d /u /s /c "call "{}" >nul && set"'.format(vcvars),
        encoding='utf-16-le', timeout=60)
    env = os.environ.copy()
    for line in output.splitlines():
        key, separator, value = line.partition('=')
        if separator and key:
            env[key] = value
    return env


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--vcvars', type=Path)
    args = parser.parse_args()
    if sys.flags.optimize:
        parser.error('Python optimization disables regression assertions; do not use -O or PYTHONOPTIMIZE')
    if os.name != 'nt':
        parser.error('MSVC ASan runner requires Windows')
    env = compiler_environment(args.vcvars)
    compiler = shutil.which('cl.exe', path=env.get('Path', env.get('PATH', '')))
    if not compiler:
        raise RuntimeError('cl.exe not found in the selected MSVC environment')
    # Abort on sanitizer errors, including helpers whose expected return is failure.
    env['ASAN_OPTIONS'] = 'halt_on_error=1:exitcode=86'
    output = ROOT / '.workbuddy/asan-msvc'
    output.mkdir(parents=True, exist_ok=True)

    def compile_source(source, name, libraries=()):
        exe = output / (name + '.exe')
        command = [compiler, '/nologo', '/std:c++17', '/EHsc', '/MD', '/Zi',
                   '/Od', '/fsanitize=address', '/D_CRT_SECURE_NO_WARNINGS',
                   '/Fo' + str(output / (name + '.obj')),
                   '/Fd' + str(output / (name + '.pdb')),
                   '/Fe' + str(exe), str(source), '/link', '/INCREMENTAL:NO']
        subprocess.run(command + list(libraries), cwd=output, env=env, check=True, timeout=120)
        return exe

    # A successful build alone is not proof that the ASan runtime detects bugs.
    # Keep this intentional, isolated failing program out of application sources.
    probe = output / 'asan_negative_control.cpp'
    probe.write_text('#include <stdlib.h>\nint main(int argc, char**) {\n'
                     'volatile char* p = (char*)malloc(8);\n'
                     'p[argc + 8] = 1; free((void*)p); return 0; }\n', encoding='utf-8')
    exe = compile_source(probe, 'asan_negative_control')
    result = subprocess.run([str(exe)], cwd=output, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)
    (output / 'asan_negative_control.log').write_bytes(result.stdout)
    if result.returncode != 86 or b'AddressSanitizer: heap-buffer-overflow' not in result.stdout:
        raise RuntimeError('ASan negative control failed; inspect ' + str(output))
    print('ASan negative control: detected heap-buffer-overflow', flush=True)

    dav = compile_source(ROOT / 'test/dav_put_file_regression.cpp', 'dav_put_file_regression')
    subprocess.run([str(dav)], cwd=output, env=env, check=True, timeout=60)
    helper = compile_source(ROOT / 'test/bootstrap_credentials_helper.cpp',
                            'bootstrap_credentials_helper', ['advapi32.lib'])
    subprocess.run([sys.executable, str(ROOT / 'test/bootstrap_credentials_regression.py'),
                    '--helper', str(helper)], cwd=output, env=env, check=True, timeout=120)
    print('MSVC AddressSanitizer: DAV PUT + bootstrap credentials PASS')
    print('Scope: Windows paths only; no UBSan/TSan/POSIX/leak-coverage claim')


if __name__ == '__main__':
    main()
