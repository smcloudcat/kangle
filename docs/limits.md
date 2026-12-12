# 资源与请求预算是怎么算的

这份文档把 kangle 里所有“挡住过量请求”的机制集中列出来：每个维度用什么配置控制、默认值是多少、在代码哪里强制、超限时客户端看到什么、以及有没有运行证据。

它不是推荐值的清单——合适的上限取决于机器、带宽和业务形态。它要回答的是另一个问题：**某一类过量请求如果真的来了，会不会被挡住，挡住之后是什么样子。**

## 一、总表

| 维度 | 配置 | 默认 | 强制位置 | 超限行为 | 证据 |
| --- | --- | --- | --- | --- | --- |
| 总连接数 | `<connect max>` | `0`（不限） | `kgl_on_new_connection` | 不接纳，关闭连接 | `connect_admission_regression.py` |
| 单 IP 连接数 | `<connect max_per_ip>` | `0`（不限） | `kgl_on_new_connection` | 不接纳 | `connect_admission_regression.py` |
| 单 IP 拒绝 | `<connect per_ip_deny>` | `0`（否） | `kgl_on_new_connection` | 命中 `max_per_ip` 时把该 IP 加入动态黑名单 | 同上 |
| 单 IP 请求速率 | `<connect req_rate>` / `req_burst` | `0`（关闭） | `start_request_fiber` → `krate_allow_request` | 429 + `Retry-After: 1`，连接保留 | `rate_budget_regression.py` |
| 保留连接（keep-alive） | `<connect max_keep_alive>` | `0`（不限） | `kgl_on_new_connection` | 总连接数达到该值时，**新接受**的连接不再复用（`no_keep_alive` → `Connection: close` 并在响应后关闭）；已在服务的连接不受影响 | `io_budget_regression.py` |
| 空闲连接回收 | 由 `connect.max` 触发；`KGL_IDLE_CLOSE_COUNT` | 每次 `min(32, 空闲数/8)`，至少 1 条 | `kselector_close_idle`（每 100 ms 最多向其他 selector 发起一次） | 关闭最久未活动的空闲连接，计数随后回落。**先清当前线程的 selector，跨 selector 清理异步投递**：本线程没有空闲连接时，只向其他 selector 投递请求并在 100 ms 内最多投递一次，返回 0 ⇒ 本次 accept 直接 `kgl_connection_too_many`（连接被拒，清理在后台发生）。一次扫描没清到东西后，同一个 selector 在 100 ms 内不再重扫（`KSELECTOR_IDLE_RESCAN_MSEC`，用于跳过“还没挂读”的空闲连接） | `idle_reclaim_regression.py` |
| 请求行与头部（HTTP/1） | 编译期常量 `MAX_HTTP_HEAD_SIZE`（**实际生效的是 `khttpd/include/khttp.h.in` 那一份**） | 4 MiB，且**含边界**：正好 4194304 字节仍被服务，多 1 字节即关连接 | 接收缓冲只扩到该值（`KHttpSink::get_read_buffer`）+ 解析时的累计长度判定（`KHttpSink::parse`） | 解析失败，**关闭连接**（不写响应） | `request_budget_regression.py`（恰好 4 MiB 与 4 MiB+1 各钉一次） |
| 头部读取空闲超时（HTTP/1） | `<timeout rw>`（解析时下限 5 秒） | 60 秒 | `kselector` 的 RW 等待列表（每次读挂起都重置 `tmo_left`） | 空闲超过该值即关闭连接。**没有整个头部块的截止时间**：逐字节慢送会不断重置计时器 | `header_read_timeout_regression.py` |
| 单个头部字段（HTTP/1） | `MAX_HEADER_ATTR_VAL_SIZE` | 65500 字节 | `KHttpHeaderManager::add_header`（返回 NULL，`KSink::parse_header` 把它当 false） | **解析失败，关闭连接**（不是丢弃该字段） | `header_field_limits_regression.py` |
| 单个头部字段（HTTP/2） | 编译期常量 | 4096 字节（解码后） | `KHttp2::state_field_len` | 字段被丢弃；若该字段还带着 HPACK 增量索引，则关闭连接（`ENHANCE_YOUR_CALM`） | `http_protocol_integration.py`（超宽字段会被丢弃而不计入列表预算） |
| 头部字段数 | `KHTTP_MAX_FIELD_COUNT` | 1024 | `KHttpHeaderValidation::field`（HTTP/1 经 `KSink::parse_header`、HTTP/2 经 `state_process_header`、HTTP/3 经 `KHttp3Sink`） | HTTP/1：**关闭连接**；HTTP/2：`RST_STREAM(PROTOCOL_ERROR)`，连接存活且不影响后续区块；HTTP/3：流被重置（另有 64 KiB 字节上限） | `header_field_limits_regression.py`、`http_protocol_integration.py`（同连接上 1000 字段仍服务、1100 字段被拒） |
| 头部块（HTTP/2） | 编译期常量（日志名 `http2_max_header_size`） | 1 MiB（解码后 name+value） | `KHttp2::state_process_header` | 关闭连接，**不发送 GOAWAY**（实测），拒绝发生在块仍在到达时 | `http_protocol_integration.py` |
| CONTINUATION 帧数（HTTP/2） | `KGL_HTTP_V2_MAX_CONTINUATIONS` | 128 | `KHttp2::handle_continuation` | `ENHANCE_YOUR_CALM`，关闭连接 | 未覆盖（探测中 1010 个 3.6 KB 字段约 140 帧时触发） |
| 头部块（HTTP/3） | `es_max_header_list_size` | 64 KiB | nghttp3 设置（`KHttp3::init`） | 同 HTTP/2；另有 `KHttp3` 自身的 64 KiB 字节累计上限 | **无法验证：本构建 `ENABLE_HTTP3` 未定义**（需 LSQUIC+BoringSSL），仅源码核对 |
| 并发流（HTTP/2） | 编译期常量 `KGL_HTTP_V2_DEFAULT_MAX_STREAM` | 128 | `KHttp2::state_header_block` | `RST_STREAM(REFUSED_STREAM)` | `http_protocol_integration.py` |
| 请求体（构建上游请求时长度未知） | 根级 `<max_post_size>` | 8 MiB | FastCGI 转发前的临时文件（`new_tempfile_input_stream`） | 413 | `body_budget_regression.py` |
| 请求体（HTTP/1，含 chunked 与带 Content-Length） | 无上限（按流式转发） | — | — | 依赖上游与 `timeout rw` | `body_budget_regression.py`（证明上限不适用于这一路） |
| IO worker 池（`<io worker>` / `<io max>`） | 同名属性 | `2` / `0` | `kasync_worker_init`（`conf.ioWorker`） | **在本构建中无效**：该池只被创建、显示在管理页、退出时释放，**没有任何代码向它提交任务**。真正的文件 IO 走 `kasync_file_aio_worker`：16 个线程、队列无上限，都是编译期常量 | `io_budget_regression.py`（`worker=1 max=1` 下 8 路 1 MiB 并发全部完整）+ 源码核对 |
| 缓冲读块大小 | `<io buffer>` | 256 KiB（向上对齐到 1024） | `HttpFiber`、`KStaticFetchObject`、`KBigObjectContext` 的缓冲读循环 | **不是上限**：只决定每次 read/write 的块大小，1 MiB 响应在 `buffer=1024` 时照样逐字节完整；走 sendfile 的路径完全不使用它。**下限 1024 字节**（对齐之后不足一个对齐单位就抬到 1024）。此前没有下限，配成 `0` 会让缓冲读第一次读到 0 字节并按 EOF 处理、TLS 静态响应中途掉线；该缺陷已在第五十三批修掉，`io_budget_regression.py` 现在要求 `buffer=0` 也能把响应体完整送出 | `io_budget_regression.py` |
| 空闲线程保留水位 | `<min_free_thread>` | `0` | `kthread_flush`（维护循环每 6 秒调用一次） | 空闲线程数**高于**水位、且已空闲超过 60 秒的线程被回收；低于水位**不会**创建线程（线程按需创建）。与“空闲线程低于此值时补充”正好相反 | 源码核对 |
| DNS 解析池（`<dns worker>`） | 同名属性 | `8` | `kasync_worker_init`（`conf.dnsWorker`） | **在本构建中无效**：与 `<io worker>` 同源，没有任何提交点。真正的解析走 `kaddr.c` 的 `addr_worker`：**4 线程、队列 64**，编译期常量。队列满时**不排队**——缓存刷新直接放弃（继续用旧地址），新解析立刻以失败回调（`async_addr_worker(cn, -1)`） | 源码核对 |
| 上游请求队列 | `<per_queue max_worker max_queue>` / `<mark module="queue">` | `1` / `0` | `KRequestQueue::start` → `kfiber_mutex_try_lock` | `max_queue` 是该队列的**并发总数**（执行中 + 等待中）上限，`0` = 不限；`count >= max_queue` 时**立即** 503 “Server is busy.”，不排队。否则进入队列后**无期限地**等一个 worker 槽位，拿到槽位之后才比较耗时：超过 `<timeout rw>` 秒就丢弃并回 503 “Wait in queue time out.”——**这不是超时中断，而是事后判定**（实测 `rw=5` 下等满 10.7 秒才回 503）。`max_worker` 小于 1 会被抬到 1 | `queue_budget_regression.py` |
| 内存缓存预算 | `<cache memory>` | `1G` | `KCache::flush`（GC 线程每 5 秒调用一次，见 `garbage_c.cpp`） | **软预算**：按字节从最久未用的对象开始回收，直到总量 ≤ 该值；`refs > 1`（正在被服务的对象）会被跳过，两次 GC 之间可以超出。同一个数字还被当作**条目数上限**使用：`check_count_limit` 用 `memory / 1024` 作为最大条目数，所以把 `memory` 压到 1M 同时意味着最多 1024 个缓存对象 | 源码核对 |
| 缓存死对象清理批量 | `MAX_CLEAN_DEAD_COUNT` | 1024（**每轮实清 1025 个**） | `KObjectList::move`（GC 线程每 5 秒一次，每个列表一轮） | 一轮最多清理 1025 个已死对象（`dead_obj_count++ > 1024` 的判据），其余的留给下一轮；`dead()` 会把死对象移到表头，所以清理总是从表头开始、遇到第一个存活对象就停。大量对象同时过期时，内存按约 **205 个/秒/列表** 释放，100k 个对象全清要 ~8 分钟 | `cache_move_regression.py`（1100 个死对象 → 一轮清 1025 个） |
| 磁盘缓存回收 | `<cache disk>`（大小或百分比） | `0`（关闭） | `KCache::flush`（同上，每 5 秒） | 目标是 `total_disk - disk` 字节，但**同时**不小于“把该分区可用空间抬到 5%”所需的量（`get_need_free_disk_size(95)`，上限夹到 98%）。所以即使没到 `disk` 上限，磁盘用到 95% 以上也会被回收；百分比写法表示“最多占用该百分比” | 源码核对 |
| 单个对象的内存缓存资格 | `<cache max_cache_size>` | `10M` | `KCacheStream`（响应存入内存缓存）、`HttpFiber`（分片缓存入口，需 `cache_part` 且有磁盘缓存） | 大于该值的对象**不进内存缓存**——有磁盘缓存就写磁盘，没有就不缓存。它**不截断响应**：`max_cache_size` 配成 1 字节时 1 MiB 文件仍然逐字节完整 | 源码核对 |
| 管理台连接列表行数 | `max_connect_info` | `0`（不限） | `kgl_connection_iterator` / `kgl_connection_iterator2`（仅管理页） | 只决定管理页一次列出多少行连接，且只统计通过 `vh` 过滤的行。**不影响任何连接或请求的接纳**。此前判据是 `>`，会多列一行（`max+1`），第五十五批已改成 `>=` | 源码核对（改动为单行判据，管理页行为） |
| 读写空闲超时 | `<timeout rw>` | 60 秒（下限 5 秒） | `kselector` 的 RW/connect 等待列表 | 关闭连接 | `header_read_timeout_regression.py`（头部阶段） |
| 上游连接超时 | `<timeout connect>` | `0` = 沿用 `rw`；非 0 且小于 2 抬到 2（`KConfig::set_connect_time_out`） | `selector_manager_set_timeout` 把它设成 `KGL_LIST_CONNECT` 列表的检查间隔（上游连接自身的 `tmo` 随后被 `KAsyncFetchObject::InternalProcess` 里的 `set_time_out(rw)` 覆盖，但 `tmo_left` 为 0，所以只走一轮，不回退） | 连接失败回 **504**（`Cann't connect to remote host`）。一次连接尝试**恰好**耗掉配置的秒数：`connect=2` → 2.01 s，`=3` → 3.01 s，`=5` → 5.01 s，不写 `connect`（沿用 `rw=8`）→ 8.02 s，`rw=20` → 20.04 s（Linux 实测）。**第五十七批之前是 3 倍**（6.0 / 9.0 / 14.0 / 24.0 / 55.7 s）：`getaddrinfo` 的 hints 没有写 `ai_socktype`，glibc 对同一个数字地址返回 STREAM/DGRAM/RAW 三条记录，`KSockPoolHelper::get_upstream` 逐条拨号，而 `ksocket_half_connect` 恒用 `SOCK_STREAM`，等于同一个地址拨三次。Windows 的 `getaddrinfo` 只返回一条，所以同一份代码在 Windows 上是 1 倍、在 Linux 上是 3 倍——**跨平台的实际超时不一致** | `connect_timeout_regression.py`（4 组配置，含“只写 connect”与“只写 rw”） |
| Digest 会话表 | `MAX_DIGEST_SESSION` | 65536 项，**恰好 65536 条不淘汰**，第 65537 条把最久未活跃的那条挤掉 | `KHttpDigestAuth::init`（插入后 `sessions.size() > MAX_DIGEST_SESSION`） | 每次只淘汰一条，不是整表清空；LRU 顺序在每次成功校验时刷新（`lru.splice`），所以“未被使用”而非“最早创建”的先出局。会话本身 300 秒过期，由 GC 每第 6 拍清理一次 | `digest_session_limit_regression.py`（65537 次质询，两侧各钉一次）、`digest_auth_regression.py` |
| 认证失败延迟 | `<auth_delay>` | 5 秒 | `send_auth2`、`KAuthSource::Open`（只对带了凭据的失败尝试生效，条件是 `RQ_HAS_AUTHORIZATION`） | `kfiber_msleep` 挂起该请求的 fiber，**不占工作线程**（`worker_thread=1` 时另一条监听仍在 0.03 秒内应答）；同一请求只命中两个调用点之一（配 2 秒得 2.06 秒，不是 4 秒）。**首个匿名质询不延迟** | `auth_delay_regression.py` |

