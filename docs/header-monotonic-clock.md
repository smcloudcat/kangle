# HTTP/1 Header Monotonic Clock Fix

实施日期：2027-01-02，UTC+8。

状态：在隔离分支 `codex/sqlite-reload-guard-20270102` 的累计候选上修复。原主工作区业务代码及生产环境未改动；没有提交、推送、合并或部署。本轮开始修改 `khttpd` 子模块源码，基线提交仍为 `488e7408a09b95c9a39e72b433a85eddf8cc23ac`，当前是未提交修改，不能仅发布父仓库 gitlink 就声称已交付。

## 原因与范围

上一轮原生 SQLite 升级后，两个 Linux 完整门禁都在 `header_read_deadline` 失败，约 54 秒提前关闭。WSL 独立采样捕获墙钟相对单调时钟累计前跳约 5 秒；单项重跑通过不能消除完整门禁的失败。

两处 HTTP/1 解析继续分支都使用墙钟差值：客户端比较 `kgl_current_msec - data.begin_time_msec`，上游响应头比较局部墙钟起点。前跳可提前拒绝，后跳可延长年龄。这里修复经过时间的来源，不更改业务超时配置或重做协议预算。

- `KHttpSink` 新增私有 `header_begin_msec`，构造和 `reset_pipeline` 时使用现有跨平台 `kgl_monotonic_msec()` 记录时间，解析继续分支用它计算年龄。
- `KHttpUpstream::read_header` 的局部起点和经过时间改用同一单调接口，每次调用重新起算。
- 保留硬编码 `> 60000`，精确 60000 毫秒仍不拒绝；检查仍只在 `kgl_parse_continue` 执行。没有独立截止定时器，也不保证最终完成分支、HTTP/2/3、TLS 握手或整个请求的总时限。
- 保持生命周期：正常响应结束、重置保活状态时重新计时，后续闲置仍计入头部年龄，不改成首字节起算。上游 1xx 后的新一次 `read_header` 仍有独立起点。
- `KRequestData.begin_time_msec`、`first_response_time_msec`、`read_header_time` 等墙钟字段不改，继续保留日志、缓存、保活和展示的原语义。`kasync` 无源码改动。
- `KHttpSink` 的内部 C++ 布局改变，直接依赖它的二进制扩展需要重编译。本轮不声称所有旧插件都已完成二进制兼容验证。

## 回归设计

`header_clock_core` 直接在测试翻译单元中编译当前 `KHttpSink.cpp`、`KHttpUpstream.cpp`，链接实际解析器。仅测试目标替换单调取时和上游阻塞输入；产品没有新增环境变量或测试开关。145 次检查覆盖墙钟不变及前后跳一天、0/59999/60000/60001 毫秒、保活重置、墙钟字段未替换、上游响应头及 1xx 后的残留缓冲。

`header_clock` 仅在 Linux 注册：复用现有 `gettimeofday` 注入夹具，只给两个临时服务子进程设置 `LD_PRELOAD`。控制器始终用真实单调时间，不修改主机时间、不需要提权。服务就绪并开始收头后才分别注入前跳和后跳 120 秒；每个服务运行首个头部过期、保活下一头部过期、保活及时完成三种场景，要求完整 200 正文及后续服务可用。

真实服务沿用原有 55 至 75 秒窗口、至少 60 次发送、间隔小于 2.5 秒的观察器，不放宽阈值。必须看到子进程日志精确的 `APPLIED offset_us`，不能把没有生效的注入当通过。观察器扩至 8 项单元检查，包含错误/缺失注入证据，以及四个脚本拒绝 `-O/-OO/PYTHONOPTIMIZE`。

发布必跑集合从 31 增至 33 项，新增核心与 Linux 注入测试，服务测试必须引用当前构建的二进制。Windows 不注册 Linux `LD_PRELOAD` 测试，使用核心模拟时间和普通真实服务长测。

## 验证结果

三种后端全部目标均重新构建完成：

| 候选 | 实际 SQLite | 累计回归 | 其他验收 |
| --- | --- | --- | --- |
| Windows IOCP / RelWithDebInfo | bundled 3.55.0 | 选定 CTest 28/28，319.71 秒 | 核心 145 次检查、观察器 8 项自检均包含在内。没有注册 Linux 注入测试或缺少本机前置工具的 body/io 两项。 |
| Linux epoll / RelWithDebInfo | bundled 3.55.0 | 完整发布必跑 33/33，382.38 秒 | 干净安装、SDK/后端及包内容核对；HTTP/TLS 集成 2/2。 |
| Linux io_uring / assertions-on | system 3.45.1 | 完整发布必跑 33/33，381.45 秒 | 干净安装、SDK/后端及包内容核对；HTTP/TLS 集成 2/2。 |

