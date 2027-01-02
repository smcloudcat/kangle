# 设置保存事务补齐

日期：2027-01-02。基于 `fa03795073cbcd0d065d9b81a4614e81d8974df5` 及上一轮 R2 本地修复，继续在隔离分支 `codex/sqlite-reload-guard-20270102` 实施。尚未提交、推送或部署，没有连接生产服务器或覆盖原主工作区的代码。

后续累计候选已完成 R3，见 [配置文件权限实施与验证](G:/github/kangle/.workbuddy/merge-pr1/docs/config-file-permissions.md)。下文保留 R1 阶段的验证、待办和产物哈希，不代表后续候选仍有相同文件权限缺陷。

## 修复范围

R1 的直接复现是缓存保存失败后，磁盘仍为 `16M`，运行时却变成 `32M`；随后一次无关的 I/O 保存还能把被拒绝的值写入磁盘。本轮先用新增服务测试在修改前的 R2 候选程序上复现，断言失败为 `rejected page 1 changed runtime`，再实施修复。

本轮让以下入口复用已有 `update_settings_locked` 事务，不另外实现一套持久化机制：

| 入口 | 本轮改动 |
| --- | --- |
| 缓存 `item=1` | 克隆后合并允许编辑的缓存属性，发布完成后才通知运行时。 |
| 日志 `item=2` | 访问日志、处理器、并发数和日志属性合并成一次提交，不再逐节点修改及保存。 |
| 其他设置 `item=5` | 压缩、主机名、PATH_INFO、受构建选项支持的布尔项及防火墙时间一并提交。 |
| 管理员 `item=6` | 无密码时只合并 IP/Host 策略；有密码时先保护凭据，再提交明确允许的字段。 |
| WHM `change_admin_password` | 保留原有参数和凭据处理方式，改用同一事务保存；成功后才清除首次密码提醒。 |

原来已接入事务的 `item=0/3/4` 保持原路径。七个设置页现在都提供 `config_revision`；同一页面并发修改只能有一个版本获胜，无变化保存不改文件或版本，旧客户端省略版本号仍可使用。显式提交旧版本时，WHM 返回业务状态 `409`，原生页面显示冲突错误。

## 提交语义

1. 持有配置锁，在克隆的 XML 上合并允许的字段，保留未编辑属性、子节点和实际文件所有者。
2. 沿用已有磁盘变更检查，将所有目标文件写入完整临时文件。
3. 多文件提交先发布已有 `KST1` 恢复日志，再按序替换文件。
4. 全部发布并完成恢复日志清理后，才更新配置树和触发运行时回调。
5. 暂存、替换或提交失败时，沿用已有撤销和恢复策略；正常撤销不改变运行时，后续无关保存不会带入被拒绝的字段。

**回滚失败不是“所有值均未生效”。** 如果部分文件已经发布且无法撤销，现有机制会将仍留在磁盘的版本反映到运行时，明确返回 `partial save`，禁止继续保存和重载，并要求检查文件、重启完成恢复。测试已覆盖该状态下四个新增页面均被阻止，恢复日志保留，重启恢复原始字节。

没有改变恢复日志格式，也没有宣称断电下的文件系统持久性。故障测试使用明确的进程退出和文件操作失败，不等同于模拟整机掉电或存储设备写缓存失效。

## 兼容细节

- 不再把整个请求参数集合直接写入 XML；`item`、`config_revision`、未知参数以及客户端自报的 `crypt` 不进入对应配置节点。凭据的存储类型仍由服务端确定。
- 部分 WHM 请求中省略的字段保持原值；明确发送的空字符串仍可用于清空支持的文本或策略字段。
- 原生表单中未勾选的复选框没有请求字段，仍按关闭处理；通过明确的原生入口标志与 WHM 部分更新区分，避免清掉 WHM 未编辑的布尔设置。
- 管理员策略更新保留密码、认证类型、隐藏属性和未来扩展属性，不再从运行时拼出整个管理员节点后替换。实际密码保存失败时旧凭据仍有效，成功后才改变认证及首次密码提醒状态。
- 清空 Host 策略使用与已解析 XML 一致的空字符串表示，避免空值相等却重复改写文件或让无变化保存失效。
- 独立改密接口补齐事务冲突及部分保存的错误映射，不再将这两类状态报告为未知错误。

## 验证结果

