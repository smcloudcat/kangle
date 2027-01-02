# 安装包、启动拒绝与历史回退验收

日期：2027-01-02，UTC+8。基于 `.workbuddy/merge-pr1` 的累计未提交候选实施。未提交、推送、连接生产或部署，也未覆盖已有安装包；保留前期 R8 证据。

后续交付前复查又修复了站点访问文件重载结果及空规则残留问题，最新候选另外暂存并重跑安装验收，详见 [访问规则重载记录](access-file-reload.md)。下文表格和 `r8-install-*-candidate` 对应本安装阶段，不能代替后续候选的新哈希及验收。

## 新发现与修复

安装目录中的 `vhs_sqlite` 损坏后，前期候选仍可能部分启动：`on_begin_parse()` 忽略 `vhd.parse_config()` 的失败，未启用的数据库源随后被跳过，整体配置加载被误判成功。

修复前 Windows 负对照明确记录：进程 15 秒后仍运行，当前 PID 已记录 `Start success`，文件站点返回 200，数据库站点返回 400。Linux 两后端初次演练同样在等待失败退出时超时，但没有独立留存其就绪标记和 HTTP 诊断，不能混称三平台均取得同一份证据。

`src/KConfig.cpp` 现在将插件配置失败返回给既有配置加载通道，复用 R2 的首次加载失败退出策略；不另建启动状态机，不修改数据库格式或模块 ABI。影响的是首次加载：显式配置了数据库却无法初始化时，不再接受只有部分站点启动的状态。不是热切换驱动的新功能，也不是所有第三方插件错误的完整验证。

新增安装验收覆盖七种失败：插件损坏、插件缺失、可加载但缺少数据库导出的 webdav 模块、空 driver、空 dbname，以及旧式嵌套配置中的插件损坏和空 dbname。每种要求非零退出、记录配置加载失败且不记录当前 PID 就绪。合法 `<vhs><vh_database>` 配置另作正对照，必须正常启动并提供全部站点。

## 验收入口

```text
python -B test/install_rollback_regression.py <candidate-package> --selector epoll
python -B test/install_rollback_regression.py <candidate-package> --previous-package <previous-package> --selector epoll
```

Windows 使用 `--selector iocp`，io_uring 使用 `--selector iouring`。输入为完整 CMake 安装包，不是单个二进制。没有指定历史包时结果明确标为 `same-package-reinstall`；指定时必须是不同路径、主程序哈希也不同，才标为 `historical-package-rollback`。Python 优化模式被拒绝。

脚本仅在新建临时根目录和随机 loopback 端口中运行。切换配套 `bin/`、`webadmin/`、`include/` 及默认配置模板，不复用源码中的管理页面冒充安装资源；输入包逐文件哈希核对，演练后再次确认没有被修改。进程按平台正常停止，失败时也清理本次子进程。

历史包模式的八个阶段：

1. 旧包初次启动，检查设置、文件站点、两个数据库站点及别名。
2. 新包启动，真实设置暂存失败不得生效；随后成功保存跨文件设置，修改数据库站点目录并单站重载。
3. 回退完整旧包，保留已接受的配置、数据库数据和站点响应，不让旧版执行新的配置保存。
4. 再次升级新包，验证配置、数据及私有权限仍在。
5. 破坏临时副本中的 SQLite 模块，要求新包拒绝启动且不改配置、数据库。
6. 从该失败状态直接回退旧包，验证当前已接受的数据，不先恢复备份掩盖问题。
7. 停机恢复原配置和 SQLite 备份后启动旧包，验证原始设置、站点及数据库完整性。
8. 备份恢复后再次启动新包，验证重新升级。

每次成功启动核对未知配置属性、Linux mode/UID/GID/POSIX ACL 或 Windows owner/group/DACL/保护位。Windows 配置使用显式拒绝原位写入的私有 DACL；夹具通过带相同权限的临时文件替换来恢复。数据库需要原位写入，Windows 保留并核对其原 ACL，不错误套用只适合替换保存测试的拒写规则。SQLite 备份通过标准 backup API 生成和恢复，服务停止后操作。

脚本在替换前拒绝自身夹具内的待恢复事务或暂存文件。假日志只用于验证夹具的回退保护，绝不带着它启动服务，也不删除真实服务的日志。**这不是安装在生产机器上的自动回退保护。** 真实事务中断恢复另外使用已有故障注入服务验证。

## 本地结果