## 二、这张表怎么读

**“不接纳”与“超限响应”不是一回事。** 连接维度的超限发生在 HTTP 之前，所以没有状态码可给——服务端只能不 accept（或在已 accept 时立刻关闭）。请求维度的超限发生在解析之后，才有 4xx/5xx 可言。运维看日志时这条区别很重要：连接被拒不会出现在访问日志里。

**HTTP/1 的头部超限是关连接，不是 431。** `KHttpSink::parse` 返回 `kgl_parse_error`，连接被丢弃，客户端看到的是连接重置而不是错误页。这是有意为之（解析失败时连请求行都可能不可信），但要清楚它和“返回 413/431”的观感不同。

**`MAX_HTTP_HEAD_SIZE` 有两份定义，客户端请求只看 `khttpd` 那一份。** 同一个名字在 `include/global.h.in` 与 `khttpd/include/khttp.h.in` 里各写了一遍，值都是 4194304。`KHttpSink`（客户端请求解析）拿到的是 khttpd 那一份；`KAsyncFetchObject`、`KHttpUpstream`（解析上游响应）拿到的是 global 那一份。实测把 `include/global.h.in` 里的值改成 1 MiB 重建后，4 MiB 的客户端请求**照样被服务**；改 `khttpd` 那一份才生效——降到 1 MiB 时 4 MiB 的请求得不到任何响应，升到 8 MiB 时 4 MiB+1 的请求返回 200。两份值相同时没有行为差异，但只改一份会得到“上游与客户端上限不同”的状态，而且编译不报错：动这个常量时要两处一起改。

