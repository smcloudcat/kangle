# R7 第一阶段：控制台依赖与构建维护

日期：2027-01-02，UTC+8。候选仍位于隔离分支
`codex/sqlite-reload-guard-20270102`，未提交、推送或部署；没有连接生产服务器。
本阶段仅完成 R7 的 npm 控制台部分，**不包含 SQLite 升级或原生依赖 SBOM**。

## 版本与来源

先对官方 npm registry 元数据、引擎及 peer 要求进行查询，再协同修改清单、重新生成
锁文件。未执行 `npm audit fix --force`、未添加掩盖告警的 overrides。

| 包 | 原锁版本 | 新锁版本 |
| --- | --- | --- |
| Vue | 3.5.13 | 3.5.49 |
| Vue Router | 4.5.0 | 4.6.5 |
| Vite | 6.0.3 | 8.4.6 |
| @vitejs/plugin-vue | 5.2.1 | 6.1.2 |
| vite-plugin-vue-devtools | 7.6.8 | 8.2.1 |
| Vitest | 3.2.7 | 5.1.2 |
| vue-tsc | 2.1.10 | 3.4.5 |
| TypeScript | 5.6.3 | 5.9.3 |
| @vue/tsconfig | 0.7.0 | 0.9.1 |
| npm-run-all2 | 7.0.1 | 8.0.4 |

Router 保留 4.x，TypeScript 保留 5.9，不在同一阶段引入其更新主版本的迁移。
新清单声明 Node `^22.12.0 || ^24.0.0 || >=26.0.0`、npm `>=10`；
`console/.npmrc` 启用 `engine-strict` 并指向官方源。实际核对了从项目根目录使用
`npm --prefix console config get` 时 registry 和 engine-strict 均生效。
这会拒绝旧 Node 工具链，是开发/构建环境的兼容性变化；原生管理端构建不需要 Node。

所有锁定 tarball 均来自 `https://registry.npmjs.org/`，并带 SHA-512 integrity。
锁文件 SHA-256：

```text
ae9c1972c6ba7687e76c1e02b463630364e1d23af953443e076d0d8c491cb936
```

## 构建行为

- Vue DevTools 插件仅在开发 `serve` 模式启用，开发服务器明确绑定 `127.0.0.1`；
  `/core.whm`、`/csrf_token` 的现有代理均保留。未添加公网 Host 或 CORS 放行。
- 显式保留 Vite 6.0.3 原有目标：`es2020/edge88/firefox78/chrome87/safari14`，
  避免新版默认目标悄然抬高浏览器下限。这不提供 API polyfill，也不是旧浏览器实测承诺。
- 修复组合脚本的参数透传，改为 `run-p type-check "build-only -- {@}" --`。
  Linux 验证先发现旧写法丢失 `--outDir`、把路径当作项目根目录；修正后 Windows/Linux
  均成功构建到含空格的隔离目录。CI 也改走 `npm run build -- --outDir ...` 验证此入口。
- 新增 4 项构建回归：生产插件与浏览器目标、开发代理、真实生产模块图、锁文件/清单一致性。
  模块图检查懒加载引用均有产物、不含开发插件/测试模块或 Vite 客户端。
  Router 的正常 `@vue/devtools-api` 依赖不等同于开发插件；不以模块名称中的
  `devtools` 字样作笼统拒绝。测试显式隔离 NODE_ENV，避免开发配置污染生产构建观察。

## 审计与清单

对同一隔离基线锁文件重新采集，再对新锁文件复查：

| 检查 | 改动前 | 改动后 |
| --- | --- | --- |
| 完整锁文件 npm audit | 19 个受影响包条目 | 0 |
| critical / high / moderate / low | 5 / 9 / 4 / 1 | 0 / 0 / 0 / 0 |
| Linux Node 22/npm 10 独立复核 | 未作为新版本结果 | 0 |

这是 2027-01-02 registry 的包条目审计结果，不是独立漏洞数量或可利用链数量。
旧结果涉及 Vue 服务端渲染、开发服务器及工具链等不同适用条件；本项目为 SPA，
没有据此认定生产运行了 Vite 开发服务器。0 告警不等于完整源码安全审计或未来无新公告。

CI 现在在锁定安装后执行完整依赖审计，不省略 devDependencies；任何等级告警或审计
服务失败均阻断后续构建，没有 `continue-on-error`。构建后生成 CycloneDX npm 清单，
与控制台产物一同保留 7 天。这不是周期巡检或原生二进制 SBOM。
本机 Windows 清单为 CycloneDX 1.5，含 178 个组件，已检查 JSON、唯一组件引用、
依赖图引用完整及关键工具存在；未声称完成全套外部 schema 校验。
清单描述当前平台的已安装构建依赖，不能把其中所有工具都算作浏览器运行时代码。

