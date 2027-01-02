param(
    [string]$BuildDirectory = '',
    [string]$DependencyRoot = '',
    [string]$InstallDirectory = '',
    [string]$SQLiteRoot = '',
    [ValidateSet('AUTO', 'SYSTEM', 'BUNDLED')][string]$SQLiteProvider = 'AUTO',
    [string]$PythonExecutable = 'python',
    [string]$OpenSSLExecutable = '',
    [switch]$PortableServices
)

$ErrorActionPreference = 'Stop'
if (!$BuildDirectory) { $BuildDirectory = Join-Path $PSScriptRoot 'build' }
if (!$DependencyRoot) { $DependencyRoot = Join-Path $PSScriptRoot 'deps/windows-x64' }
$BuildDirectory = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($BuildDirectory)
$DependencyRoot = (Resolve-Path -LiteralPath $DependencyRoot).Path
$PythonExecutable = (Get-Command $PythonExecutable -ErrorAction Stop).Source

$command = Get-Command cmake.exe -ErrorAction SilentlyContinue
if ($command) {
    $cmake = $command.Source
} else {
    $cmake = 'C:/Program Files (x86)/Microsoft Visual Studio/2022/BuildTools/Common7/IDE/CommonExtensions/Microsoft/CMake/CMake/bin/cmake.exe'
}
if (!(Test-Path -LiteralPath $cmake -PathType Leaf)) {
    throw 'Install Visual Studio 2022 C++ x64 Build Tools, Windows SDK and CMake.'
}

# Compatibility check only: CMakeLists.txt locates every library through
# -DKANGLE_DEPS_ROOT.  zlib is accepted under any name the SDK may ship.
foreach ($library in 'libssl.lib', 'libcrypto.lib', 'pcre2-8.lib', 'brotlienc.lib', 'brotlicommon.lib', 'zstd.lib') {
    if (!(Test-Path -LiteralPath (Join-Path $DependencyRoot "lib/$library") -PathType Leaf)) {
        throw "Missing $library in Windows x64 SDK: $DependencyRoot"
    }
}
$zlib = @('libzs.lib', 'zs.lib', 'zlib.lib', 'zlibstatic.lib') |
    Where-Object { Test-Path -LiteralPath (Join-Path $DependencyRoot "lib/$_") -PathType Leaf }
if (!$zlib) { throw "Missing zlib static library in Windows x64 SDK: $DependencyRoot" }
if (!$SQLiteRoot) { $SQLiteRoot = Join-Path $PSScriptRoot 'deps/sqlite' }
if (!$OpenSSLExecutable) {
    $opensslCommand = Get-Command openssl.exe -ErrorAction SilentlyContinue
    if ($opensslCommand) { $OpenSSLExecutable = $opensslCommand.Source }
}
if (!$OpenSSLExecutable -or !(Test-Path -LiteralPath $OpenSSLExecutable -PathType Leaf)) { throw 'Release tests require an OpenSSL CLI; use -OpenSSLExecutable.' }
$OpenSSLExecutable = (Resolve-Path -LiteralPath $OpenSSLExecutable).Path
& $PythonExecutable -c 'import h2, h2.connection, h2.events, sys; sys.exit(not ((3, 2) <= tuple(int(n) for n in h2.__version__.split(".")[:2]) < (5, 0)))'
if ($LASTEXITCODE -ne 0) { throw 'Release tests require Python 3 with h2>=3.2,<5; use -PythonExecutable.' }

if (!$InstallDirectory) { $InstallDirectory = Join-Path $BuildDirectory 'install' }
$InstallDirectory = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($InstallDirectory)
if ((Test-Path -LiteralPath $InstallDirectory) -and (Get-ChildItem -LiteralPath $InstallDirectory -Force | Select-Object -First 1)) {
    throw "Use a fresh empty install directory: $InstallDirectory"
}
$configure = @(
    '-S', $PSScriptRoot, '-B', $BuildDirectory, '-G', 'Visual Studio 17 2022', '-A', 'x64',
    '-DCMAKE_POLICY_VERSION_MINIMUM=3.5', '-DCMAKE_CONFIGURATION_TYPES=RelWithDebInfo',
    '-DCMAKE_BUILD_TYPE=RelWithDebInfo',
    "-DKANGLE_DEPS_ROOT=$DependencyRoot", "-DKANGLE_SQLITE_ROOT=$SQLiteRoot",
    "-DKANGLE_SQLITE_PROVIDER=$SQLiteProvider", "-DPython3_EXECUTABLE=$PythonExecutable",
    "-DKANGLE_BODY_OPENSSL=$OpenSSLExecutable", "-DKANGLE_OPENSSL_EXECUTABLE=$OpenSSLExecutable",
    "-DCMAKE_INSTALL_PREFIX=$InstallDirectory", '-DENABLE_BROTLI=ON', '-DENABLE_ZSTD=ON',
    '-DBUILD_TESTING=ON', '-DKANGLE_CONSOLE_DIST:PATH=',
    "-DKANGLE_ENABLE_HTTP_PROTOCOL_TESTS=$($PortableServices.IsPresent)", '-DKANGLE_ENABLE_LEGACY_GO_TESTS=OFF'
)
& $cmake @configure
if ($LASTEXITCODE -ne 0) { throw 'Kangle CMake configuration failed' }
& $cmake --build $BuildDirectory --config RelWithDebInfo --parallel 4
if ($LASTEXITCODE -ne 0) { throw 'Kangle compilation failed' }

$ctest = Join-Path (Split-Path $cmake -Parent) 'ctest.exe'
$gate = @('-B', '-X', 'utf8', (Join-Path $PSScriptRoot 'test/ci_release_regression.py'),
    $BuildDirectory, '--config', 'RelWithDebInfo', '--selector', 'iocp', '--cmake', $cmake, '--ctest', $ctest)
if ($PortableServices) { $gate += '--portable-services' }
& $PythonExecutable @gate
if ($LASTEXITCODE -ne 0) { throw 'Kangle release package or required regressions failed' }
& $PythonExecutable -B -X utf8 (Join-Path $PSScriptRoot 'tools/native_dependency_inventory.py') `
    --binary (Join-Path $BuildDirectory 'RelWithDebInfo/kangle.exe') `
    --build-metadata (Join-Path $BuildDirectory 'native-build-RelWithDebInfo.json') `
    --output (Join-Path $BuildDirectory 'Testing/native-dependencies.json')
if ($LASTEXITCODE -ne 0) { throw 'Kangle native dependency inventory failed' }

& $cmake --install $BuildDirectory --config RelWithDebInfo --prefix $InstallDirectory
if ($LASTEXITCODE -ne 0) { throw 'Kangle SDK staging failed' }
Write-Output (Join-Path $InstallDirectory 'bin/kangle.exe')
