# 资源与请求预算是怎么算的

这份文档把 kangle 里所有“挡住过量请求”的机制集中列出来：每个维度用什么配置控制、默认值是多少、在代码哪里强制、超限时客户端看到什么、以及有没有运行证据。

它不是推荐值的清单——合适的上限取决于机器、带宽和业务形态。它要回答的是另一个问题：**某一类过量请求如果真的来了，会不会被挡住，挡住之后是什么样子。**

## 一、总表

| 维度 | 配置 | 默认 | 强制位置 | 超限行为 | 证据 |
| --- | --- | --- | --- | --- | --- |
| 总连接数 | `<connect max>` | `0`（不限） | `kgl_on_new_connection` | 不接纳，关闭连接 | `connect_admission_regression.py` |
| 单 IP 连接数 | `<connect max_per_ip>` | `0`（不限） | `kgl_on_new_connection` | 不接纳 | `connect_admission_regression.py` |
| 单 IP 拒绝 | `<connect per_ip_deny>` | `0`（否） | `kgl_on_new_connection` | 命中 `max_per_ip` 时把该 IP 加入动态黑名单 | 同上 |
| 保留连接（keep-alive） | `<connect max_keep_alive>` | `0`（不限） | `kgl_on_new_connection` | 总连接数达到该值时，新连接不再复用（`no_keep_alive`） | 未覆盖 |
| 空闲连接回收 | 由 `connect.max` 触发，`KGL_IDLE_CLOSE_COUNT` | 见 `src/work.cpp` | `kselector_manager_close_idle` | 关闭空闲连接以腾出名额，计数随后回落 | `idle_reclaim_regression.py` |
| 请求行与头部（HTTP/1） | 编译期常量 `MAX_HTTP_HEAD_SIZE` | 4 MiB | `KHttpSink::parse` | 解析失败，**关闭连接**（不写响应） | `request_budget_regression.py` |
| 头部读取时长（HTTP/1） | 编译期常量 | 60 秒 | `KHttpSink::parse` | 同上 | 未覆盖（测试需空转一分钟） |
| 单个头部字段 | `MAX_HEADER_ATTR_VAL_SIZE` | 65500 字节 | `KHttpHeaderManager` | 该字段被丢弃或请求被拒 | 间接（`request_budget` 用满宽字段） |
| 头部字段数 | `KHTTP_MAX_FIELD_COUNT` | 1024 | HTTP/2、HTTP/3 头部处理 | 流被拒绝 | 未覆盖 |
| 头部块（HTTP/2） | 编译期常量（日志名 `http2_max_header_size`） | 1 MiB | `KHttp2::state_header_block` | `ENHANCE_YOUR_CALM`，关闭连接 | 未覆盖 |
| 头部块（HTTP/3） | `es_max_header_list_size` | 64 KiB | nghttp3 设置 | 同 HTTP/2 | 未覆盖 |
| 并发流（HTTP/2） | 编译期常量 `KGL_HTTP_V2_DEFAULT_MAX_STREAM` | 128 | `KHttp2::state_header_block` | `RST_STREAM(REFUSED_STREAM)` | `http_protocol_integration.py` |
| 请求体（长度未知） | `<request max_post_size>` | 8 MiB | FastCGI 转发前的临时文件 | 413 | 未覆盖 |
| 请求体（带 Content-Length） | 无上限（按流式转发） | — | — | 依赖上游与 `timeout rw` | — |
| IO worker 并发 | `<io max>` / `<io worker>` | `0` / `2` | `kasync_worker_set` | 任务排队等待 worker | — |
| IO 缓冲 | `<io buffer>` | 256 KiB | 各处 `aio_alloc_buffer` | 单缓冲上限，不是总量 | — |
| 线程池下限 | `<min_free_thread>` | 见控制台 | `kthread_flush` | 空闲线程低于此值时补充 | — |
| 上游请求队列 | 模块/`request_queue` 的 `max_worker`/`max_queue` | 由调用方给定 | `KRequestQueue::start` | 503 “Server is busy.” / 排队超时 503 | — |
| 读写/连接超时 | `<timeout rw/connect>` | 60 / 10 秒 | 连接建立与读写 | 关闭连接 | 多处 |

## 二、这张表怎么读

**“不接纳”与“超限响应”不是一回事。** 连接维度的超限发生在 HTTP 之前，所以没有状态码可给——服务端只能不 accept（或在已 accept 时立刻关闭）。请求维度的超限发生在解析之后，才有 4xx/5xx 可言。运维看日志时这条区别很重要：连接被拒不会出现在访问日志里。

**HTTP/1 的头部超限是关连接，不是 431。** `KHttpSink::parse` 返回 `kgl_parse_error`，连接被丢弃，客户端看到的是连接重置而不是错误页。这是有意为之（解析失败时连请求行都可能不可信），但要清楚它和“返回 413/431”的观感不同。

**HTTP/2 的并发流是“拒绝”不是“排队”。** 超出的流直接 `REFUSED_STREAM`，客户端按协议可以安全重试；这也意味着单连接突发大量请求时，多出来的部分要靠客户端重试而不是服务端缓冲。

**`max_post_size` 只管长度未知的请求体。** 带 `Content-Length` 的上传是流式转发的，不受它约束，真正的上限由上游、磁盘和 `timeout rw` 共同决定。把它当成“上传总上限”会误判。

## 三、明确的缺口

**没有按 IP 的请求速率预算。** 代码里不存在令牌桶、QPS 限制或按 IP 的请求计数——`connect.max_per_ip` 只数连接，keep-alive 上一条连接可以承载任意多的请求。因此一个来源在**一条连接**上高频发请求，不会触发任何内建限制；能挡住它的是：

- 前置反向代理/防火墙的速率限制（推荐，边界更清楚）
- 上游侧的超时与 `request_queue` 的队列上限（会让请求变慢或 503，但不是速率限制）
- 防火墙黑名单（`bl_time`/`wl_time`，基于命中而非速率）

这一项被审计台账记为 **BASE-01 的未完成部分**：要新增速率预算就得引入新的配置项与语义（窗口、突发、按 IP 还是按 vhost、与 keep-alive 的关系），属于设计决策而不是补一个检查，因此这里只记录缺口，不做“顺手加一个开关”的处理。

## 四、验证方式

想自己确认这些边界，最省事的是跑对应的测试：

```sh
python3 test/request_budget_regression.py build/kangle      # HTTP/1 头部块
python3 test/http_protocol_integration.py build/kangle      # HTTP/2 并发流（含协议其余部分）
python3 test/connect_admission_regression.py build/kangle   # 连接上限
```

`request_budget_regression.py` 的写法是“阈值两侧各测一次”：3 MB 的头部块必须被正常服务（证明拒绝不是因为装置坏了），5 MB 必须拿不到 200 且连接被关，之后服务仍然可用（证明关掉的是一条连接而不是进程）。

## 五、相关文档

- `docs/config.md`：`<connect>`、`<io>`、`<request>` 的字段含义
- `docs/windows-build.md`：构建与运行环境