**HTTP/2 的并发流是“拒绝”不是“排队”。** 超出的流直接 `REFUSED_STREAM`，客户端按协议可以安全重试；这也意味着单连接突发大量请求时，多出来的部分要靠客户端重试而不是服务端缓冲。

**HTTP/2 的头部上限是“解码后”的，而且不止一层。** 单字段超过 4096 字节会被丢弃（带 HPACK 增量索引时直接关连接），所以字段宽度先被削掉；真正的 1 MiB 列表上限只能靠大量窄字段累加，累加到上限时服务端在块还在到达的过程中就断开，**不发送 GOAWAY**。另外还有 128 个 CONTINUATION 帧的上限，字段足够多时它会先于字节上限触发。

**头部字段数超限后的连接是可复用的（此前关于“HPACK 状态分叉”的记录已推翻）。** 超过 1024 个字段时服务端只 `RST_STREAM(PROTOCOL_ERROR)`、连接保留（见上表）。曾经记录过“此后同一条连接上再发一个同样很大的头部块会被解成错误字段名，静态资源 403”，并据此建议客户端重建连接——**这个结论是错的**。逐字段埋点（`state_process_header` 打印每个解出的 name/value）显示：被拒的那一块之后，同一条连接上下一个 1004 字段的头部块**每一个字段都正确解出**，`file`/`ext` 也正确，`RST_STREAM` 不会污染后续头部解码。当时的 403 来自另一件事：探测用的虚拟主机没有为 `.txt` 声明 mime，`find_content_type()` 返回 `NULL`，`KStaticFetchObject` 就按策略拒绝（`cann't find such content-type`）；而同一套房里的其它 `/ok.txt` 请求都命中了内存缓存，只有那一次冷取回走了 mime 查找，于是被读成了“解码错误”。现在用例显式声明 `txt` 的 mime，并**故意把 1000 字段的阈值断言放回同一条连接**，用来钉住“拒绝一个头部块不影响连接上后续的大头部块”；换成 1100 字段时该断言按预期失败。

