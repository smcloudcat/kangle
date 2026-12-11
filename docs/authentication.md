# 认证方案：现状、边界与迁移评估

kangle 只有两种 HTTP 认证：`Basic` 与 `Digest`（`src/KHttpAuth.cpp`）。两者共用同一套口令存储（`crypt` 属性），但能接受的存储形式不同——这是选择认证方式时最容易踩的一点。

本文记录**代码实际保证什么**，每一条结论都有 `test/digest_auth_regression.py` 里的运行断言对应。凡是与 RFC 2617/7616 不一致的地方，都单独标出编号，不粉饰成"简化实现"。

## 一、两种认证各自用在哪里

| 位置 | 挑战方式 | realm | 凭据校验点 |
| --- | --- | --- | --- |
| 管理控制台（`manage` 监听） | 每个请求都要求 `Authorization`，无 cookie 会话 | 固定为程序名 `kangle` | `KHttpManage`：先比 `admin_user`，再 `verify()`，再 `verifySession()` |
| 内容站点的 `<auth>` 标记 / 认证文件 | 由标记触发 | `realm=` 属性，缺省为程序名 | `KAuthMark::checkLogin` |

管理控制台没有"登录一次、拿到会话"的概念：**每一个请求都重新验证口令**（这是它能安全地只靠 HTTP 认证、不用 cookie 的原因，也是下面迁移评估里"换 Bearer"成本高的原因）。写操作另有 CSRF 令牌绑定当前凭据快照（`include/KCsrfToken.h`）。

认证失败时的 401 响应会先 `kfiber_msleep(conf.auth_delay * 1000)`（默认 5 秒，`src/HttpCore.cpp:send_auth2`，仅当请求带了 `Authorization`）。这段等待不占工作线程，但会占住该请求的 fiber 与连接。

## 二、Digest 的实际语义

`test/digest_auth_regression.py` 的 18 项断言覆盖下表前九行；最后一行（会话表上限）需要 65537 次质询，由 `test/digest_session_limit_regression.py` 单独钉住。

| 项目 | 实际行为 | 与规范的关系 |
| --- | --- | --- |
| 挑战头 | `Digest realm="kangle", qop="auth", nonce="…"` | — |
| `algorithm` | **既不发送，也不解析**。声明 `algorithm=SHA-256` 却送 MD5 应答会被接受；真正按 SHA-256 计算则被拒 | **A-02**：不符合 RFC 7616 |
| `qop` | 只接受 `auth`。`auth-int`、缺失 `qop` 均拒绝 | 子集 |
| `nc` | 只校验"8 位十六进制"，**从不与历史计数比较** | **A-01**：未实现 RFC 2617 §3.2.2 的 nonce-count |
| `uri` | 必须与本次请求的 host/path/param 完全一致，否则 `verifySession()` 失败 | 比规范更严 |
| 客户端绑定 | 会话记录**对端 IP**（`ksocket_addr_compare` 只比地址、不比端口），换 IP 即失效 | 规范未要求，额外的纵深防御 |
| nonce | `hex(time)+hex(rand())`，服务端必须能在会话表中查到，否则即使应答算得对也拒绝 | — |
| 会话有效期 | 300 秒（`MAX_SESSION_LIFETIME`），每第 6 个垃圾回收周期清理一次 | — |
| 会话表上限 | 65536 项（`MAX_DIGEST_SESSION`）。**正好 65536 条时一条也不淘汰**，第 65537 条把最久未活跃的那条挤掉，每次只挤一条。LRU 顺序在每次成功校验时刷新（`lru.splice(lru.end(), …)`），所以先出局的是“最久没被用过”的会话，不是“最早创建”的 | — |
| `stale` | 只在"口令正确但 nonce 会话无效"时置 `stale=true`；口令错时不置 | 符合语义 |

### nonce 的随机部分有多宽

