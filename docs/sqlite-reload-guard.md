# SQLite 站点重载保活修复

日期：2027-01-02。基于已合并版本 `fa03795073cbcd0d065d9b81a4614e81d8974df5`，在本地隔离分支 `codex/sqlite-reload-guard-20270102` 实施。尚未提交、推送或部署。

本文件保留 R2 初始阶段的测试及产物身份。后续安装演练发现：插件本身加载/配置失败尚未传给整体配置加载，原有读取故障用例没有覆盖该路径。该缺口已另行修复，补七组启动拒绝、合法旧式配置正对照及三后端安装回退验证，见 [后续安装验收记录](installed-package-rollback.md)。不要将下文原阶段的“首次失败退出”概括成当时已覆盖所有插件初始化失败。

## 修复范围

1. SQLite 读取区分 `SQLITE_ROW`、`SQLITE_DONE` 与错误；BUSY、LOCKED、IOERR、CORRUPT 不再被新宿主当作空结果。
2. 枚举所有站点名称成功后，才交给配置树加载。中途失败不发布已经读到的前缀，不意外删除未枚举到的旧站点。
3. 单站主记录或附加绑定读取失败时，不替换正在服务的配置。正常空结果与真实删除仍然生效。
4. 配置重载区分成功、不存在和失败。WHM 不再把单站读取失败自动转换成可能命中缓存的全量重载；只有不存在的站点条目继续采用原有发现逻辑。
5. WHM 在读取失败时返回失败业务状态；原生 `/reload` 读取失败返回 HTTP 503，不存在返回 404，成功仍为 204。
6. 首次配置加载失败时非零退出，不记录 `Start success`，避免没有完整启动却报告就绪。

全量重载不是所有配置源的统一事务。数据库枚举失败不发布该次枚举的前缀；单个配置加载失败保留该配置的旧版本，但其他成功加载的配置仍可能更新。接口失败不能解释为整个项目所有配置都已回滚。

## 接口与兼容

[vh_module.h](G:/github/kangle/.workbuddy/merge-pr1/include/vh_module.h:16) 增加 `KGL_VH_VERSION_QUERY_ERRORS=3` 的宿主能力约定：

| query 返回 | 含义 |
| --- | --- |
| 正数 | 一行数据，继续使用原有回调填写字段 |
| 0 | 查询正常结束 |
| 负数 | 读取失败，仅可返回给声明支持版本 3 或更高的宿主 |

没有改变 `vh_module` 结构体布局、原有函数指针签名或 `KVirtualHostData::next()` 的 bool 虚函数签名。新增 SQLite 具体类的非虚 `step()` 方法传递原始状态。

新版 SQLite 模块面对旧版宿主仍返回旧的 0/正数约定，避免负数被旧宿主当作数据行。**这只是兼容保护，不代表旧宿主已获得保活修复。必须配套升级主程序和 `vhs_sqlite` 模块。** 新宿主搭配旧模块同样无法识别已被旧模块折叠为 0 的错误。

版本 0、1、2、3、4 的返回值协商已做单元验证；第三方数据库驱动若严格限定 `vhi_version==2` 或另有返回约定，仍需单独兼容测试，不能据此宣称所有外部插件都已验收。

## 行为变化

- 重载遇到配置读取或解析失败，保留能保留的旧配置，但管理调用不再返回虚假的成功。已有自动化脚本应检查 HTTP 状态以及 WHM JSON 的业务状态，不能只看 HTTP 200。
- 热重载测试原来对损坏 XML 仍期望成功，现已改为期望失败，同时继续验证业务连接、旧站点及监听保持可用。
- 首次启动若数据库或其他配置源加载失败，现在明确失败退出。部署前应验证主配置、扩展配置及数据库，不再依赖部分加载也被报告为成功的行为。
- 没有改变数据库表结构、站点额度、密码数据或线上配置，没有升级 SQLite 库版本。此修复不替代其他配置事务或文件权限问题的处理。

## 验证结果