**`<io>` 里的三个属性没一个是“IO 并发上限”。** `<io worker>` 与 `<io max>` 被解析进 `conf.ioWorker`，但这个池在本构建里**从不接收任务**——它只被创建、显示在管理页（`io_worker_info` 永远是 `0/0`）、退出时释放；真正的文件异步 IO 走 `kasync_file_aio_worker`（16 线程、队列无上限，编译期常量），缓冲读走 `kasync_buffered_read_worker`（16 线程、队列无上限）。所以调大或调小 `<io worker>` 不会改变任何吞吐或排队行为，实测 `worker=1 max=1` 下 8 路 1 MiB 并发传输全部完整、没有 503。`<io buffer>` 则是**块大小**：它决定缓冲读每次 read/write 多少字节（并向上对齐到 1024），跟请求/响应能有多大无关；走 sendfile 的路径根本不用它。它**下限 1024 字节**：配成 `0` 会被抬到一个对齐单位，因此缓冲读不会第一次就读到 0 字节。加这个下限之前，`buffer=0` 会让读取循环把 0 字节当 EOF，TLS 静态响应在响应中途掉线——这不会伪装成一个短的 200，但也不会有 5xx，排查时容易误判成网络问题。

**`<dns worker>` 是同一个故事的第二个副本。** `conf.dnsWorker` 也只被创建、显示、释放；真正的解析池在 `kaddr.c` 里，4 线程、队列上限 64，都是编译期常量。更要紧的是队列满时的行为：解析请求走 `kasync_worker_try_start`，失败就**不再排队**，直接以“无地址”回调（DNS 立即失败）；缓存刷新那条路径失败则悄悄跳过本次刷新，继续用旧地址。也就是说超过 64 个并发冷解析会立刻失败，而不是等——这一条比“线程数不可调”更值得运维知道。