| 环境或检查 | 结果 |
| --- | --- |
| Windows MSVC / IOCP / RelWithDebInfo | 18/18 项选定 CTest 通过，约 114 秒。 |
| Linux GCC / epoll / RelWithDebInfo | 同组 18/18 项通过，约 99 秒。 |
| Linux GCC / io_uring / assertions-on | 干净安装及 23/23 项发布门禁通过，约 206 秒。 |
| Linux io_uring HTTP/TLS 集成 | `test_kangle`、`test_kangle_http_protocol`，2/2 通过。 |
| Linux 独立故障与正常候选恢复 | `settings_publish_faults`、`settings_release_recovery`，2/2 通过。 |
| 首次密码提醒与轮换 | Windows、Linux epoll 各 15 次真实 HTTP 检查通过。 |
| WHM 分发及请求策略 | 3/3 通过。 |
| CI 依赖顺序及负对照 | 4/4 通过。 |
| Windows/Linux 源码镜像 | 累计 22 个改动代码及测试文件的文本一致，仅忽略 CRLF/LF。 |
| 补丁格式 | `git diff --check` 通过。 |

### 新增事务回归

[settings_transaction_regression.py](G:/github/kangle/.workbuddy/merge-pr1/test/settings_transaction_regression.py) 使用随机本机端口、临时服务根目录、真实认证和 CSRF：

- 四个新增页面分别覆盖原生和 WHM 暂存失败，磁盘逐字节不变、运行时不变、随后无关保存及重载不带入被拒绝的值。
- Windows 另用不允许删除共享的打开文件制造真实替换失败，覆盖首个替换失败及第二个替换失败后的撤销，验证临时文件和恢复日志清理。
- 两个改密入口保存失败后，原有认证仍可读写；实际轮换成功后新密码生效、旧密码拒绝、磁盘不含提交的明文密码。
- 四个页面分别执行双线程同版本竞争、旧原生表单拒绝及其他页面版本不变的检查。
- 无变化保存、空策略、隐藏属性保留、字段白名单、部分更新、原生复选框关闭、重载、重启、重启前旧版本拒绝均有对照。

### 发布与恢复故障

[config_publish_regression.py](G:/github/kangle/.workbuddy/merge-pr1/test/config_publish_regression.py) 扩展既有独立 Linux 故障工程，不向正常程序增加环境变量故障开关：

- 原 I/O、多文件日志、多文件其他设置三组，各覆盖第一次发布后退出、全部发布后退出、撤销失败、提交日志清理失败、恢复中断及外部编辑拒绝。
- 缓存和管理员分别覆盖单文件替换失败及正常候选重启后保持原值。
- 每轮共 17 组保存/恢复场景，分别由故障程序自身恢复、独立正常 epoll 候选程序恢复执行一遍。
- 本轮没有使用 `--rollback-to` 运行历史二进制回退演练。不能用上述测试代替部署前的历史版本兼容验收。

`settings_transaction` 已加入 `ci_release_regression.py` 必跑集合，发布门禁由上一轮 22 项增至 23 项。上述为本地运行结果，不等于远端 CI 已执行。

### 证据与产物

- [Windows 18 项](G:/github/kangle/.workbuddy/settings-transaction-windows.xml)
- [Linux epoll 18 项](G:/github/kangle/.workbuddy/settings-transaction-linux-epoll.xml)
- [Linux io_uring 23 项](G:/github/kangle/.workbuddy/settings-transaction-linux-iouring.xml)
- [Linux 发布及恢复故障](G:/github/kangle/.workbuddy/settings-transaction-linux-faults.xml)
- [HTTP/TLS 集成](G:/github/kangle/.workbuddy/settings-transaction-linux-services.xml)

以下是累计 R1 + R2 的本地候选主程序，不是线上产物；SQLite 模块仍需按 [R2 配套升级要求](G:/github/kangle/.workbuddy/merge-pr1/docs/sqlite-reload-guard.md) 一同交付。

| 主程序 | SHA-256 |
| --- | --- |
| Windows IOCP | `c940d264d98a988159ec8da6593d626863e3c63c979de2b781fcb1f59b7cac5e` |
| Linux io_uring | `1a1ad64a749ee18afbc776e0e741bc5d66ba8a5b49eb234fa83a42a0edd935c0` |
| Linux epoll | `4009fbb2e3d3f7d689dcf2631076aa869e26594a6158d7fa9a7f1438af074b4a` |

## 未覆盖边界

- R3 扩展配置权限保存问题仍待处理。本轮没有修改临时文件的 mode、owner/group 或 ACL 处理，不应将事务通过理解成敏感扩展文件已安全交付。
- 没有把通用 `kconfig::update/remove/move_down/rename_table`、站点配置或访问规则等其他写入接口全部改造为事务。它们需要按入口另行审计；本轮完成的是设置页剩余入口及独立管理员改密接口的 R1 范围。
- 事务沿用原有文件变更检测、恢复日志和撤销机制，没有改造为外部进程也参与的分布式锁或全局配置数据库。
- 未运行全量 CTest、完整 sanitizer、历史二进制回滚、生产负载和长稳测试，没有部署或重启生产服务。

下一步处理 R3：先补配置文件权限、所有权及失败恢复的回归，再调整临时文件创建和发布策略。