## 验证结果

| 环境 | 实际结果 |
| --- | --- |
| Windows Node 26.13.1 / npm 12.2.3 | 干净 `npm ci`、强制类型检查、44/44 测试、组合生产构建通过 |
| Windows Node 22.24.0 / npm 12.2.3 | 再次干净 `npm ci`、44/44 测试、类型与含空格输出路径的组合构建通过 |
| Linux WSL Node 22.24.0 / npm 10.9.9 | 干净 `npm ci`、44/44 测试、类型与含空格输出路径的组合构建、锁审计通过 |
| CI 依赖契约 | Windows/Linux 各 6/6，通过原有及新增 9 组前端负对照；优化模式拒绝检查通过 |
| Windows IOCP 真实安装包 + Chromium | 三个设置页保存/刷新、保留未编辑值、真实写入失败、后续成功保存、双标签页冲突及重新读取通过 |
| 桌面/手机 | 1280/390 宽度截图与无水平溢出断言通过，已人工查看资源页和冲突状态截图 |

44 项 = Node 10 项（其中新增构建 4 项）+ Vitest 34 项（CSRF 23、HTML 清理 11）。
CI 契约结果不是 GitHub Actions 全工作流远端成功的证明。

Node 22 官方 Windows 程序和 Linux 压缩包均按同版本官方 SHASUMS256 核对；工具均位于
隔离本地目录，未切换系统默认 Node 或修改全局 npm 配置。Windows/WSL 控制台源码忽略
CRLF 后一致，两侧补丁检查通过；不同平台产物不作逐字节可复现承诺。
主程序和模块未因本阶段重新编译，Windows 主程序哈希仍为 R5/R6 的
`14803a34e8895ff5433cdc3f462eb98a0b39154061947e49fde3a5467c77472b`。

主要本地证据：

- [升级前审计](G:/github/kangle/.workbuddy/console-dependencies-before-2027-01-02.json)、[升级后审计](G:/github/kangle/.workbuddy/console-dependencies-after-2027-01-02.json)、[Linux 审计](G:/github/kangle/.workbuddy/console-dependencies-audit-linux-node22.json)
- [Node 26 测试](G:/github/kangle/.workbuddy/console-dependencies-tests-node26-final.log)、[Node 22 测试](G:/github/kangle/.workbuddy/console-dependencies-tests-node22.log)、[Linux 测试](G:/github/kangle/.workbuddy/console-dependencies-tests-linux-node22-final.log)
- [Windows Node 22 构建](G:/github/kangle/.workbuddy/console-dependencies-build-node22.log)、[Linux Node 22 构建](G:/github/kangle/.workbuddy/console-dependencies-build-linux-node22-final.log)
- [Windows CI 契约](G:/github/kangle/.workbuddy/ci-dependency-order-r7-final.log)、[Linux CI 契约](G:/github/kangle/.workbuddy/ci-dependency-order-r7-linux-final.log)
- [真实服务浏览器验收](G:/github/kangle/.workbuddy/console-dependencies-browser-windows.log)、[手机截图](G:/github/kangle/.workbuddy/console-dependencies-screenshots-windows/resource-390.png)
- [CycloneDX 清单](G:/github/kangle/.workbuddy/console-sbom-2027-01-02.json)

## 边界与下一步

未单独测试 Node 24、精确最低 Node 22.12、每个旧浏览器、所有控制台业务页面、Linux
浏览器或新的全服务 CTest/sanitizer/负载/长稳。WSL 缺少 ensurepip，尝试建立浏览器
venv 未成功，未通过修改系统 Python 或安装系统软件掩盖该缺口；Linux npm 验证已完成。
所有真实管理操作均在本机临时安装副本中，测试后停止服务，不对外开放常驻管理接口。

下一阶段处理 R7 原生部分：Windows 干净检出仍使用 SQLite 3.38.5 回退，Linux 既有
构建使用系统 SQLite 3.45.1。需选择兼容维护版本、记录实际编译/运行来源及发行版补丁
信息，补齐原生依赖清单，再重跑 SQLite 错误保活和跨后端发布回归。
本阶段没有修复这个旧回退版本，SQLite 升级也不能替代已经完成的 R2 错误传播修复。
R8 完整交付矩阵及 R4 生产容量确认继续待办。

后续原生阶段已完成 SQLite 回退升级与部分直接原生清单，累计发布门禁的新失败和后续优先级见 [原生依赖维护记录](native-dependencies.md)。上文保留本前端阶段的历史状态。