**`<min_free_thread>` 是“最多留多少空闲线程”，不是“至少保留多少”。** 维护循环每 6 秒调用一次 `kthread_flush(min_free_thread)`：只要空闲线程数**高于**这个值，就把空闲超过 60 秒的线程结束掉（列表按空闲起始时间排序，遇到第一个还没到 60 秒的就停）。低于这个值时它什么也不做——线程是按需创建的，没有“补线程”的逻辑。把它理解成“最小线程池”会得出完全相反的容量预期。

**`max_keep_alive` 是在 accept 时一次性判定的。** 计数用当时的活动连接总数：已经达到 `max_keep_alive` 时新接受的连接被标记为不可复用，响应带 `Connection: close` 并在响应体写完后关闭；已经服务中的连接不会被追溯标记。因此它不是“最多保留 N 条空闲连接”，也不会主动踢掉空闲连接——那件事由空闲回收（`connect.max` 触发）负责。

**上游队列的“等待超时”是事后判定，不是中断。** 进入队列前先比 `max_queue`：`count >= max_queue` 就**立刻**回 503 “Server is busy.”，连等都不等。没满则 `count++` 并把 fiber 挂到 worker 槽位的等待队列上，**这一步没有期限**；等到槽位之后 `HttpFiber` 才用 `kgl_current_msec - begin_lock_time` 和 `conf.time_out` 比较，超了就丢弃并回 503 “Wait in queue time out.”。所以一条请求可以等很久、然后在轮到自己时才被告知“排队超时”——实测 `<timeout rw>5</timeout>`、`max_worker=1 max_queue=2`，占住 worker 的请求跑了 11 秒，排队的那条在 **10.7 秒**才收到 503，而不是第 5 秒。`max_queue` 的语义也因此值得注意：它是**并发总数**（执行中 + 等待中），不是“等待队列长度”；`0` 才是不限。

**`<cache memory>` 是软预算，而且一个数字管两件事。** 它由 GC 线程每 5 秒用一次 `KCache::flush` 执行：按字节从最久未用的对象开始回收，直到总量不超过该值；`refs > 1`（正在被服务的对象）会被跳过，因此两次 GC 之间可以超出，突发流量下内存峰值会高于配置值。更意外的是同一个数字还被当成**条目数上限**：`check_count_limit` 取 `memory / 1024` 作为最大缓存条目数。把 `memory` 调到 `1M` 想“只缓存 1 MB”时，实际同时把条目数压到了 1024 条——对大量小对象的站点，先撞到的往往是条目数而不是字节数。

**`<cache max_cache_size>` 是内存缓存的入场券，不是响应大小限制。** 大于它的对象不进内存缓存（有磁盘缓存就写磁盘，否则直接不缓存），但响应本身不会因此被截断：配成 1 字节时 1 MiB 文件照样逐字节完整。这也是 `docs/config.md` 里“超过后转入分片缓存”的真实条件——既要 `cache_part=1`，也要有磁盘缓存。

