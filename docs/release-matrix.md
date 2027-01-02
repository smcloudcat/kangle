# R8 Release Matrix And Source Provenance

实施日期：2027-01-02，UTC+8。

本文件保留 R8 实施阶段的状态与证据；累计修复的交付分支、最终本机验收及后续检查见 [升级交付汇总](upgrade-delivery-2027-01-02.md)。下文未提交、未初始化及旧哈希均保留当时语境。

在隔离工作区 `.workbuddy/merge-pr1` 累计候选上实施，未提交、推送或部署，未连接生产服务器。此轮主要改交付脚本、CI 与验收，不改业务服务和协议实现；上一轮 `khttpd` 三个未提交修复继续保留。

后续本地安装验收发现并修复了插件初始化失败未传递的启动缺陷，CI 已追加安装包重装与启动拒绝检查，工作流契约增至 10 项。三后端历史包回退、备份恢复及修复后完整门禁已通过，详见 [安装包与回退后续记录](installed-package-rollback.md)。下文保持前期 R8 的范围、耗时及旧产物哈希，不将它们当成后续源码修复后的身份。

再后续的交付前复查补齐了站点访问文件重载失败传播，并修复空规则残留旧动作；两个既有重载 CTest 均追加 14 状态检查。最新候选身份及验收见 [访问规则重载后续记录](access-file-reload.md)，本文件下方及前一安装阶段的旧哈希继续保留历史语境。

## 本轮改动

| 平台/后端 | 工作流范围 | SQLite | 关键验收 |
| --- | --- | --- | --- |
| Linux epoll | 从仅有设置故障夹具提升为与 io_uring 共用完整 Linux job | BUNDLED | 33 项发布必跑、HTTP/TLS、管理安全、缓存重启、旧 Go 等独立步骤；设置发布故障/启动恢复仅在此行运行。 |
| Linux io_uring | 保留完整 job，改为 matrix 行 | SYSTEM | 同一套 33 项发布必跑与原有独立步骤。 |
| Windows IOCP / VS 2022 | 新增完整原生构建，原独立 ASan job 保留 | BUNDLED | 30 项跨平台必跑，CI 启用 portable 后为 32 项，包含 HTTP/TLS；干净安装和依赖清单。 |

两个 Linux 后端独立构建目录、产物名和安装目录，`fail-fast: false` 保留另一后端结果。三行都在构建前、验收后检查递归源码状态并保存清单；未初始化、提交号不符、未提交/未跟踪输入、已知遮蔽生成头文件的本地残留均阻断正式交付。

本机实测将 HTTP/TLS 两项并入统一发布入口，Linux 每后端为 35 项；工作流保持 33 项和独立服务步骤，就这 35 项而言覆盖相同，但不能把计数混加，也不代表本机执行了 job 中其余全部步骤。

## 发布验收入口

`test/ci_release_regression.py` 复用同一关键集合，IOCP 仅排除三项 Linux 专有测试：`socket_clock_regression`、`header_clock`、`idle_reclaim`。不因为本机缺 h2 或 OpenSSL CLI 而删掉 `body_budget`、`io_budget`。

- 配置前明确必需工具。Windows 脚本接受独立 Python、OpenSSL CLI、SQLite provider 和空安装目录，默认继续支持外部 SDK；CI 则显式 BUNDLED。
- CTest 列表必须包含每项且未禁用，所有服务类测试必须引用本次构建的二进制。
- 干净临时安装核对主程序/模块/SDK/管理资源，拒绝混入测试夹具或原生包中的 Vue 页面；安装主程序必须逐字节等于构建产物，SDK 与实际 `-v` 后端均匹配期望。
- JUnit 必须逐项 `status=run`，不能跳过、失败、缺项或重复。执行前清除旧报告，防止失败留下可误读的上一轮绿灯。
- Windows 最终安装目录必须不存在或为空，不递归删除已有产物。CI 保存 `Testing/` 和干净安装包，便于定位同次验证的结果和二进制。

发布门禁负对照当前 8 项，覆盖漏测、错误二进制、禁用、跳过、重复、丢失模块/SDK、测试/Vue 产物污染、实际后端错配、共享测试集合被污染及预检失败遗留旧绿灯；工作流契约当前 9 项，包含矩阵和 IOCP 缺项/忽略失败等变异控制。Windows 多命令步骤逐条检查退出码，避免前一项失败被后续成功掩盖。

## Windows 依赖来源

`deps/windows-ci.json` 固定 vcpkg `20cea6e1fcc975e6c3cc4dc406b8030e12bcbe31`，triplet 为 `x64-windows-static-md`，五个包为 OpenSSL、PCRE2、zlib、Brotli、zstd。该提交对应本机已安装且 tracked 文件干净的树；本机请求包核对为 3.5.10、10.49#3、1.4、1.2.1、1.6.0。

`tools/prepare-windows-ci.ps1` 在独立目录检出固定提交并安装，不从 runner 预装 vcpkg 的浮动端口推测版本，不套用仓库旧 OpenSSL 覆盖端口。已有目录版本不符或 tracked 文件改动则拒绝，保存工具与 installed status 哈希。此轮本机复用已安装包验证准备入口，尚未从网络完整重编这五个依赖，不能写成已完成全新 runner 验收。

本机完整 Windows 构建沿用 `deps/windows-x64`，对其五个关键头文件和七个静态库逐项与上述固定 vcpkg 安装目录比对，SHA-256 全部一致；不因此推断目录内未比对文件或整个环境完全相同。实际负对照确认已有非空安装目录被拒绝，错误 vcpkg 提交在 bootstrap/install 前被拒绝。

