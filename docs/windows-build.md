# Windows 编译

适用于 Windows x64 + Visual Studio 2022（MSVC v143）。下文命令都在 PowerShell 中、
从 Kangle 源码目录执行；kwaf、kwebp、auth_sqlite 需与 `kangle` 放在同一父目录下。

Windows Release 构建统一使用动态 VC 运行库（`/MD`）。安装程序需要安装与 MSVC 14.44
兼容的 Microsoft Visual C++ x64 Redistributable。此要求也适用于 `vhs_sqlite`、`kwaf`、
`kwebp`、`auth_sqlite`、`vhost`、`linxftp` 和 `runas`。

## 1. 准备工具

安装 Git 和 VS 2022 Build Tools 的 C++ 桌面开发工作负载（含 Windows SDK 和 CMake）：

```powershell
winget install --id Microsoft.VisualStudio.2022.BuildTools --exact --override "--quiet --wait --norestart --add Microsoft.VisualStudio.Workload.VCTools --includeRecommended"
```

拉取子模块：

```powershell
git submodule update --init --recursive
```

发布脚本现在要求 Python 3、`h2>=3.2,<5` 和 OpenSSL CLI，保证 body/io 预算测试不会因缺依赖而静默缺席：

```powershell
python -m venv .workbuddy/release-python
& ./.workbuddy/release-python/Scripts/python.exe -m pip install 'h2>=3.2,<5'
```

CLI 仅为测试生成证书，不代表主程序链接的 OpenSSL 版本；实际版本由 `--dependencies` 与原生依赖清单核对。

## 2. 安装依赖（仅首次）

### CI 与隔离验收

三后端交付矩阵的 Windows 行使用 [windows-ci.json](../deps/windows-ci.json) 固定的 vcpkg 提交和 `x64-windows-static-md`，安装五个直接依赖，不应用旧的本地 OpenSSL 覆盖端口；SQLite 显式使用仓库内置版本。可在本地用独立目录准备同样的依赖：

```powershell
./tools/prepare-windows-ci.ps1 -VcpkgRoot "$PWD/.workbuddy/release-vcpkg" `
  -Metadata "$PWD/.workbuddy/windows-sdk.json"
```

已有目录必须位于固定提交且 tracked 文件干净，否则拒绝。脚本记录提交、triplet、请求包和安装状态文件哈希，不承诺编译器、操作系统及网络下载完全位级重现。当前固定提交已在本机核对，完整远端 CI 仍需正式提交后运行，详见 [交付矩阵](release-matrix.md)。

### 已有共享 SDK 与扩展

依赖放在 `deps` 目录：

- `deps/vcpkg-overlay`：OpenSSL 3.5.9 的 vcpkg 覆盖端口，随仓库提交。
- `deps/windows-x64`：OpenSSL、PCRE2、zlib、Brotli、zstd、libwebp 的 Release 静态库（`/MD`）。
- `deps/sqlite`：SQLite 动态库，Kangle、vhs_sqlite、auth_sqlite 共用；`SQLite3Config.cmake` 随仓库提交。

下面是原有共享 SDK/第三方扩展准备路径，版本和覆盖端口独立于上面的 CI 路径。README 的版本表不能代替实际头文件/库和 `--dependencies` 检查；不要把旧覆盖端口套到 CI 固定依赖上。

`deps/vcpkg` 和上面两个目录里的库文件不提交（见 `deps/.gitignore`），按下面的步骤生成：

```powershell
$deps = "$PWD/deps"
git clone https://github.com/microsoft/vcpkg.git $deps/vcpkg
git -C $deps/vcpkg checkout --detach a4f7741c53c97354fc43222fea17955c657dd549
& $deps/vcpkg/bootstrap-vcpkg.bat -disableMetrics

$vcpkg = "$deps/vcpkg/vcpkg.exe"
& $vcpkg install openssl pcre2 zlib brotli zstd libwebp --triplet x64-windows-static-md "--overlay-ports=$deps/vcpkg-overlay" --classic
& $vcpkg install sqlite3 --triplet x64-windows --classic

# 静态库 -> deps/windows-x64
$static = "$deps/vcpkg/installed/x64-windows-static-md"
Copy-Item $static/include, $static/lib, $static/share $deps/windows-x64 -Recurse -Force

# SQLite -> deps/sqlite
$sqlite = "$deps/vcpkg/installed/x64-windows"
foreach ($f in 'include/sqlite3.h', 'include/sqlite3ext.h', 'include/sqlite3-vcpkg-config.h',
               'lib/sqlite3.lib', 'bin/sqlite3.dll', 'share/sqlite3/copyright') {
    New-Item -ItemType Directory -Force (Split-Path "$deps/sqlite/$f") | Out-Null
    Copy-Item "$sqlite/$f" "$deps/sqlite/$f" -Force
}
```

## 3. 编译

```powershell
.\build-windows.ps1 -PythonExecutable "$PWD/.workbuddy/release-python/Scripts/python.exe" `
  -OpenSSLExecutable 'C:/Program Files/Git/usr/bin/openssl.exe' -PortableServices
..\kwaf\build-windows.ps1
..\kwebp\build-windows.ps1
```

| 项目 | 产物 |
| --- | --- |
| Kangle | 默认 `build/install`，含主程序、模块及开发头文件。外部共享 SQLite 才包含 `bin/sqlite3.dll`；内置库不需要该 DLL。脚本强制执行 30 项关键 CTest；加 `-PortableServices` 后为 32 项，包含真实 HTTP/TLS 集成。 |
| kwaf / kwebp | 各自的 `build/Release/*.dll`，依赖先编好的 Kangle `build/install` |

