# 代理池 (fork)

多个代理出口组成一个池, 站点按名字挑选出口; 被限速 (429) 或连不上的出口自动冷却并换下一个. **不配置 `network.proxy_exits` 时行为与旧版完全一致.** 代码在 `src/amane/net/proxy_pool.py` (路由与冷却)、`src/amane/crawlers/archive_pool.py` (存档门的多出口版)、`src/amane/api/routes/proxy_exits.py` (状态接口), 上游文件只留 `(fork)` 接入点.

## 配置

- `network.proxy_exits: dict[名字, ProxyExit]`: `url` (带协议; 含密码, 按 `x-secret-bound-to` 随地址绑定, 改地址要走 rebind 确认)、`region` (`jp` / `other` / `unknown`)、`enabled`、`max_concurrency` (默认 8, 全部站点合计)、`egress_group` (公网 IP 相同的出口填同一组名: 冷却合并计算, 留空 = 以名字为组). 名字限小写字母 / 数字 / `_` / `-`, `direct` 与 `global` 保留.
- 站点 `SiteConfig` 新增四个字段: `proxy_exits` (有序出口列表, 元素可写池里的名字、`direct`、`global`、`@pool`=池里全部可用出口; 留空 = 沿用 `use_proxy` / `proxy`)、`rate_limit_scope` (`site` / `exit`, `exit` = 每个出口各按站点限速算一份)、`sticky_exit`、`exit_region` (`any` / `jp` / `non_jp`; `direct` 与 `global` 地区未知, 选了 jp / non_jp 就不参与).
- `javdb` / `javlibrary` 的 `rate_limit_scope` 强制为 `site` (登录态与按账号限速, 配置校验也拒绝 `exit`). `wayback_dmm` / `wayback_official` 默认 `proxy_exits=["@pool"]`、`rate_limit_scope="exit"`.
- 浏览器渲染与 solver 不走出口池, 仍按 `network.proxy` / 站点 `proxy`.

## 路由与冷却

- `ExitRouter.begin(url, site)` 取出该站点的出口计划 (`SitePlan`) 并选出口: 粘性站点固定首选 (只有它不可达才换); 非粘性按「在途数最少」选. `WebClient._send` 在发送前后调用 `begin` / `permit` / `ok` / `failed` / `failover` / `release`.
- `ExitHealth` 跨热重载重建共享 (挂在 `AppRuntime.exit_health`, `build_network_stack(exit_health=)` 传入): 429 冷却按 `egress_group` + 主机记 (30 / 60 / 120 / 300 / 600 秒阶梯, 有 `Retry-After` 取较大者), 连接失败 (curl 5 / 7 / 97, 或 28 且消息含 connect) 按出口记「不可达」(60 → 300 秒), 并换下一个 (粘性也换; 被 `pin_exit` 钉住的不换).
- 全部出口冷却时: 最早恢复不超过 30 秒就等, 否则抛 `RequestError(429, "exits_cooling")`; 全部不可达抛 CURL 类 `exits_down`.
- 调用方把 429 放进 `fail_fast_statuses` (存档来源) 或请求被 pin 时, `WebClient` 不冷却也不换出口 (由调用方的门处理, 避免双重计数); 单出口的存档仍走旧 `ArchiveGate`, 行为不变.
- 限速器按 `rate_limit_scope=exit` 以 (主机, 出口组) 为键; `rate_limit_scope=site` 仍以主机为键.

## 存档门

`ArchiveGatePool` (`crawlers/archive_pool.py`) 在存档来源配了多于一个出口时替代单个 `ArchiveGate`: 每个 (出口组, 主机) 一个门 (串行 + 最小间隔 4 秒), 429 冷却 30 / 60 / 120 秒阶梯、封顶 600 秒, 最多换 3 个出口; 全部冷却且最早恢复超过 60 秒时按旧口径抛 `RATE_LIMITED` (`detail="cooldown"`). 门池经 `ExitHealth.extra("archive_gates", ...)` 挂在 health 上, 跨重建共享. 无路由 (测试桩) 或单出口走旧门.

## 观测与界面

- http exchange 的 `exit` 字段: 池内记出口名, 池外记 `direct` / `site` / `global`. 日志只写出口名, 不写地址.
- `GET /api/network/exits` 返回各出口的不可达秒数与各主机冷却秒数 (进程内状态, 重启清空); 网络设置页顶部「出口状态」卡片每 15 秒刷新.
- 站点设置的出口选择器 (`ProxyExitPicker`) 选项取自**已保存**的 `network.proxy_exits`; 名字不在池里时黄色提示, 条目照留.