**过期对象的回收是分批的，一批就是 1025 个。** `KObjectList::move` 在“没有超出预算、只是清理死对象”那条路径上有个硬上限：`if (dead_obj_count++ > MAX_CLEAN_DEAD_COUNT) break;`，`MAX_CLEAN_DEAD_COUNT` 是 1024，判据写在自增之后，所以**一轮实际清 1025 个**（`cache_move_regression.py` 用 1100 个死对象钉住了这个数：一轮清 1025、剩下 75 个）。`dead()` 会把死对象挪到表头，清理从表头开始、遇到第一个存活对象即停，所以不用遍历整条链。GC 每 5 秒跑一轮，等于**每个列表约 205 个/秒**：十万个对象同时过期，内存要八分钟才还回去，中间 `memory` 预算是超的——这不是泄漏，是节奏。

**磁盘缓存回收有两个目标，取更狠的那个。** `kill_disk_size = total_disk - disk`，但随后与 `get_need_free_disk_size(95)` 取较大值——后者是“把该分区可用空间抬到 5%”所需的字节数。所以即使 `disk` 还没写满，只要分区用到 95% 以上就会开始回收；反过来，`disk` 设得很小也不会把分区清到 5% 以上空。`disk` 写成百分比时（`disk_cache_is_radio`）目标变成“最多占用该百分比”，同样受 98% 的硬夹取。

**空闲连接回收先清当前线程，跨 selector 清理是异步的。** `kselector_manager_close_idle` 先清当前 selector 的空闲连接；本线程没有可清的就向其他 selector 投递事件，并且**每 100 ms 最多投一次**，然后返回 0。返回 0 时 `kgl_on_new_connection` 把本次 accept 判成 `kgl_connection_too_many`；即使本地回收返回正数，也要重新加锁检查实际连接计数，清理尚未释放名额时仍拒绝。因此不能承诺触发回收的首个连接一定被服务，客户端可能要在名额释放后重试。另外每个 selector 有一次“扫了没清到东西就 100 ms 内不再扫”的门（`KSELECTOR_IDLE_RESCAN_MSEC`），用来跳过还没挂读、不在 RW 列表里的空闲连接。

`idle_reclaim_regression.py` 覆盖单 selector FD 紧张、单 selector `max=20`，以及 **4 selector `max=20` 和 `max=0` 对照**。连接上限场景先完整建立 20 条 keep-alive，并在探测前逐条确认仍存活；要求 `connect max [20] reached` 日志、至少一条旧连接被关闭、5 秒内重试得到完整 200（远小于 `rw=30`），不能仅凭 200 判定饱和。多 selector 场景还核对实际启动了 4 个 selector；无限制对照要求首次就服务、旧连接零关闭且无饱和日志。Linux 实测有上限时 2 次尝试、约 0.20 秒恢复，无上限时 1 次尝试直接服务；把填充数降成 19 的负向变体会因“没有 idle 被关闭”而失败。**范围限制**：黑盒测试不控制连接被分配到哪个 selector，不能证明每次都命中远端事件分支，也不证明并发 accept 下从未瞬时超限；这些分支与计数判定另作源码核对。

`queue_budget_regression.py` 用源站事件确认 A 已占有 worker，再通过屏障同时释放 B/C；不再把客户端线程启动顺序当成服务端入队顺序。`max_queue=2` 必须恰有一个等待超时、一个立即 busy，`max_queue=3` 则两者都等待超时。把容量改为 1 或 3 来运行容量 2 的断言，分别因“两条 busy”或“两条等待”失败。

**`max_connect_info` 只影响管理页的行数。** 两个迭代器都在**递增之前**判断是否已经够数，`count` 只在通过 `vh` 过滤之后才递增，所以带 `?vh=` 查看时限制的是该 vhost 的行数。它既不影响连接接纳，也不影响任何请求预算——名字里的 “connect” 容易让人误会成连接数上限。原先的判据是 `>`，会多列一行（`max+1`），第五十五批改成 `>=` 后与配置值一致。

**头部读取超时是“空闲”计时，不是“总时长”预算。** `<timeout rw>`（默认 60 秒，解析时小于 5 秒会被抬到 5 秒）只约束**多久没收到字节**：每收到一个字节，计时器就重置。因此逐字节慢送头部（slowloris）可以让一条连接持续任意久，撑住它的只有 `connect.max` 与空闲连接回收。需要真正的“头部必须在 N 秒内收完”时，得在前置代理上做，内建没有这一维。

