# R7 Native Dependency Maintenance

实施日期：2027-01-02，UTC+8。隔离分支 `codex/sqlite-reload-guard-20270102`，未提交、推送或部署，未连接生产服务器。原主工作区业务代码、系统依赖和协议库子模块均未改动。

**SQLite 回退库和直接原生依赖清单已落地；累计候选尚未通过完整 Linux 发布门禁，不能据此建议上线。** 本轮同时保留了长请求头测试的失败及本机墙钟跳变证据。

后续说明：本页保留 R7 原生依赖阶段的结果和失败证据，不代表后续候选状态。2027-01-02 后续开始修复 `khttpd` 客户端/上游头部的非单调计时并重跑累计门禁，最新记录见 [头部单调计时修复](header-monotonic-clock.md)。

## SQLite 来源与升级

将 `third_party/sqlite` 的四个上游文件从 3.38.5 更新至 3.55.0，保留版权声明和原始字节。核对官方 2026-12-07 发布记录、下载页和源码标识后，下载官方 amalgamation；归档 SHA3-256 和 `sqlite3.c` SHA3-256 均与官方公布值一致，再记录逐文件 SHA-256。

来源、许可证定位和四个文件哈希均记录在 [PROVENANCE.json](../third_party/sqlite/PROVENANCE.json)：

```text
https://www.sqlite.org/download.html
https://www.sqlite.org/changes.html
https://www.sqlite.org/2026/sqlite-amalgamation-3550000.zip
Archive SHA3-256: d1ae05ff834bde94ce8d795034d3727ea12fae09711b96703539ba580b824214
Archive SHA-256: c3408626159420e3096ff78825648787eb92e3e1250ecbae1ea096cfeb1fd782
sqlite3.c SHA3-256: 0ec0baba5c3f7d2a1b50193495f90d4336bf218d7d10ee29af0c7dedf16d3156
Source ID: 2026-12-07 14:18:39 c63252be05c68d554991a6c822b67595ea358916c16f2c27d1c611000e56a985
```

新增局部 `.gitattributes` 固定上游 C/H 文件为 LF，避免 Windows 检出改变校验值。上游文件本身有行尾空格；不为通过样式检查而清洗官方源码。自有改动的补丁空白检查通过，上游文件另以完整哈希校验。

升级没有改动项目 SQL、表结构或默认缓存策略，没有声称修复了某个未经验证的可利用漏洞，也没有测得或承诺性能提升。SQLite 升级不能替代 R2 的读取错误传播修复。

## 显式选择依赖

[KangleSQLite.cmake](../cmake/KangleSQLite.cmake) 提供 `KANGLE_SQLITE_PROVIDER`：

| 选项 | 行为 |
| --- | --- |
| `AUTO`，默认 | Windows x64 优先完整 SDK，否则查找系统库；没有可用外部库时回退仓库源码。 |
| `SYSTEM` | 要求找到外部库或完整 Windows SDK，缺失则配置失败，不静默回退。 |
| `BUNDLED` | 明确编译仓库 SQLite，忽略缓存中的外部 SQLite 路径。 |

Windows SDK 必须同时具备配置、头文件、导入库和 DLL。修正旧配置仅定义导入目标、未显式设置 `SQLite3_FOUND` 时可能没有正确采用目标的问题。配置文件中的文字版本不再代表实际头文件版本；头文件身份从实际选中的文件读取。内置静态目标使用 PIC，Unix 同时显式链接线程及动态加载依赖。

主程序、extworker、SQLite 模块仍使用同一 CMake 目标。SDK 模式保留主程序运行目录复制 DLL 和安装 DLL 的行为；任意自定义 `FindSQLite3` 导入库没有自动发现 DLL 的保证，交付时仍须核对运行目录。