`init()` 用 `hex(time(NULL)) + hex(rand())` 拼 nonce，随机部分就是 C 库 `rand()` 的取值。这个空间在 Windows 上只有 **15 位**（UCRT `RAND_MAX == 0x7fff`），在 Linux/glibc 上是 31 位。同一秒内的质询靠 `rand()` 区分，所以连发质询会撞 nonce：

| 平台 | 结果 | 重复 |
| --- | --- | --- |
| Linux GCC 13.3（glibc） | 约 30 秒拿到 65537 个 | 多次运行 0 次、1 次重复（后者符合 2³¹ 空间的生日碰撞） |
| Windows MSVC 19.44（UCRT） | 约 20 秒拿到 65537 个 | 发出 **约 69 000** 次质询才凑够，其中 **约 3300–4500 次重复**（约 6%） |

撞上之后 `init()` 的行为是**静默丢弃**：`sessions.insert()` 返回失败就 `return`，既不创建会话也不报错。于是那个客户端拿到的 nonce 不在表里，它下一次带凭据的请求只会多发一次 `stale=true` 质询，用户无感。所以这不是安全问题（应答仍要算对，且绑对端 IP 与 URI），但它**削弱了“每个 nonce 唯一”这个前提**：Windows 上单位时间内能进入会话表的唯一 nonce 数远低于 `MAX_DIGEST_SESSION`（实测 6% 撞车）。具体成因没有逐项拆解——15 位的取值空间、以及多线程下 `rand()` 状态的独立性都可能贡献，但两者的份额未分开。`test/digest_session_limit_regression.py` 因此按“**不同** nonce 的个数”计数，并把重复次数打印出来。

### 已验证的两处弱点

**A-01 重放窗口（非完整重放防护）**

`KHttpDigestSession::verify_rq()` 里原本有一段检测 `nc` 单调性的代码，**整段被注释掉了**，只剩对端地址比较。后果：同一个 `Authorization` 头可以被重复使用——只要还在**同一 IP**、打**同一个 URI**、nonce 未过期（≤300 秒）。

用例直接钉住了这个行为：同一个头连续发两次，第二次仍返回 200。这不是"发现漏洞",而是**已知边界**：它意味着在 TLS 终止代理的日志里、或被同机进程读到 `Authorization` 的人，有 5 分钟窗口可以重放。跨 IP、跨 URI 的放大已被阻断（两条负向对照证明这两个阻断点真的在起作用）。

被注释的那段还连带让 `MAX_SAVE_DIGEST_SESSION`（120）成了**只被死代码引用**的常量：`KHttpDigestSession::recent` 列表只在注释块里 `push_back`/`pop_front`，所以这个列表永远是空的，`last_nc` 也永远不被更新。想恢复 nonce-count 校验时，这个 120 就是现成的窗口大小上限，但它现在**不对任何行为产生作用**——按"配置里有这个旋钮"去找它会白费功夫。

**A-02 只有 MD5，且 `algorithm` 参数被忽略**

服务端在挑战里不发 `algorithm`，而 RFC 2617 规定缺省即 MD5，所以合规客户端会算 MD5——互通上没问题。但它也不解析客户端声明的 `algorithm`：声明 `SHA-256` 却送 MD5 应答会被判定成功。这让"客户端和服务器对算法的理解"没有一致性保证。

### A-03 存储形式与加盐 SHA-256 不兼容

`KHttpDigestAuth::verify()` 只有两条路：

- `crypt=plain`：每个请求现算 `HA1 = md5(user:realm:password)`，因此**必须能读到口令原文**；
- 其它 `crypt`：把存储值**原样当成 HA1** 使用（`strncpy(ha1, password, 33)`）。

所以 Digest 下 `crypt=md5` 存的必须是 `md5(user:realm:password)`，**不是** `md5(password)`；写错形式只会表现为永远 401。而任何加盐哈希都算不出固定 HA1，这就是第四十一批迁移时保留 MD5 分支、并在控制台改密时记录 `ADMIN_PASSWORD_MD5` 的原因。