脚本默认读取 `deps` 下的依赖。可用 `-DependencyRoot` 换一套依赖，`-BuildDirectory` 换构建目录，`-InstallDirectory` 指定全新空目录；不清空或覆盖已有安装。`-SQLiteProvider AUTO/SYSTEM/BUNDLED` 显式选库，默认 `AUTO` 保持优先外部库；`-SQLiteRoot` 可指定完整共享 SDK。kwaf/kwebp 的 `-KangleDirectory` 指定 Kangle 安装目录。

与 CI 对齐的隔离内置 SQLite 构建示例：

```powershell
./build-windows.ps1 -BuildDirectory "$PWD/build/iocp" `
  -DependencyRoot "$PWD/.workbuddy/release-vcpkg/installed/x64-windows-static-md" `
  -SQLiteProvider BUNDLED -PythonExecutable "$PWD/.workbuddy/release-python/Scripts/python.exe" `
  -OpenSSLExecutable 'C:/Program Files/Git/usr/bin/openssl.exe' -PortableServices
```

结果位于 `build/iocp/Testing/required.xml` 和 `build/iocp/Testing/native-dependencies.json`。验收会要求每项注册、启用并实际通过，服务类测试必须引用当前二进制，临时安装包不得混入测试程序或 Vue 遗留；缺少证书工具或 h2 直接失败。

依赖定位集中在 CMake 的 `KANGLE_DEPS_ROOT`（默认 `deps/windows-x64`，`include/` 与 `lib/` 的
vcpkg 静态布局）。它会自动设置 `CMAKE_PREFIX_PATH`、OpenSSL 静态库查找、zlib 库名（vcpkg 的
zlib 静态库名为 `libzs.lib`，不在 `FindZLIB` 的默认搜索列表里）和 `PCRE2_STATIC` 定义，因此
不必再手工传 `CMAKE_CXX_FLAGS`、`OPENSSL_ROOT_DIR`、`ZLIB_LIBRARY_RELEASE` 或
`CMAKE_REQUIRED_INCLUDES`。只用 CMake 直接构建时：

```powershell
cmake -S . -B build -G "Visual Studio 17 2022" -A x64 `
  -DKANGLE_DEPS_ROOT="$PWD/deps/windows-x64" `
  -DKANGLE_SQLITE_ROOT="$PWD/deps/sqlite" `
  -DENABLE_BROTLI=ON -DENABLE_ZSTD=ON -DBUILD_TESTING=ON
cmake --build build --config RelWithDebInfo --parallel 4
```

两者都留空时，`deps/windows-x64` 与 `deps/sqlite` 存在即自动采用。

构建为 `RelWithDebInfo`，启用 SSL、HTTP/2、Brotli、zstd，未启用 HTTP/3。复制到其他机器
需安装 x64 VC++ 运行库。

### 可选：打包 Vue 管理端

默认安装原生管理端，无需 Node.js。要在已配置的 `build` 中另打一个 Vue 包，先安装与 `console/package.json` 匹配的 Node.js，再执行：

```powershell
npm.cmd --prefix console ci
npm.cmd --prefix console run build-only
cmake -S . -B build "-DKANGLE_CONSOLE_DIST=$PWD/console/dist"
cmake --build build --config RelWithDebInfo --parallel 4
cmake --install build --config RelWithDebInfo --prefix "$PWD/build/stage-vue"
```

构建输出在 `console/dist`，不会覆盖源码 `webadmin/`。安装时额外放入 `index.html` 和 `assets/`，保留语言文件、图标和 WHM。默认入口为 Vue，配置页可用 `/#/config/resource` 这类地址刷新。需 Python Playwright 和 Chromium 的可选浏览器测试会在临时目录运行安装副本：

```powershell
python -B -X utf8 test/console_config_integration.py build/stage-vue
```

测试包括两个真实标签页同时编辑数据交换设置：先保存的值应保留在磁盘，过期页面提示冲突并保留输入，明确放弃输入后再读回当前值。可附加 `--screenshots <目录>` 留存截图。

切回原生包时运行 `cmake -S . -B build '-DKANGLE_CONSOLE_DIST:PATH='`。**两种包都应安装到全新的空目录**，`cmake --install` 不会移除上一次安装遗留的网页或测试程序。

## 4. 运行

首次使用时把 `build/install/etc/config-default.xml` 复制为 `etc/config.xml`，修改管理员
密码和端口。前台运行 `bin/kangle.exe -n -g`，用 `bin/kangle.exe -q` 退出。

## 5. 测试（可选）

旧版 Go 集成测试使用固定端口，需 Go 及对应模块依赖。用 CTest 从构建目录收集 `test_child` 等辅助程序，不再从发行包运行。发包时使用全新安装目录，覆盖安装不会自动清除旧版遗留的测试文件。

```powershell
cmake -S . -B build -DBUILD_TESTING=ON -DKANGLE_ENABLE_LEGACY_GO_TESTS=ON
cmake --build build --config RelWithDebInfo --parallel 4
ctest --test-dir build -C RelWithDebInfo -R '^test_kangle_legacy_go$' --output-on-failure
```

PHP FastCGI 与压测（需 Python 3 + `pip install h2`、OpenSSL 命令行和 php-cgi）：

```powershell
$bin = "$PWD/build/install/bin"
$out = "$env:TEMP/kangle-go-test"
New-Item -ItemType Directory -Force $out | Out-Null
go build -C test/test_framework -o $out/kangle-bench.exe ./benchmark
$env:KANGLE_TEST_OPENSSL = 'C:/Program Files/Git/usr/bin/openssl.exe'
python test/php_fastcgi_integration.py $bin/kangle.exe <php-cgi.exe 路径> --benchmark $out/kangle-bench.exe
```
