# R5 Management Request Budgets

实施日期：2027-01-02，UTC+8。

状态：隔离分支 `codex/sqlite-reload-guard-20270102` 已完成 R5，累计包含 R1、R2、R3；未提交、推送或部署。本轮未连接生产服务器，没有覆盖原主工作区业务代码。

后续已补齐 R6 的请求头期限文档与长回归，见 [请求头期限验证](G:/github/kangle/.workbuddy/merge-pr1/docs/header-read-timeouts.md)。下文保留 R5 阶段的验证和待办；R6 未修改主程序源码，产物哈希不变。

## 问题与修复

原先请求令牌表只按传输层对端 IP 分桶，且在管理请求分流之前扣减。同一反向代理、NAT 或 SSH 隧道后的业务请求可以耗尽管理员额度。新增服务用例先在旧 R3 候选上做负对照：Windows、Linux 均在业务额度耗尽后的首个有效管理请求得到 429，随后才验证修复。

本轮保持现有 `<connect req_rate="..." req_burst="..."/>` 配置格式，不新增管理专用数值或默认限制：

- 业务、管理各有一张独立令牌表，两类分别应用相同的配置数值。所有业务监听共享业务表，所有管理监听共享管理表，不按端口增加额度。
- 类别只取实际监听的 `WORK_MODEL_MANAGE` 标志，不取 Host、路径或请求头。地址仍为请求开始时的传输层对端；不信任任意 `X-Forwarded-For` 或 `X-Real-IP`。
- 两张表各最多 8192 个地址，另有一个管理溢出桶。满表清理空闲项，每类最多每秒扫描一次；业务维持原先对未记录新地址放行的策略，管理未知地址则共享有界溢出桶，不能靠填满管理表关闭限流。
- 配置与扣减使用同一互斥量保护，不再由工作线程无同步读取 `conf.req_rate/req_burst`。默认关闭时使用原子开关快速返回，不查表或分配表节点。
- 仅有效速率或容量改变时重置两类状态；无关重载不送新令牌。`req_burst=0` 与显式设为速率等价；关闭或移除 `<connect>` 会清空状态。
- 保持 429、`Retry-After: 1` 和正常请求的连接复用。拒绝发生在管理写入分发之前，不修改配置。未改变认证、管理 IP/Host、CSRF 或连接限制。

实现入口：[KRequestRate.h](G:/github/kangle/.workbuddy/merge-pr1/include/KRequestRate.h)、[KRequestRate.cpp](G:/github/kangle/.workbuddy/merge-pr1/src/KRequestRate.cpp)、[HttpFiber.cpp](G:/github/kangle/.workbuddy/merge-pr1/src/HttpFiber.cpp)、[KConfigParser.cpp](G:/github/kangle/.workbuddy/merge-pr1/src/KConfigParser.cpp)。配置说明同步到 [config.md](G:/github/kangle/.workbuddy/merge-pr1/docs/config.md) 与 [limits.md](G:/github/kangle/.workbuddy/merge-pr1/docs/limits.md)。

## 验证

新增 `request_rate_core`、`manage_rate`，加入 [Linux 发布门禁](G:/github/kangle/.workbuddy/merge-pr1/test/ci_release_regression.py)，累计必跑集合从 25 增至 27 项。测试时钟替换仅用于未安装的单元测试程序，正常服务没有新增测试开关。

| 范围 | 结果 |
| --- | --- |
| Windows MSVC、IOCP、RelWithDebInfo | 构建成功，22/22 关键 CTest 通过。 |
| Linux epoll、RelWithDebInfo | 构建成功，同组 22/22 通过。 |
| Linux io_uring、保留断言构建 | 构建成功，干净安装、SDK/后端及测试产物隔离检查、27/27 必跑测试通过。 |
| 令牌桶单元测试 | Windows、Linux 通过；Windows 独立运行报告 16464 次检查。 |
| 服务重复运行 | Windows、Linux epoll 的 `manage_rate` 各连续 5 次通过。 |
| Linux 发布故障与正常候选恢复 | 2/2 CTest，每项 17 组保存/恢复场景通过，继续验证 R1/R3 内容与权限保证。 |
| HTTP/TLS 服务集成 | Linux io_uring 2/2 通过。 |
| 管理安全服务回归 | Windows、Linux 各通过首次密码 15 次、Host 策略 38 次、CSRF 20 次真实 HTTP 检查。 |
| WHM 源码/接口约束 | Windows UTF-8 模式、Linux 各 3/3 通过。 |
| CI 依赖契约选测 | Linux 工作流、负对照、拒绝优化模式 3/3 通过；本机前置工具检查未通过，见下方边界。 |
| 源码一致性 | 两平台镜像的 33 个累计代码/测试文件一致，仅忽略 CRLF 差异；两侧 `git diff --check` 通过。 |