**推论（A-03 的严重性）**：Digest 模式下，管理口令实际以 HA1 形式落盘，而 HA1 **等价于可用凭据**——拿到它就能直接构造认证头，不需要破解口令。也就是说，在 Digest 模式下，`config.xml` 泄露 = 管理台被接管。Basic 模式存的加盐 SHA-256 反而更强（拿到也无法直接登录）。这是"Digest 比 Basic 安全"这一常见印象在 kangle 里不成立的地方：Digest 保护的是**传输**，牺牲的是**存储**。

## 三、三条迁移路径

目标不是"换掉 Digest"，而是让部署方在知情的前提下选择。三种方案都不改变现有代码路径以外的行为，破坏面从小到大：

| 方案 | 改动范围 | 传输保护 | 存储强度 | 破坏面 |
| --- | --- | --- | --- | --- |
| **① Basic + TLS**（推荐） | 零改动：把 `auth_type` 设为 `Basic`，管理端口只走 TLS | 依赖 TLS | `sha256$盐$摘要`，最强 | 明文口令每个请求都在 TLS 里传；非 TLS 端口上不可用 |
| **② Bearer / 会话令牌** | 需要新增认证类型、签发/校验、过期与撤销，并把 CSRF 校验点从"凭据快照"改成"会话" | 依赖 TLS | 可只存令牌摘要 | 浏览器不再弹认证框，需要登录页；现有 WHM 自动化、`admin_ips` 的白名单语义、CSRF 绑定全部要重做 |
| **③ 客户端证书** | 需要在 TLS 层做 `verify_client` 与主体映射 | 最强 | 不涉及口令 | 依赖证书分发与吊销；`manage` 监听当前不要求客户端证书 |

**②的风险最高**，与第十一节记录的"令牌挪出 URL"是同一件事：管理台的每个动作都是"带凭据的 GET/POST"，一旦引入会话，授权判断的时机就从"每个请求"变成"每个会话"，所有把凭据当授权依据的地方（包括 `manage_host`、`admin_ips`、CSRF 快照）都要重新审视。

## 四、建议的运维基线

1. **新部署用 `Basic` + TLS**，`crypt` 保持 `sha256`（控制台改密默认如此）。
2. 只有在客户端确实不支持 Basic 预认证（极少）时用 `Digest`，并且必须接受 A-03：配置文件里的 HA1 就是可用凭据，`config.xml` 的权限与备份策略要按"含明文凭据"对待。
3. 保留 `auth_delay`（默认 5 秒）：它对每个带凭据的失败请求生效，是暴力破解的主要成本。不要为了"登录快"把它设为 0。
4. 叠加第四十五批的按 IP 请求速率预算（`<connect req_rate=… req_burst=…>`）：`auth_delay` 拉长单次尝试，速率预算限制尝试次数，两者互补。
5. 管理面不要直接暴露在公网：`manage` 监听绑回环、前置代理做真实客户端限速、`admin_ips` 收敛来源。

## 五、仍未做

- **A-01 的修复**需要实现 nonce-count 窗口（`verify_rq` 里被注释的那段，外加 `recent` 列表的容量与并发语义），这是一次行为变更：并发请求会乱序到达，窗口必须容忍乱序，否则正常浏览器会间歇性 401。没有测试覆盖之前不动。
- **A-02 的修复**是新增 `algorithm=SHA-256` 支持，但那样 `crypt=md5` 存的 HA1 就不可用了，等于强制所有 Digest 部署改一次口令。属于破坏性变更。
- **②③ 两条迁移路径**都只有本节的评估，没有实现。

以上三项都记在审计台账 **BASE-01 的剩余部分**，与"已存在的明文配置必须真改一次口令"并列。

## 六、证据

```sh
python3 test/digest_auth_regression.py build/kangle   # 18 项，含 A-01/A-02 的行为钉桩
```

负向对照（两条都精确失败于对应断言）：

1. `KHttpDigestSession::verify_rq()` 去掉对端地址比较 → "replay from 127.0.0.2" 得到 200；
2. `KHttpDigestAuth::verifySession()` 去掉 `uri` 路径比较 → "replay against another path" 得到 200。
