# R6 Header Read Timeout Verification

实施日期：2027-01-02，UTC+8。

状态：隔离分支 `codex/sqlite-reload-guard-20270102` 补齐 R6 测试和文档；累计包含 R1、R2、R3、R5，未提交、推送或部署。本轮没有连接生产服务器、修改业务超时策略或改动 `khttpd`/`kasync` 子模块。

后续说明：以上及下文保留 R6 阶段的历史记录。2027-01-02 原生依赖升级后的完整门禁暴露跳时问题，后续开始修改 `khttpd` 的客户端/上游头部计时，见 [头部单调计时修复](header-monotonic-clock.md)。当前实现不再使用下文记录的墙钟年龄公式，但仍不是严格的完整头部预算。

## 更正结论

此前 `header_read_timeout_regression.py` 及 `docs/limits.md` 把 12 秒的逐字节发送外推成“没有整个头部期限、可无限慢送”。这是错误结论：

- [KHttpSink.h:235](G:/github/kangle/.workbuddy/merge-pr1/khttpd/include/KHttpSink.h:235) 已有 `kgl_current_msec - data.begin_time_msec > 60000`。只有解析返回 `kgl_parse_continue`、仍需更多数据时才检查，超限返回解析错误并关闭连接。
- `<timeout rw>` 是另一个读写空闲检查，默认 60 秒，下限 5 秒。持续活动可超过它；但将 `rw` 设为 90 秒，不会把硬编码的头部年龄检查延长到 90 秒。
- [KRequest.h:189](G:/github/kangle/.workbuddy/merge-pr1/khttpd/include/KRequest.h:189) 初始化请求数据时记录墙钟。正常完成后会重新初始化，不能把头部年龄当作连接总寿命。
- 年龄检查没有独立的严格截止定时器，也没有放在所有最终完成分支。它仍使用墙钟，不是已经迁移到单调时钟的 socket 等待期限。

因此，本轮修复的是错误说明和缺失的长期回归，不是声称新增或完成了严格的请求头预算。配置说明见 [config.md](G:/github/kangle/.workbuddy/merge-pr1/docs/config.md)，资源矩阵见 [limits.md](G:/github/kangle/.workbuddy/merge-pr1/docs/limits.md)。

## 测试设计

### 短测

[header_read_timeout_regression.py](G:/github/kangle/.workbuddy/merge-pr1/test/header_read_timeout_regression.py) 保留约 25 秒的快速控制：

1. 实际配置 `rw=1`，空闲连接应按有效下限约 5 秒关闭，测量上下界，不能以立即断开充当通过。
2. 每 0.5 秒发一个字节，持续 12 秒后完成头部，检查完整 200 响应及固定正文。这证明活动可超过空闲期限，不证明无限持续。
3. 头部发送中途停止，连接应因空闲关闭；随后新请求仍能得到服务。

正文改为明确的字节写入，避免 Windows 文本换行把三字节 `ok\n` 变成四字节。EOF/reset 与任意本地 socket 错误分开，未完成头部提前收到响应也不算通过。所有测试拒绝 Python `-O/-OO` 和 `PYTHONOPTIMIZE`，不能关闭断言后空跑。

### 长测

[header_read_deadline_regression.py](G:/github/kangle/.workbuddy/merge-pr1/test/header_read_deadline_regression.py) 在两个临时本机服务上并行运行四个场景，通常约 70 至 75 秒完成，CTest 外层上限 120 秒：

| 场景 | 必须满足 |
| --- | --- |
| `rw=1`，有效值 5 秒，首个未完成头部 | 持续发字节，远超过空闲时限后观察 EOF/reset。 |
| `rw=90`，首个未完成头部 | 约一分钟关闭，不等待 90 秒；用于区分硬编码检查与读空闲配置。 |
| 保活请求重新计时 | 首个慢头部在约 12 秒完成，第二个立即开始的未完成头部按新窗口关闭，不沿用连接创建时间。 |
| 保活内正常完成 | 首个慢头部约 12 秒完成，第二个持续约 50 秒后仍可完成，并在同连接成功服务第三个请求。连接本身已超过一分钟。 |

观察端使用单调时钟，不更改系统时间；要求发送间隔小于 2.5 秒、至少 60 次活动，关闭年龄落在 55 至 75 秒。未在上界内关闭、过早关闭、观察器停顿、提前响应或服务退出均失败。这个范围用于真实服务回归，不是生产时限承诺。

### 观察器负对照

