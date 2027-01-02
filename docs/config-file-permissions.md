# R3 Configuration File Permissions

实施日期：2027-01-02，UTC+8。

状态：在隔离分支 `codex/sqlite-reload-guard-20270102` 完成，累计包含 R1、R2；未提交、推送或部署。原主工作区业务代码及生产环境未改动。

后续累计候选已完成 R5，见 [管理请求预算隔离](G:/github/kangle/.workbuddy/merge-pr1/docs/management-rate-budgets.md)。下文保留 R3 阶段的验证、待办和产物哈希，不代表最新累计候选。

## 问题与修复

旧候选的真实保存负对照已复现两类问题：Linux 私有管理员扩展配置从 `0600` 变成 `0644`；Windows 自定义 DACL 被默认私有 ACL 或目录继承 ACL 替换。

共享的 [KConfigFileSecurity.h](G:/github/kangle/.workbuddy/merge-pr1/include/KConfigFileSecurity.h) 现在负责配置暂存：

- 独占创建临时文件，通过同一个打开的句柄写入，不再预创建后按路径重新打开。已有临时文件、目录、符号链接或硬链接不会被此辅助函数截断或跟随。
- 写入时先使用 `0600` 或受保护私有 DACL。新文件保留私有默认值；已有文件在发布前复制并验证原有访问控制。
- Linux 保留 mode、UID/GID、POSIX access ACL；清除临时文件从目录继承、但原文件没有的 ACL。所有者不同时通过句柄设置，不统一改为 root。权限、所有权或 ACL 设置失败就清理临时文件并拒绝保存。
- Windows 保留 owner、primary group、DACL 中逐项 ACE 和 DACL 继承保护位，并在写入句柄上重新读取验证。系统可能更新自动继承完成/请求记账标志，不改变访问授权；测试仅忽略这两个记账标志。
- 内容和权限处理完成后同步文件数据，再交由原有重命名发布逻辑处理。没有修改恢复日志格式或 R1 的提交顺序。

[KConfigTree.cpp](G:/github/kangle/.workbuddy/merge-pr1/src/KConfigTree.cpp) 的普通文件保存、设置页暂存、撤销及启动恢复共用该逻辑。默认配置按实际发布目标读取权限。外层会移除遗留 `.tmp` 目录项再独占创建；若其间有其他写入者占名，创建失败，不向占名文件写入。

这项修复保证不因这些保存路径放宽原权限，不会自动修正原本就过宽的现有配置权限。部署时仍需独立检查敏感文件及上级目录。

## 验证

| 范围 | 结果 |
| --- | --- |
| Windows MSVC、IOCP、RelWithDebInfo | 20/20 关键 CTest 通过。 |
| Linux epoll、RelWithDebInfo | 同组 20/20 通过。 |
| Linux io_uring、保留断言构建 | 干净安装、SDK/后端及测试产物隔离检查、25/25 必跑测试通过。 |
| Linux 发布故障与发行候选恢复 | 2/2 CTest，每项 17 组保存/恢复场景，验证原内容及 mode、UID/GID、ACL。 |
| Linux 本机 root 所有权专项 | 2/2；临时配置设为 UID/GID 65534 后真实保存、重载及重启保留原所有者；独立子进程降为 65534 后无法保留 root 所有权，保存失败且旧文件不变。未修改生产或系统账户配置。 |
| HTTP/TLS 服务集成 | 2/2 通过。 |
| 首次密码流程 | Windows、Linux 各 15 次真实 HTTP 检查通过。 |
| 静态与补丁检查 | Linux 辅助程序 `-Wall -Wextra -Werror` 检查及 `git diff --check` 通过。 |

新增 `config_file_security`、`config_permissions`，并加入 Linux 发布必跑集合，由 R1 阶段的 23 项增至 25 项。测试范围包括：

- `0600`、`0640`、非默认组、命名用户 ACL、新私有文件和目录默认 ACL。
- Windows 受保护/继承 DACL、显式拒绝 ACE；正常保存及第二个替换失败后的撤销保持访问控制。
- 主配置、含管理员节点的扩展配置、多文件日志保存，暂存失败、重载及重启。
- 已占用临时文件、目录、符号链接和硬链接；目标链接、悬空链接、目录与 FIFO 均拒绝，不截断其他文件。
- 已有故障工程中的提交中断、撤销失败、恢复中断及外部内容编辑拒绝；新增暂存文件和恢复后权限断言。故障注入仅存在于独立测试程序，不进入正常安装产物。

证据：

- [Windows 20 项](G:/github/kangle/.workbuddy/config-security-windows.xml)
- [Linux epoll 20 项](G:/github/kangle/.workbuddy/config-security-linux-epoll.xml)
- [Linux io_uring 25 项](G:/github/kangle/.workbuddy/config-security-linux-iouring.xml)
- [Linux 发布和恢复](G:/github/kangle/.workbuddy/config-security-linux-faults.xml)
- [Linux 所有权专项](G:/github/kangle/.workbuddy/config-security-linux-ownership.xml)
- [HTTP/TLS 集成](G:/github/kangle/.workbuddy/config-security-linux-services.xml)

## 累计候选

以下为累计 R1 + R2 + R3 的本地候选，不是生产产物。SQLite 模块仍须按 [R2 配套要求](G:/github/kangle/.workbuddy/merge-pr1/docs/sqlite-reload-guard.md) 交付，模块未在本轮修改。

| 主程序 | SHA-256 |
| --- | --- |
| Windows IOCP | `911a2f734786b06b2007d6911f40f7090eb8aecb1af428a9a704b6f91ba0f6dd` |
| Linux io_uring | `02a1012c8e7bbcf219bbe5d4591e8328c5d8a07d9aeeea682063492a981c5529` |
| Linux epoll | `25019ef373ff63e2beafc8b629e92d0a64b94231c40234ec94564a53c947dbac` |

## 边界与下一步

- 没有运行全量 CTest、全服务 sanitizer、历史二进制回滚、生产负载或长稳测试；文件同步不构成断电后目录项和多文件提交必然持久化的证明。
- macOS 提供原生 ACL 复制分支但未构建实测；其他未实现 ACL 的平台拒绝配置写入，不静默丢弃权限。Linux 本轮在 WSL 本地 Linux 文件系统验证，不代表 NFS/CIFS、无 POSIX 权限文件系统或所有容器挂载行为已验收。
- 不复制 Windows SACL、强制完整性标签、SELinux/Smack 标签、文件 capabilities、其他扩展属性、备用数据流等元数据；有这些部署要求时须补独立支持与验收。
- 写入句柄独占创建消除了原先重新打开临时路径的写穿窗口，但发布仍按路径重命名。此处不是对恶意写入者可改名/替换整个父目录的全面防护，也没有给外部编辑器建立跨进程事务或锁。系统配置目录应保持管理员控制；站点用户可写目录仍有原有信任边界。
- R1 之外的通用配置接口没有因此全部获得事务语义；共享文件写入权限修复与运行时事务是两项不同保证。

下一轮优先处理 R5 管理请求预算隔离，继续离线开发和三后端回归。R4 生产 PHP 总内存/并发预算仍需结合新的只读采样及业务确认，不能据历史快照直接改线上限额。
