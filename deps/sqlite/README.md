# Windows x64 SQLite SDK

这是可选的 vcpkg `x64-windows` SQLite 3.54.1 Release SDK 目录约定，并不是干净检出自带的二进制依赖。仓库只跟踪说明及 CMake 配置；`bin`、`include`、`lib`、`share` 的实际 SDK 文件须独立提供，不能用本说明中的版本号代表实际构建。

`SQLite3Config.cmake` 提供 `SQLite::SQLite3`。配置、`include/sqlite3.h`、`lib/sqlite3.lib` 和 `bin/sqlite3.dll` 均齐备时，默认 `KANGLE_SQLITE_PROVIDER=AUTO` 才优先选用此 SDK。头文件、导入库和 DLL 应来自同一包，并保留 `share/sqlite3/copyright`。

可用 `KANGLE_SQLITE_ROOT` 指定完整 SDK；`KANGLE_SQLITE_PROVIDER=SYSTEM` 要求找到外部库，`BUNDLED` 则明确使用仓库的 SQLite 3.55.0。默认 `AUTO` 找不到可用外部库时也使用该回退。主程序、extworker 和 SQLite 模块使用同一构建目标；SDK 模式安装时需同时交付 DLL。

实际头文件/运行库版本以 `kangle --dependencies` 及构建目录的 `native-build-<configuration>.json` 为准，更多验证和清单边界见 [原生依赖记录](../../docs/native-dependencies.md)。