| 环境或检查 | 结果 |
| --- | --- |
| 修复前负对照 | 两项新增回归均失败：错误被当作结束，重载仍报告成功 |
| Windows MSVC / IOCP / RelWithDebInfo | 14/14 项选定 CTest 通过，约 92 秒 |
| Linux GCC / epoll / RelWithDebInfo | 14/14 项选定 CTest 通过，约 76 秒 |
| Linux GCC / io_uring / assertions-on | 干净安装通过，22/22 项发布门禁通过，约 195 秒 |
| Linux io_uring 服务与协议集成 | `test_kangle`、`test_kangle_http_protocol`，2/2 通过 |
| WHM 策略、分发及请求回归 | 3/3 通过 |
| CI 依赖顺序与负对照 | 4/4 通过 |
| Windows/Linux 源码镜像 | 16 个改动源码及测试文件的文本一致，仅忽略 CRLF/LF |

`vhs_sqlite_results` 完成 172 次断言检查：正常行、空结果、四种错误的首行/中途失败、版本协商和旧 bool 接口。断言使用显式失败退出，不依赖 Release 下会关闭的 C++ `assert`。

`vhs_sqlite_reload` 每套环境覆盖 32 组运行时读取错误，分别验证 WHM 与原生接口失败、旧站点和别名保持 200、文件型对照站点正常，以及移除故障后的重试恢复。另有前缀扫描不发布修改/删除、真实空绑定与删除生效、三条路径首次启动失败且无就绪标记等对照。

故障适配只编入独立的 `vhs_sqlite_fault_fixture` 测试模块，不进入正常模块或安装包。`ci_release_regression.py` 已将两项新测试列为必跑，并检查安装目录不含该故障模块。本地通过不等于已运行远端 CI。

### 证据

- [修复前 JUnit](G:/github/kangle/.workbuddy/sqlite-reload-before.xml)
- [Windows 14 项](G:/github/kangle/.workbuddy/sqlite-reload-windows.xml)
- [Windows 完整故障输出](G:/github/kangle/.workbuddy/sqlite-reload-windows-details.xml)
- [epoll 14 项](G:/github/kangle/.workbuddy/sqlite-reload-linux-epoll.xml)
- [io_uring 22 项及安装门禁](G:/github/kangle/.workbuddy/sqlite-reload-linux-iouring.xml)
- [HTTP/TLS 服务集成](G:/github/kangle/.workbuddy/sqlite-reload-linux-services.xml)

### 产物身份

以下均为本地测试产物，不是生产部署文件：

| 产物 | SHA-256 |
| --- | --- |
| Windows kangle.exe | `770e6e28dc11dbf805df39a68658e95ed012658db90f45fb4b8e9d1e895a026b` |
| Windows vhs_sqlite.dll | `0a7276f6a8cc2355a8288864a2d34d13b05a4fdd369653275baae35e7b0d669b` |
| Linux io_uring kangle | `ea0bfa49bd35da326b19a4241ff2b709cf68cf7f826e1fd737c7cdccc142a9f2` |
| Linux io_uring vhs_sqlite.so | `71904055a0ba1c6a297f0761e1e142285bd938e127c3ae858a1a3a64a2434cf7` |
| Linux epoll kangle | `7fc91c7eb50def48e30e738bfd9818681d1062af88be56187f97d1a54d017a21` |
| Linux epoll vhs_sqlite.so | `fb6290551892a091a05b399b0d28d156e85438b86bee91ae9486419ff96f4cea` |

## 交付与下一步

先在独立分支审查和提交，再运行远端 CI。发布时备份并配套替换主程序与数据库模块，按既有运维流程重启；仅替换磁盘上的模块文件不能使已加载的模块代码自动生效。回退也应恢复配套的一组产物。

本轮未更新原主工作区、未连接生产服务器、未重启线上服务。尚未完成所有外部插件兼容、全量 sanitizer 或生产长稳。下一阶段继续处理升级报告 R1 的配置保存事务，再处理 R3 的扩展配置权限保留。