| 验收 | IOCP | epoll | io_uring |
| --- | --- | --- | --- |
| 不同历史包的完整回退、失败启动后回退、备份恢复 | 175 次计数检查通过 | 175 次计数检查通过 | 175 次计数检查通过 |
| 当前包重装、启动拒绝与兼容正对照 | 175 次计数检查通过 | 175 次计数检查通过 | 175 次计数检查通过 |
| 修复后累计发布门禁，含 HTTP/TLS 和干净安装 | 32/32，355.19 秒 | 35/35，390.48 秒 | 35/35，389.42 秒 |

计数检查以外还有共享权限辅助断言，不把 175 当成完整项目测试数量。安装验收独立运行，不加入或重复计算上方 CTest 数量。Windows、Linux 的工作流契约分别 10/10 通过，包含缺失、提前执行、忽略失败、条件跳过、错误包/后端、管道掩盖失败等负对照。

Linux epoll 另完成 17 个设置发布/恢复故障场景；其中三种中断点、三个设置页共 9 次实际执行“正常候选恢复 -> 历史二进制 -> 正常候选”。它验证先恢复事务再回退，但只切换该专项所需的主程序，不冒充完整包切换；完整配套产物由上面的安装演练验证。

CI 三行均在安装包暂存后新增强制同包验收并保留日志；Linux 显式 bash 保留管道失败，Windows 检查 Python 退出码。CI 没有自动下载、选择历史版本，不把同包重装称为历史回退。此次未运行远端 Actions。

### 受测产物

历史包是本机保留的测试安装包，不是生产服务器当前安装包。Windows 为 `.workbuddy/merge-pr1-windows/install`；WSL 为 `/home/yunca/kangle-stage4-o9ljYS/sdk-epoll`、`sdk-io_uring`。

| 平台 | 候选主程序 SHA-256 | 历史主程序 SHA-256 |
| --- | --- | --- |
| IOCP | `c89634e44aca1d4452fdb514578b62f423329cd39a82dbbd07dfb008c1dd28e4` | `65289682b4ca84efce1f9a61a153dbcb84b8ad785fb8f9aa0e967eb6ee2c6481` |
| epoll | `ccf2d930f4978187ccef77a6285be5a4bdbe1d8fc04bcaf012087d543a493af2` | `2d90fc6ec3932735f0037af33be031b0efba943f917177435815aedb276834db` |
| io_uring | `63b5a1b94719a2e7b2267dfbdb80d30424df28fa513e4677619f10e7e2f06216` | `b24fca8a1a45b7ec99a9865424dad638361439852b978428300bdfe28de622ef` |

新候选安装副本：Windows `.workbuddy/r8-install-iocp-candidate`；WSL `r8-install-epoll-candidate`、`r8-install-iouring-candidate` 位于同一临时构建父目录。前期 R8 的 `r8-iocp-final-install` 保留原样，不再代表这次源码修复后的程序。

证据位于原主工作区 `.workbuddy/r8-evidence-2027-01-02/`：

- `*-installed-historical-verified.log`、`*-installed-reinstall-verified.log`：六组最终 175 次检查，RESULT 含后端、模式、阶段、主程序/模块哈希及兼容正对照。
- `windows-installed-required.xml`、`epoll-installed-required.xml`、`iouring-installed-required.xml` 和对应 `*-installed-LastTest.log`：本次完整发布门禁。
- `*-installed-native-dependencies.json`：三份重新采集的原生清单；主程序哈希与安装验收一致。
- `windows-installed-prefixed-failure.log`：修复前明确复现，不当作最终通过证据。
- `epoll-recovery-historical.log`、`*-installed-workflow-contract.log`：恢复专项及 Windows/Linux 契约。
- `source-installed-working.json/log`：累计未提交候选被严格源码门禁拒绝，预期如此，不计为正式源码验收成功。

## 剩余边界

只验证上述保留历史包和基础站点数据库，没有验证任意旧版本、生产配置/数据、外部插件、PHP 负载、旧版管理写入、新 SQLite 特性/表结构迁移、断电、零停机切换或任意文件系统安全标签。夹具的文件替换和备份恢复不是可直接部署的升级工具，不支持输入包中的符号链接。

正式交付仍需审阅累计变更，经确认提交/推送子模块和父仓库后，从全新递归检出运行三行 CI。当前 `khttpd` 未提交、嵌套子模块未初始化，严格源码门禁继续拒绝；此次本地通过不能替代。生产操作还需单独确认备份、业务验收和回退窗口，R4 的 PHP 容量新采样继续待办。