- 两套 Linux 的核心回归均报告 145 次检查；观察器各 8 项自检通过。跳时实测 epoll 的过期头部在 60.06 至 60.38 秒关闭，io_uring 为 60.25 至 60.37 秒；最大发送间隔均不超过 0.512 秒。及时完成对照的第二个头部在约 50 秒完成，之后第三个请求成功。
- 使用修复前保留的 epoll 二进制运行新跳时测试，约 2.31 秒即关闭，被原有观察区间判为失败，确认测试能检出旧客户端问题。该失败不计作修复版通过。
- 设置发布故障及正常候选启动恢复 2/2 通过，故障版服务已用本轮协议库重建，恢复目标为本轮 epoll 正常服务。
- Windows/WSL 完整 CI 依赖契约各 7/7 通过。这是结构及本机前置检查，不等于远端完整 CI 已运行。
- 没有放宽原有 55 至 75 秒观察范围、关闭断言、跳过失败或修改系统时钟。上一轮两次 30/31 的失败保留原记录；本轮通过对应重编译后的新产物，不是追改旧结果。

证据：

- [Windows 28 项](G:/github/kangle/.workbuddy/header-monotonic-windows.xml)
- [epoll 33 项](G:/github/kangle/.workbuddy/header-monotonic-linux-epoll.xml)、[io_uring 33 项](G:/github/kangle/.workbuddy/header-monotonic-linux-iouring.xml)
- [epoll HTTP/TLS](G:/github/kangle/.workbuddy/header-monotonic-services-epoll.xml)、[io_uring HTTP/TLS](G:/github/kangle/.workbuddy/header-monotonic-services-iouring.xml)
- [设置故障/恢复](G:/github/kangle/.workbuddy/header-monotonic-settings.xml)、[旧服务负对照](G:/github/kangle/.workbuddy/header-monotonic-negative-control.log)

## 产物与来源

父仓库基线 `fa03795073cbcd0d065d9b81a4614e81d8974df5` 加累计未提交修改；`khttpd` 基线加本轮三个文件的未提交修改；`kasync` 仍在 `51fa723ddeef35c421e51082c6073e661782ace4` 且无本轮修改。三套原生清单已重新采集，校验头文件、运行 SQLite、vendor 文件和实际构建产物一致，不能用上一轮二进制哈希代替。

| 候选 | 主程序 SHA-256 | SQLite 模块 SHA-256 |
| --- | --- | --- |
| IOCP | `73965e6012aeaa181970062c4207254ba217d561ef1517a478257908b9a7c276` | `ba3a90df2bc2a79bcc3a47cc38caef0f28dffcf50d4a6d398bd62ae80210b321` |
| epoll | `e65064f335ae463ffd3789e097c6bae9a18213ad67c35ef0aef04d3cfa55b0f4` | `d8ee92c403d64c497a31a1cf55b3e6db2a9fd360bb3ebe2f1b227233210091ba` |
| io_uring | `68541f69dcea769bbc7d0ea3232290e2f57084d80b092a4139bf6343040f6767` | `71904055a0ba1c6a297f0761e1e142285bd938e127c3ae858a1a3a64a2434cf7` |

清单：[Windows](G:/github/kangle/.workbuddy/header-monotonic-native-windows.json)、[epoll](G:/github/kangle/.workbuddy/header-monotonic-native-epoll.json)、[io_uring](G:/github/kangle/.workbuddy/header-monotonic-native-iouring.json)。SQLite 模块未因本次协议计时变更而改变，主程序已重新链接。系统库清单仅记录实际发行版修订，不据此声称已评估全部安全补丁适用性。

另保留 [khttpd 源码补丁](G:/github/kangle/.workbuddy/header-monotonic-khttpd.patch)，SHA-256 为 `4d300c16e5cc3bc214fbcfba7913f86275b3b42043d00185662042ac103ea942`。它是当前子模块未提交改动的审阅快照，不代替正式提交、远端可达性和父仓库 gitlink 更新。

## 交付边界

需要先将 `khttpd` 修改单独提交并推送到可访问的子模块远端，再更新父仓库 gitlink，并从全新递归检出重建验证。当前未获提交/推送指令，所以不自动执行这些操作。直接克隆当前父提交无法取得这些未提交子模块修改。

本轮不是全量安全审计、完整 SBOM、全服务 sanitizer、生产负载或长稳验收。R4 新的生产容量采样及业务确认、R8 完整交付矩阵、可配置且覆盖完整状态机的严格头部预算继续待办。历史阶段结论与产物见 [R6](header-read-timeouts.md)、[R7 原生依赖](native-dependencies.md)，不能用本轮新测试追认此前失败的门禁。