[header_timeout_observer_regression.py](G:/github/kangle/.workbuddy/merge-pr1/test/header_timeout_observer_regression.py) 有 7 项单元检查：拒绝短时关闭、超出上界、发送停顿、活动次数不足；区分 EOF/reset、本地错误及提前响应；检查保活阶段重置；验证三个脚本在两种优化参数与两种优化环境变量下均拒绝启动。Windows 需要启动多个 Python 子进程，CTest 外层上限 30 秒。

`header_read_deadline` 和 `header_timeout_observer` 均加入 [发布必跑集合](G:/github/kangle/.workbuddy/merge-pr1/test/ci_release_regression.py)，集合由 R5 的 27 项增至 29 项，不是只有手工可选命令。

## 已取得的结果

- Windows IOCP：7 项专项及 18 项兼容回归均通过，去重为 24 个测试。观察器最终 7 项单测通过。
- Linux epoll：同组专项和兼容回归通过，去重为 24 个测试。观察器最终 7 项单测通过。
- Linux io_uring：两轮干净安装、构建/SDK 后端匹配、测试产物隔离检查及 29/29 必跑 CTest 均通过；最终一轮包含完整 7 项观察器自检。
- Windows、epoll 的长测与最终 7 项观察器自检再次通过；epoll HTTP/TLS 服务集成 2/2 通过，CI 工作流、结构负对照、拒绝优化模式三项选测通过。Windows/WSL 累计 36 个代码与测试文件一致，仅忽略 CRLF；两侧补丁检查通过。
- 首轮长测中，Windows 的首请求和保活下一请求约 60.00/60.02 秒关闭；epoll 为 55.73/57.23 秒；io_uring 为 57.74/55.24 秒。各次最大发送间隔约 0.51 至 0.57 秒，均完成了正常保活对照。不同值不能用来声称精确 60 秒保证，也没有通过实测定位这些差异的全部原因。
- 最终专项复跑，Windows 为 60.44/60.45 秒，epoll 为 60.26/60.26 秒，保活及时完成对照仍通过。没有为追求特定读数调整系统时钟或放宽 55 至 75 秒观察区间。

证据：

- [Windows 专项](G:/github/kangle/.workbuddy/header-deadline-windows.xml) 与 [兼容回归](G:/github/kangle/.workbuddy/header-deadline-windows-compat.xml)
- [Linux epoll 专项](G:/github/kangle/.workbuddy/header-deadline-linux-epoll.xml) 与 [兼容回归](G:/github/kangle/.workbuddy/header-deadline-linux-epoll-compat.xml)
- [Linux io_uring 发布门禁](G:/github/kangle/.workbuddy/header-deadline-linux-iouring.xml)
- [Windows 最终专项](G:/github/kangle/.workbuddy/header-deadline-windows-final.xml) 与 [epoll 最终专项](G:/github/kangle/.workbuddy/header-deadline-linux-epoll-final.xml)
- [HTTP/TLS 集成](G:/github/kangle/.workbuddy/header-deadline-linux-services.xml)

R6 未修改主程序或 SQLite 模块源码，验证使用上一轮 [R5 累计候选](G:/github/kangle/.workbuddy/merge-pr1/docs/management-rate-budgets.md)。三份主程序 SHA-256 已重新核对，与 R5 记录一致；本轮不是重新编译了不同的生产候选。

## 边界与下一步

- 没有在本轮实现可配置、单调时钟的严格头部预算。该协议库工作需独立设计，明确首字节、保活闲置、完成分支、TLS/HTTP 协议、上传与流式响应边界，并更新子模块交付。
- 没有注入墙钟跳变、覆盖所有完成边界、HTTP/2/3、所有 TLS 握手状态、真实代理链、慢上传或慢响应。不能将新长测通过外推成这些场景已安全。
- 观察器自检属于判断逻辑的负对照；没有修改生产解析器删除 60 秒判断来构建变异服务。原有长期探针和本轮真实服务证据共同支持更正旧结论。
- 未运行全量 CTest、全服务 sanitizer、生产负载或长稳；R1/R2/R3/R5 原有边界继续有效。R5 已记录的本机完整 CI 前置工具缺失也未在本轮处理。

下一步代码侧推进 R7 依赖维护，先核对当前锁文件、实际构建来源与官方公告，再选择兼容升级并验证；不直接执行强制自动修复。R8 持续交付矩阵继续待办，R4 生产容量调整仍需新的只读采样和业务确认。