[单元测试](G:/github/kangle/.workbuddy/merge-pr1/test/request_rate_regression.cpp) 覆盖：默认关闭、缺失地址兼容、同 IP 类别隔离、独立来源、分数令牌与容量上限、等价策略、测试时钟回退、显式重置、两表各自满员、管理溢出桶共享与回填、空闲回收、大数配置、16 线程精确扣减，以及请求与配置并发切换。并发压力检查不等同于 TSan 证明。

[真实服务测试](G:/github/kangle/.workbuddy/merge-pr1/test/manage_rate_regression.py) 覆盖：业务持续 429 时管理可用、多个管理监听共享额度、伪造 Host/转发头不换桶、健康检查仍计入业务预算、不同来源独立、被拒绝的 POST 不写配置、无关重载保留额度、策略变更重置、移除/恢复配置、同连接回填与重启。禁用限流后复核认证、Host/IP 和 CSRF 拒绝行为。

JUnit 证据：

- [Windows 22 项](G:/github/kangle/.workbuddy/manage-rate-windows.xml)
- [Linux epoll 22 项](G:/github/kangle/.workbuddy/manage-rate-linux-epoll.xml)
- [Linux io_uring 27 项](G:/github/kangle/.workbuddy/manage-rate-linux-iouring.xml)
- [发布和恢复](G:/github/kangle/.workbuddy/manage-rate-linux-faults.xml)
- [HTTP/TLS 集成](G:/github/kangle/.workbuddy/manage-rate-linux-services.xml)
- [Windows 重复运行](G:/github/kangle/.workbuddy/manage-rate-windows-repeat.xml)
- [Linux 重复运行](G:/github/kangle/.workbuddy/manage-rate-linux-repeat.xml)

重复运行的 JUnit 每项只保留最后一次结果，完整 5 次结果来自相应 CTest 的成功退出及控制台记录。

## 累计候选

以下为基于 `fa03795073cbcd0d065d9b81a4614e81d8974df5` 的本地 R1 + R2 + R3 + R5 候选，不是生产产物。SQLite 模块未在 R5 修改，仍须按 [R2 配套要求](G:/github/kangle/.workbuddy/merge-pr1/docs/sqlite-reload-guard.md) 与主程序一起交付。

| 主程序 | SHA-256 |
| --- | --- |
| Windows IOCP | `14803a34e8895ff5433cdc3f462eb98a0b39154061947e49fde3a5467c77472b` |
| Linux io_uring | `216e2d452c1dddb3ef6647924ee9ed59f442867f4c9e1ff2c124b8cca2a10bcd` |
| Linux epoll | `fba23f889c503905f81c1e93a27ba1433d521435feb314322ee4e94dbf1a1775` |

## 兼容边界与待办

- 限流仍默认关闭；没有启用时不提供管理速率保护。启用后，同一来源现在最多可分别消费一份业务额度和一份管理额度，这是有意的兼容行为变化。
- 经过同一代理或隧道的管理员之间仍共享管理额度。管理满表时未知地址还会共享溢出桶，可能误伤新管理员；应结合管理 IP 白名单、独立接入路径和前置保护，而不是直接信任外部转发头。
- 两类表仍共用一把锁，最多跟踪的地址总量从 8192 增至 16384。扫描节流不消除最坏一次扫描开销；这不是 CPU、内存、线程、连接池或上游资源的完整隔离，也不是 DDoS 防护或吞吐提升证明。
- 服务重载测试显式推进临时配置的 mtime，避免既有整秒 mtime/文件大小检查漏掉同秒、同长度重写。未修复该外部配置变更识别边界；没有调整系统时钟。
- Windows WHM 检查首次运行受默认 GBK 解码影响，改用 Python `-X utf8` 后通过。完整 CI 依赖自测在 WSL 因 PATH 缺少 Node 未通过，Windows 复核也缺少 PyYAML；没有修改测试跳过条件或系统依赖来掩盖前置工具缺失。本轮只报告明确通过的三项 CI 契约选测。
- 未运行全量 CTest、全服务 ASan/UBSan/TSan、生产压力测试、实际代理链验收或 24 小时长稳；R1/R2/R3 原有交付边界继续有效。

下一步代码侧处理 R6：纠正请求头期限的文档与测试断言，加入覆盖约 60 秒检查的长用例。R4 生产 PHP 总内存/并发预算仍需新的只读采样和业务确认；R7 依赖维护与 R8 持续交付矩阵尚未完成。