测试用 OpenSSL CLI 可能与链接库版本不同，只用于测试证书生成。`--dependencies` 和实际原生清单记录链接库/SQLite，而非拿 CLI 版本代表产品。

## 源码追溯边界

`tools/source_inventory.py` 递归读取每个仓库的 HEAD、父 gitlink、状态和工作差异哈希；未跟踪输入另存内容哈希，已知生成头残留会被标记。正式 `--require-clean` 不接受脏或不完整递归检出；先写失败证据再返回非零。输出不得覆盖 tracked 源码或通过硬链接覆盖输入。

10 项真实临时 Git 仓库测试验证干净路径、未跟踪/未提交/暂存修改、gitlink 错配、未初始化模块、已忽略的遮蔽头文件、硬链接保护和忽略构建目录中的清单更新。即使父仓库配置 `submodule.*.ignore=all`，也必须递归拒绝子模块和嵌套子模块的修改。测试中的提交仅发生在一次性夹具仓库，未提交项目代码。

它不是完整构建证明、签名供应链证明或所有编译输入的 SBOM：不会证明远端提交可达、文件在整个编译期间未被改动，也不覆盖全部忽略文件、环境变量和系统工具。Git HEAD 相同不等于二进制必然逐位相同，`src/main.cpp` 仍包含 `__DATE__/__TIME__`，构建路径、工具链、PDB 和系统库也会影响产物。

当前父仓库和 `khttpd` 的累计修复尚未提交，`kasync/libucontext` 也未在此本机工作区初始化；因此实际候选的严格源码门禁按预期失败并保留清单。没有为使它通过自动提交、初始化项目子模块或改远端。正式下一步仍是经确认提交/推送子模块及父仓库，再从全新递归检出运行三平台 CI。

## 本机验证

| 项目 | 最终结果 | 边界 |
| --- | --- | --- |
| Windows IOCP | 32/32，355.31 秒 | 最终版 Windows 脚本完成全部目标构建、临时安装、HTTP/TLS、原生清单和全新最终目录安装；此前一轮 32/32、354.46 秒另存。 |
| Linux epoll | 35/35，401.29 秒 | BUNDLED SQLite 3.55.0；统一入口含 HTTP/TLS、干净临时安装、当前二进制及 SDK/实际后端核对。 |
| Linux io_uring | 35/35，398.78 秒 | SYSTEM SQLite 3.45.1；与 epoll 相同的统一验收集合。 |
| 门禁/工作流/源码工具 | Windows、Linux 分别为 8/8、9/9、10/10 | 独立自检，不并入上方 CTest 数量，不代表远端 job 已运行。 |
| PowerShell/差异检查 | 通过 | 两个脚本解析通过；tracked 差异的空白检查排除四个原样保留的上游 SQLite 文件。 |

两套 Linux 首轮各为 33/35，失败的 `body_budget` 和 `test_kangle_http_protocol` 均报 `ModuleNotFoundError: h2`：启动门禁时未继承本机独立安装模块的 `PYTHONPATH`。保留首轮失败 XML，明确补齐环境后重跑完整集合，才得到上表的 35/35；没有删测试、放宽断言或把单项复跑拼成完整通过。GitHub 工作流则显式准备独立 venv，并在 CMake 指定其中的 Python。

本机证据归档在原主工作区 `.workbuddy/r8-evidence-2027-01-02/`：`windows-required.xml`、`epoll-required.xml`、`iouring-required.xml`，对应 `*-LastTest.log`、三份 `*-native-dependencies.json`、Windows SDK 清单及两份 `*-initial-missing-h2.xml`。实际脏候选的严格源码拒绝证据为 `source-working.json` 和 `source-working.log`，不将其记为正式源码门禁通过。完整诊断目录继续保留在各构建目录的 `Testing/`。

| 受测主程序 | SHA-256 |
| --- | --- |
| Windows IOCP | `73965e6012aeaa181970062c4207254ba217d561ef1517a478257908b9a7c276` |
| Linux epoll | `e65064f335ae463ffd3789e097c6bae9a18213ad67c35ef0aef04d3cfa55b0f4` |
| Linux io_uring | `68541f69dcea769bbc7d0ea3232290e2f57084d80b092a4139bf6343040f6767` |

本轮没有改产品源码，主程序哈希与上一轮 [头部计时修复](header-monotonic-clock.md) 相同；三份原生清单已重新采集。最终 Windows 安装副本为 `.workbuddy/r8-iocp-final-install`，逐字节核对主程序与受测产物一致，不是生产安装目录。

## 正式交付待办

1. 先审阅累计变更，确认后提交并推送 `khttpd` 修复，再更新父仓库 gitlink 及累计修复，保留原主工作区无关改动。
2. 从全新递归检出运行三行原生 CI，确认固定依赖可以在全新 runner 准备、前后源码门禁通过，并留存同次安装包与测试证据。
3. 通过独立安装/回滚及业务验收后再决定生产升级。主程序与 SQLite 模块需配套；配置首次加载失败的行为变化仍需确认。

尚未运行远端 GitHub Actions、从全新递归项目检出构建或证明位级可复现；R8 的本地脚本与验证已推进，但不能记为正式交付全部完成。

本轮没有执行旧 Go 全套、全服务 sanitizer、PHP 过载/回收、24 小时长稳或生产式安装/回滚演练。工作流声明的测试步骤与实际本机验证分开记录，R4 生产容量采样及业务确认继续待办。