```bash
cmake -S . -B build/epoll -DLINUX_IOURING=OFF -DKANGLE_SQLITE_PROVIDER=BUNDLED -DCMAKE_BUILD_TYPE=RelWithDebInfo
cmake --build build/epoll --parallel 2
build/epoll/kangle --dependencies
python3 -B tools/native_dependency_inventory.py --binary build/epoll/kangle --build-metadata build/epoll/native-build-RelWithDebInfo.json --output build/epoll/Testing/native-dependencies.json
```

多配置 Windows 构建的程序位于 `RelWithDebInfo/kangle.exe`，对应元数据同样为 `native-build-RelWithDebInfo.json`。单配置生成器若没有设置构建类型，文件名是 `native-build-.json`。采集器要求输出位于所选构建目录，且不能覆盖输入产物。

### 增量构建陷阱

首次更新时，解压文件保留了 2026-12-07 的上游修改时间，而 MSVC 旧目标文件较新。增量构建没有重编 SQLite，实际出现“头文件 3.55.0、运行库 3.38.5”。本轮通过只读运行诊断发现，强制重编后再次核对版本和 source ID 一致，四个上游文件内容哈希未改变。

替换供应商源码后应使用新构建目录或显式重编，不能只看构建返回成功。新增必跑门禁会拒绝这种错配，但它不是基于所有源码内容的可复现构建证明。

## 只读诊断与清单

新增 `kangle --dependencies`，在初始化 selector、处理配置/凭据、创建服务目录之前直接输出 JSON。它记录程序、编译器、系统架构、配置的后端，以及启用的 SQLite、zlib、PCRE/PCRE2、OpenSSL、Brotli、Zstd、jemalloc 的可用版本信息。SQLite 另含 provider、头文件/运行时 source ID、线程模式和编译选项。后端字段是编译配置，不是已经启动并探测的事件循环。

[采集器](../tools/native_dependency_inventory.py) 合并 CMake 构建元数据与实际程序诊断：

- 记录主程序、SQLite 模块、选中头文件及库文件的大小和 SHA-256，采集前后比较产物未变。
- 校验四份供应商源码、二进制路径、provider、编译头文件身份与运行库版本；内置库还必须匹配供应商 source ID。旧二进制、错误元数据、缺失库及中途变化均拒绝。
- 在空临时工作目录执行诊断；退出失败、超时、stderr 或创建服务文件均拒绝，不读取生产配置或启动监听。
- Debian/Ubuntu 同时查询库文件实际目标与开发链接的包归属，记录包名、发行版修订号、架构和路径。本机取得 `libsqlite3-0` / `libsqlite3-dev` 的 `3.45.1-1ubuntu2.12`，明确标为 `patch_status=not-assessed`。

**范围是 partial direct native inventory，不是完整原生 SBOM。** 未枚举所有传递依赖和外部插件，未单独探测模块运行库，库路径/哈希是当前构建输入而非动态加载器实际映射证据；不是签名供应链证明或漏洞扫描。发行版可能回移补丁，不能只凭上游版本号判定其补丁状态。

CI 的主 io_uring 构建显式要求系统库，在编译后采集清单至已保留的 `Testing/` 产物；独立 epoll 设置故障构建显式使用内置库。新增两个测试进入 Linux 发布必跑集合，29 项增至 31 项。这不等于 R8 的完整后端/平台矩阵已完成或远端 CI 已运行。

## 验证结果