**`<timeout connect>` 曾经在 Linux 上被乘了三倍，而且有两种写法根本无效。** 三倍的原因不在计时器：`getaddrinfo` 的 hints 只设了 `ai_family`/`ai_flags`，没设 `ai_socktype`，glibc 于是为同一个地址返回 **STREAM、DGRAM、RAW 三条记录**（Windows 的 CRT 只返回一条 `type=0`）。`KSockPoolHelper::get_upstream` 按 `ai_next` 逐条 `kfiber_net_connect`，而 `ksocket_half_connect` 里的 `socket()` 恒用 `SOCK_STREAM`，所以三条记录其实是同一个 TCP 地址拨了三次，每次都要等满超时。修法是三处 hints 都补 `ai_socktype = SOCK_STREAM`（`kfiber.c` 的数字地址快速路径、`kaddr.c` 的解析线程、`ksocket.c` 的 `ksocket_getaddr`）。同一批还修了解析层两个不生效的写法：`<timeout connect='3'/>` 的 `connect` 属性**只在同时写了 `rw` 时才被读取**（单独写会静默退回 `rw`，而空的 `<timeout>` 文本又让 `rw` 落到下限 5 秒，实测 5.01 s 而不是 3 s）；独立的 `<connect_timeout>` 标签只改了配置变量、从没调用 `selector_manager_set_timeout`，等于完全无效。连接超时回归每次先运行 6 组无网络装置自检（正常、提前失败后重试、四次提前失败耗尽、超过上界、错误 HTTP 状态、就绪失败），验证真实 `run_case` 分支及退出清理。真实网络四次均提前返回仍为测试失败，不静默跳过。每次代理请求的客户端 socket 超时设为当前预期上界再加 2 秒，而非通用 120 秒；这不是整个脚本的绝对 wall-clock 上界，CTest 外层超时仍负责兜底。`Instance.close` 在停止进程抛错时也会关闭日志并尝试删除临时目录。

启动时混用新旧超时标签的优先级不能按 XML 行序判断：`connect=2` 与旧 `<connect_timeout>5</connect_timeout>` 共存时，两种顺序均实测为 5 秒。重复 `<timeout>` 的客户端 rw 首 body 行为也有独立观测；这不证明后续 body 的 connect 生效，更不代表热更新契约。失败诊断同时记录 realtime 与 monotonic 耗时：selector 当前使用 `gettimeofday` 墙钟，而测试使用单调时钟；在 WSL 一次临时埋点中，rw=8 的墙钟经过 8.036 秒、单调时钟仅经过 5.106 秒，且入队缓存值与直接读取墙钟一致。该次提前断连不能归因于重复节点重置 rw 或缓存时间陈旧；不据此宣称所有提前断连均同因，也未改变产品时基。断言仍失败、不按环境自动跳过或放宽。详见 `config.md`，建议只用一个现代属性格式节点。

独立属性与旧标签均已在 `connect_timeout_regression.py` 中覆盖；旧标签分别放在 `<timeout rw='8'/>` 前后及旧文本格式之后，期望均为 3 秒。另测显式 `connect=0` 回退至 8 秒、`connect=1` 抬到 2 秒。脚本共 11 组代理配置，正常路径 33 项断言，另有重复节点 rw 的 3 项检查；网络提前拒绝导致重试时断言数会增加。

**`max_post_size` 只管“构建上游请求时长度仍未知”的请求体。** 它在配置根级（`<max_post_size>`），不是 `<request>` 的属性。只有这类体才会先写入临时文件，也才受它约束；实测 HTTP/2 不带 `Content-Length` 的请求体超过上限会得到 413 且不会请求 FastCGI，而 HTTP/1 的 chunked 与带 `Content-Length` 的请求体在构建 FastCGI 请求时长度已知（20 KB、256 KB、1 MB、4 MB 均如此），走的是流式转发，**不受此项限制**。把它当成“上传总上限”会误判。

## 三、曾经的最大缺口，以及为什么默认关闭

**按 IP 的请求速率预算原先完全不存在。** `connect.max_per_ip` 只数连接，keep-alive 上一条连接可以承载任意多的请求，所以一个来源在**一条连接**上高频发请求不会触发任何内建限制。这一项已补上（`<connect req_rate>`+`req_burst`，令牌桶，按请求开始时的对端地址计数），但**默认关闭**，理由是它需要部署方自己决定语义：

- **窗口与突发**：`req_rate` 是每秒稳态速率，`req_burst` 是允许的瞬时突发。`req_burst` 缺省等于 `req_rate`，即限制为“一秒的量”；要允许成组请求就把它调大。
- **维度**：按客户端地址，不按 vhost。一个 IP 访问多个站点共享同一个桶——这才符合“限制这个来源”的意图。地址取自请求开始时的对端（`getClientIp()`，此时尚未应用按头部改写来源的标记），因此经过反向代理时限制的是代理地址，需要按真实客户端限速时应在**前置代理**上做。
- **超限行为**：返回 `429 Too Many Requests` 与 `Retry-After: 1`，**不关闭连接**；桶回填后同一连接继续可用。这比连接维度的“直接不接纳”更适合限速，因为客户端可以退避重试。
- **内存上界**：最多跟踪 8192 个地址；满员时先清理已回填的空闲项，仍满员则放行新地址且不记录（fail-open）。反过来（fail-closed）会让一次扫段把正常新客户端全部拒掉。
- **仍然推荐前置限速**：内建预算只能看到对端地址，是“最后一道”；边界更清楚、能按真实客户端与路径限速的仍是前置代理/防火墙。