| 范围 | 本轮结果 |
| --- | --- |
| Windows IOCP / 内置 3.55.0 | 全部目标构建；选定 27/27 CTest 通过。 |
| Linux epoll / 内置 3.55.0 | 全部目标构建，干净安装及 SDK 后端核对通过；发布必跑 30/31。 |
| Linux io_uring / 系统 3.45.1 | 全部目标构建，干净安装及 SDK 后端核对通过；发布必跑 30/31。 |
| 原生清单专项 | 三后端均通过；最终 9 项 Python 检查，包括来源、哈希、旧产物/错配、发行版修订、输出防覆盖（含硬链接）和负对照。 |
| 选库专项 | 三后端通过内置强制、缺失自动回退、必需外部库缺失和非法选项检查；负对照同时核对具体失败原因。 |
| 旧/新库数据库往返 | Windows Python SQLite 3.45.3、Linux Python SQLite 3.45.1 分别写库，经新内置库读取、提交、回滚，再由 Python 读回并 `quick_check` 通过。 |
| 外部 Windows SDK | 本机 3.54.1 配置选择专项通过，不等于对它完成整个服务构建/运行验收。 |
| SQLite 业务与缓存 | 三后端原 R2 单元/真实模块故障回归通过；内置源码的 CRUD/回滚/重启标记故障适配器通过。Windows/epoll 的真实缓存重启各 15 项通过。 |
| 服务与配置故障 | epoll HTTP/TLS 集成 2/2；新内置库下设置发布故障及正常候选恢复 2/2。 |
| CI 依赖契约 | Windows/Linux 各 7/7，含新增原生清单及两种库来源的结构负对照。 |

### 发布门禁仍未通过

两套 Linux 的唯一失败均为 `header_read_deadline`，分别在约 54.22 秒（epoll）、54.72 秒（io_uring）关闭，早于既有 `[55,75]` 秒单调时钟观察区间。没有放宽断言、跳过用例或改系统时间，也没有将这两轮写成 31/31。

随后对照采样实测本机 WSL 墙钟相对单调时钟前跳：约 32 秒处累计 +2.9348 秒，64 秒处累计 +5.0025 秒。协议库年龄检查使用 `kgl_current_msec` 墙钟，前跳能提前触发这一检查。epoll 带采样的单项复跑通过，但不能反向清除先前失败，也不等于所有故障原因或跨环境时间行为已验证。

这是原有 R6 已明确保留的非单调计时风险，本轮没有修改协议库或将它当作 SQLite 升级导致的已证实回归。累计候选的完整 Linux 发布门禁仍不满足。下一步应先在协议库中独立设计并验证单调头部年龄检查及跳时测试，再重跑完整门禁和推进 R8。

## 产物与证据

本轮主程序 SHA-256：

```text
Windows IOCP: 155f6df0d6e0a6d9aa072ba62b74673a5708bee4937761b0ead0c8b90a3639be
Linux epoll:  c9571160e5c8d877230a067c0e7b3fc0f91ac982b73c6290e803f71f90b4c55a
Linux uring:  cbf24067b6a2606c715403dc15f6c2413f7a2511cc4f8b2058e1a62d1fbfa5a4
```

- [Windows 清单](G:/github/kangle/.workbuddy/sqlite-native-inventory-windows.json)、[epoll 清单](G:/github/kangle/.workbuddy/sqlite-native-inventory-epoll.json)、[io_uring 清单](G:/github/kangle/.workbuddy/sqlite-native-inventory-iouring.json)，含 SQLite 模块哈希。
- [Windows 27 项](G:/github/kangle/.workbuddy/sqlite-native-windows.xml)、[epoll 完整门禁，含失败](G:/github/kangle/.workbuddy/sqlite-native-linux-epoll.xml)、[io_uring 完整门禁，含失败](G:/github/kangle/.workbuddy/sqlite-native-linux-iouring.xml)。
- [设置故障恢复](G:/github/kangle/.workbuddy/sqlite-native-settings.xml)、[HTTP/TLS 集成](G:/github/kangle/.workbuddy/sqlite-native-services.xml)、[WSL 时钟对照](G:/github/kangle/.workbuddy/sqlite-native-header-clock-epoll.log)。

没有完成所有旧版 SQLite 的完整降级、生产数据库副本验收、全原生依赖 SBOM/漏洞适用性、全服务 sanitizer、真实 PHP 负载或长稳。生产回滚仍需配套备份主程序、模块、运行库、配置、权限和数据库，不能把基础读写往返外推为任意新旧功能互通。R4 的生产内存预算仍需新采样与业务确认。