排查时注意区分三者：连接被拒不进访问日志、没有状态码；速率超限是 `429`、有访问日志；上游队列满则是 `503`。

## 四、验证方式

想自己确认这些边界，最省事的是跑对应的测试：

```sh
python3 test/request_budget_regression.py build/kangle      # HTTP/1 头部块（恰好 4 MiB 与 4 MiB+1）
python3 test/digest_session_limit_regression.py build/kangle  # Digest 会话表 65536 上限（65537 次质询，约 30 秒）
python3 test/body_budget_regression.py build/kangle         # max_post_size（含 HTTP/2 无长度上传）
python3 test/http_protocol_integration.py build/kangle      # HTTP/2 并发流与头部块（含协议其余部分）
python3 test/connect_admission_regression.py build/kangle   # 连接上限
python3 test/rate_budget_regression.py build/kangle         # 按 IP 的请求速率（需显式配置）
python3 test/header_read_timeout_regression.py build/kangle  # 头部读取是空闲超时（约 25 秒）
python3 test/header_field_limits_regression.py build/kangle # 单字段宽度与字段数（HTTP/1）
python3 test/io_budget_regression.py build/kangle [openssl]       # <io buffer>/<io worker> 不是上限，max_keep_alive 水印
python3 test/auth_delay_regression.py build/kangle         # <auth_delay> 延迟的是带凭据的失败，且不占线程（约 2 秒）
python3 test/queue_budget_regression.py build/kangle       # 队列满立即 503，排队“超时”是事后判定（约 35 秒）
python3 test/connect_timeout_regression.py build/kangle     # 9 组现代/旧格式、标签顺序、零值回退与下限（约 45–60 秒）
python3 test/cache_move_regression.py                       # 死对象清理批量（一轮 1025 个）与 move 的并发门（需 g++）
ctest -R '^socket_clock_regression$' --output-on-failure    # 连接/读写超时不随墙钟跳变（Linux，子进程注入，约 20 秒）
```

`socket_clock_regression` 不修改主机时间：脚本现场用当前工作树编译 `kasync/src/kselector.c`，仅对测试子进程 `LD_PRELOAD` 注入 `gettimeofday` 偏移，用独立单调时钟计时。无跳变、前跳 30 秒、后跳 30 秒各跑读写超时、`tmo_left` 重置、读超时回调、READY 重挂四组。旧实现（`97e6a54`）在前跳场景会约 100 ms 就关闭，是该测试的敏感性对照；`--selector-source` 只用于复现这份历史对照，验收与 CI 均不传。

连接与读写的超时截止时间改用了单调时钟（POSIX `CLOCK_MONOTONIC`、Windows 性能计数器、Darwin `mach_absolute_time`），因此 NTP 校时或虚拟机时间前跳不会让连接提前超时，后跳也不需要再“补回”活动时间。**其余依赖墙钟的部分没有一起改**：HTTP `Date`／日志、`<timeout>` 之外的 block timer（定时回调按墙钟排序并随后跳校正）、HTTP/2 的流活动时间、`ksync.h` 条件变量截止时间，以及空闲连接回收的节流判断仍用墙钟；单独一次大幅前跳仍可能影响这些路径。另需注意 `active_msec` 的语义已从墙钟毫秒变为单调毫秒，直接包含内部头文件并自行入队的旧二进制扩展必须随宿主重编译；正式 KSAPI 插件使用不透明句柄，通常不触及该字段，但本轮没有专门做旧插件二进制回归。

`io_budget_regression.py` 需要 OpenSSL CLI（自签证书）和 TLS 监听：缓冲读路径正是 `<io buffer>` 唯一起作用的地方。

`request_budget_regression.py` 的写法是“把边界钉在具体字节上”：一个头部块**恰好** 4194304 字节必须换来 200，**多 1 字节**必须拿不到 200 且连接被关，之后服务仍然可用（证明关掉的是一条连接而不是进程）。两侧各失败一次才算证明：把常量降到 1 MiB，4 MiB 那一侧就变空响应；升到 8 MiB，4 MiB+1 那一侧就返回 200。边界正好落在常量上，是因为接收缓冲从 8192 开始翻倍，`8192 × 2⁹ == 4194304`，最后一次扩容恰好停在常量处。

## 五、相关文档

- `docs/config.md`：`<connect>`、`<io>`、`<request>` 的字段含义
- `docs/windows-build.md`：构建与运行环境
