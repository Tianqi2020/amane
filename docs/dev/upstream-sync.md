# 同步上游与 fork 改动规范

> 本仓库 (`example_user/amane`) 是 `sqzw-x/amane` 的 fork. 本文规定两件事: 上游更新如何并入, 以及 fork 内的改动如何写才能让以后的合并保持低冲突. 导航与设置页的专项说明见 [fork-settings-layout.md](fork-settings-layout.md).

## 现状量化

fork 相对上游的分叉规模随时用命令取得, 本文不记录数字:

```bash
git remote add upstream https://github.com/sqzw-x/amane.git   # 只需一次
git fetch upstream --tags
BASE=$(git merge-base origin/main upstream/main)
git log --oneline $BASE..upstream/main                        # 待并入的上游提交
git diff --name-status $BASE origin/main | cut -c1 | sort | uniq -c   # A=fork 新增, M=修改了上游文件
# 两边都修改过的文件 = 本次合并的冲突候选
comm -12 <(git diff --name-only $BASE origin/main | sort) <(git diff --name-only $BASE upstream/main | sort)
```

云端克隆默认是浅克隆, `merge-base` 为空时先 `git fetch --unshallow origin`.

`$BASE` 须是上次并入的上游发版点. 早得多时说明那次合并丢了上游父提交 (squash 合入或改写历史), 直接合并会把已并入的改动重新冲突一遍: 先用 `git replace --graft <fork 上那次同步的提交> <它原来的父提交> <上游发版提交>` 接回, 合并完成后用 `git replace -d` 删除.

## 节奏

- 上游发版 (`vX.Y.Z` tag) 时安排一次合并. 程序拿 `pyproject.toml` 的版本与上游最新发布比较并提醒 (`connections/collector.py::_upstream_item`, 顶栏 `version-menu.tsx`), 用户把「复制更新请求」(`upstream-update.tsx`) 发到项目聊天即为发起; 因此 fork 的 `version` 只随同步改动, 不自行升版.
- 按上游的发版点合并, 不逐个提交合并. 发版点之前若急需某个修复, 合并到该修复所在提交 (仍用 merge), 不用 cherry-pick: cherry-pick 产生的副本提交在下次合并时会与原提交重复冲突.
- 合入 GitHub `main` 不受开发版运行状态限制; 安装到用户本机开发版仍按统一重启流程, 有任务运行时不得更新本机主检出.

## 合并方式: merge, 禁止 rebase 与 squash

1. 从最新 `main` 创建分支 `sync/upstream-<上游版本>`, 执行 `git merge --no-ff <上游发版提交或 tag>`.
2. PR 合入 `main` 时**必须在本地用 `git merge --no-ff`** (作者 amane-fork、时间 UTC, 不用 GitHub 网页合并). squash 与 rebase 会丢掉上游提交这一父节点, git 不再认为这些上游提交已经并入, 下一次合并会把同一批改动重新冲突一遍.
3. 禁止把 fork 的提交 rebase 到上游之上: fork 的提交数量远大于上游增量, rebase 改写 `main` 的全部历史, 所有分支、worktree 与本机检出随之失效, 且同一处冲突要按提交逐个重复解决.

## 冲突处理

| 文件类别 | 处理方式 |
|---|---|
| `web/openapi.json`、`web/src/client/` | fork 不入库, 上游的改动表现为 modify/delete 冲突. 一律 `git rm` 保持删除, 再执行 `just generate` |
| `web/src/routeTree.gen.ts` | 不手工合并. 任取一边解决冲突标记后在 `web/` 执行 `pnpm exec vite build` (由 Vite 插件重新生成), 以生成结果为准 |
| 锁文件: `uv.lock`、`web/pnpm-lock.yaml` | 先合并 `pyproject.toml` / `web/package.json` 中两边的依赖, 再执行 `uv lock` 与 `pnpm install` 重新生成. 自动合并成功的锁文件也必须通过 `uv lock --check` 与 `pnpm install --frozen-lockfile` |
| i18n JSON | 两边的键都保留. fork 的键集中写入独立分组或文件末尾, 减少相邻行冲突 |
| fork 修改过的上游源码 | 保留上游改动, 再把 fork 的接入点 (带 `(fork)` 注释的行) 恢复. 两边修改了同一段逻辑时, 以上游的新结构为准重写 fork 的改动, 不得为保留 fork 写法回退上游修复 |
| `docs/dev/*.md` | 两边的事实都保留; fork 的例外条款 (见下节) 不得被上游文本覆盖 |
| 迁移脚本 | 见下一节 |

上游升级 ruff / ty / pyright / tsc 等检查工具时, fork 新增的代码可能出现新的检查错误. 这类错误在同步分支内修复, 算作合并工作量的一部分.

## 迁移链

fork 的迁移接在分叉点上游最后一个 revision 之后, 自成一条线. 上游新增迁移后, 合并结果出现两个 head (`test_migration_heads.py` 失败).

- **用 `uv run alembic merge heads -m "merge upstream <版本>"` 生成合并 revision** (ID 由工具生成, 不属于手写). 合并 revision 之后, 已升级到 fork head 的库在下次启动时只补充执行上游新增的迁移.
- 禁止修改上游迁移文件 (含 `down_revision`): 文件与上游不一致会在以后每次合并时冲突.
- 禁止把 fork 某条迁移的 `down_revision` 改为上游新 head: 已升级到 fork head 的库会把上游迁移视为已执行而跳过, 表结构缺失.
- [amane-pr](../../.agents/skills/amane-pr/SKILL.md) 「修改 `down_revision`, 不用 `alembic merge`」的规则只适用于尚未合入的 PR 分支, 不适用于上游迁移.
- 上游迁移与 fork 迁移操作同一张表或同一列时, 合并 revision 之外还需人工核对两边的 DDL 是否冲突; 必须在用户开发版数据库的副本上执行一次升级 (`AMANE_DATA_DIR` 指向副本目录, `uv run alembic upgrade head`).

## 合并后的检查

依次执行, 全部通过才能开 PR:

1. `uv run alembic heads` 只有一个 head.
2. `just generate` 成功.
3. `just check` (lint、format、ty、pyright、web check、测试). 失败项与 `main` 上同一命令的结果对比, 只有 `main` 上同样失败的才算既有失败.
4. 有迁移时: 空库升级与开发版库副本升级各执行一次.
5. `node web/scripts/ui-inventory.mjs --base origin/main`: 上游新加的页面与按钮定下放哪, 补上浏览器测试 ([testing.md](testing.md)「浏览器测试」); 列为「减少」的逐条确认不是合并时丢的.
6. 逐条核对下节「fork 有意偏离上游之处」: 上游本次改动涉及其中某项时, 在 PR 正文写明处理方式.
7. PR 正文列出: 上游提交范围、冲突文件与解决方式、为适配上游而修改的 fork 代码、迁移处理.

同步 PR 与其他 PR 一样, 测试通过、没有冲突就合入 (用户 12-08、12-15), 合入时保留合并提交 (用户 12-24).

## 检查脚本

`scripts/fork_lint.py` 只查 fork 加的行 (工作区相对 `scripts/fork_upstream_base.txt` 里那个上游提交新增的行): 上游文件里没标 `(fork)` 的改动块、函数内 import、global、没写理由的抑制、只改了排版的上游行; 固定属性名的 `getattr` 和没说明的 `as` 断言只报不拦 (`--strict` 才算违规). `just lint` 查后端, `just check-web` 查前端, CI 两处都跑.

- `uv run python scripts/fork_lint.py --fix`: 补标注、还原只改排版的行; 函数内 import 能挪到模块顶部的挪上去, 会成环、按条件导入、被测试替换等不能挪的写上抑制理由. 并分支遇到这些机器改动的冲突时, 丢掉机器改的那份, 在合并后的树上重跑一遍.
- **同步上游后把 `scripts/fork_upstream_base.txt` 改成本次并入的上游提交**, 否则上游新增的行会被当成 fork 的 (本地有 `upstream` 远端时脚本会直接报出).

## 回退

- 合入 `main` 前: 删除同步分支即可, `main` 未受影响.
- 合入 `main` 后: `git revert -m 1 <合并提交>`. revert 之后 git 仍认为这些上游提交已经并入, 重新合并前必须先 revert 这次 revert, 否则上游改动不会回来.
- 数据库: 已执行上游迁移的库不能被旧代码打开 (`sqlite_migrate.needs_upgrade` 拒绝高于代码的 revision). 回退代码时同时用启动迁移前自动留的 `amane.db.pre-migrate-*.bak` 恢复数据库, 或把迁移的 `downgrade` 执行到合并前的 revision.

## fork 有意偏离上游之处

上游在下列方向上的改动需要逐项判断, 不能直接接受上游写法. 每一项的契约在括号内的文档里.

| 偏离 | 上游的规则或计划 | 文档 |
|---|---|---|
| 旧 NFO 导入: 从本地 NFO 读取并参与字段裁决 | 不从 NFO 反推 Metadata; 读取本地 NFO 列为范围外 | [data-model.md](data-model.md), [decisions.md](decisions.md) |
| 演员刮削里 javdb 排队过久先放一边 (`handlers/actor_defer.py`, `ActorScrapePayload.no_defer`), ACTOR_SCRAPE 让位且不占类型名额 | 演员刮削串行等各站, 任务一直占工作位 | [task-system.md](task-system.md), [config.md](config.md) |
| 存档剧照兜底限速时等恢复, 没下完记 `wayback_stills` 站点缺口 (`handlers/archive_gap.py`) | 存档全出口 429 即放弃整段 | [proxy-pool.md](proxy-pool.md) |
| 演员名「・」连写只在每段都对得上库内演员 / 该片名单时才拆 (`crawlers/cast_names.py`, `handlers/cast_roster.py`) | 按字形拆分 | [crawlers.md](crawlers.md) |
| 同号兄弟条目 (`Metadata.variant`, 唯一键 `(number, variant)`) | 同一番号多个条目已立项 (#556), 上游实现时表结构与查询接口会与 fork 重叠 | [data-model.md](data-model.md) |
| CI 的 `pull_request` 触发不限制 base 分支 (`.github/workflows/ci.yaml`), 叠加 PR 也跑 CI | 只对 `main`、`develop` 为 base 的 PR 跑 CI | [ci.yaml](../../.github/workflows/ci.yaml) |
| NFO 按类别设定标签写法与写入元素 (`HotSettings.nfo`) | NFO 内容自定义已排期 (#102) | [decisions.md](decisions.md) |
| 超分成品另存 `resources-sr/`, 原图保留 | 超分就地覆盖原图 | [architecture.md](architecture.md), [data-model.md](data-model.md) |
| 日志页等级按钮选的是「显示哪些等级」, 默认信息及以上 (`lib/log-levels.ts`, 读回 `stores/ui.ts::logLevelFilter` 时空数组回到默认) | 一个都不选 = 全部显示, 默认不选 | [frontend.md](frontend.md) |
| 下载改为单连接流式, 删除分块下载配置 | 分块下载 | [decisions.md](decisions.md) |
| 综合评分按人数加权并做贝叶斯修正 (`Metadata.rating`) | 评分取来源顺序第一个 | [data-model.md](data-model.md) |
| 测试模式账本 `library/journal.py` 为进程级单例 | 禁止全局变量 | [architecture.md](architecture.md) |
| 网络盘断开保护: 轮询 observer 换成 `scheduler/watcher_polling.py`, native 删除经 `scheduler/removals.py` 核对, 按「磁盘上没有」删行一律经 `handlers/missing_files.py::judge_missing` | 看不到即删行, 库根读不开时监控停止. 上游新增删 `media_files` 行的路径、改 `PollingEmitter` 用法或 `FileWatcher.watch` 时受影响 | [watcher.md](watcher.md) |
| 数据三层的独立存储 (`sources.db`、`raw-pages.db`、`lineage.db`) 与 `raw` 快照的保留规则 | 无对应设计; 上游修改刮削写库与 `raw` 合并时受影响 | [database.md](database.md), [lineage.md](lineage.md) |
| 设置页布局登记表 | 设置页按 section 平铺 | [fork-settings-layout.md](fork-settings-layout.md) |
| 侧栏按 `components/layout/nav-layout.ts` 归组, `NAV_GROUPS` 原样保留只供取名称与图标; 日志、网络检测、定时任务并进别页的分页, 旧路由文件只剩空壳 (`lib/moved-pages.ts` 跳转) | 侧栏即 `NAV_GROUPS`, 每页一个路由 | [fork-settings-layout.md](fork-settings-layout.md) |
| 模型设置可填 `claude-<档>-latest` (`utils/claude_models.py`、`llm/latest_model.py`, 接入点在 `llm/model.py`; 前端 `x-widget: ModelPicker` → `model-field.tsx`), 裁决留存在同一档换型号后仍沿用 (`llm/rulings.py::get_same_line`) | 模型设置只填具体型号, 换型号即重新裁决 | [llm.md](llm.md) |
| 列表页记住上次的选择 (`web/src/lib/last-view.ts`, 登记表 `last-view-pages.ts`; 接入点在 `__root.tsx`、`main.tsx`、`app-shell.tsx` 的侧栏链接、`facet-badge.tsx`、`list-default-actions.tsx`), 不点「设为默认」也沿用; 弹窗小表与评论的排序存本机 | 只有「设为默认」保存的参数, 且只从侧栏点击时带上; 上游给路由新增地址参数时须在登记表归类 | [frontend.md](frontend.md) |
| 设置里可隐藏上游功能的入口 (`ui.hidden_features`; `web/src/lib/feature-visibility.ts` 读配置, `app-shell.tsx` 过滤导航, `meta.$metadataId.tsx` 控制播放与评论) | 无对应设计; 上游增删导航项或详情页的播放 / 评论区块时受影响, 新入口按 `featureOfPath` 补映射 | [fork-settings-layout.md](fork-settings-layout.md) |
| 来源 ID `fc2ppvdb` 改由 `crawlers/sites/fc2cmadb.py::FC2CMADBCrawler` 注册, 上游 `FC2PPVDBCrawler` 保留不注册 | `fc2ppvdb.com` 的 HTML 爬虫 (该站已迁到 fc2cmadb.com) | [content-routes.md](content-routes.md) |
| 变性/伪娘类演员标记 (`performer_flag/`, 独立 sidecar 库 `performer-lists.db` 与两张判定表; 刮削 / 演员刮削成功后追加后继任务) | 无对应设计; 上游修改刮削后继、`cascade_delete_metadata`、列表筛选参数时受影响 | [performer-flag.md](performer-flag.md) |
| FC2 社区记载出演者 (`community_cast/`, 独立 sidecar 库 `community-cast.db`; 影片详情与演员页各一个界面接入点) | 无对应设计; 上游改 `meta.$metadataId.tsx` / `actors.$actorId.tsx` 的信息列时注意接入点 | [community-cast.md](community-cast.md) |
| 每月更新演员资料 (`handlers/actor_refresh.py`, `RoutineType.ACTOR_REFRESH`, `ActorScrapePayload.only_changed`, `_fetch_site` 核对分支与 `_scrape` 的未变化提前返回) | 无对应设计; 上游改 `ActorScrapeHandler._scrape` / `_fetch_site` 的缓存与快照保留、`RoutineSubmission` 联合、`cron._execute_task` 时受影响 | [task-system.md](task-system.md) |
| JavLibrary 状态同步 (`javlibrary_sync/`, 两张主库表, `SolverBackend.post_form` 与 `HttpClient.post_form_via_solver`, `MediaMetadata.ajax_id`) | 无对应设计; 上游改 `BrowserClient` 协议、`javlibrary` 详情页解析、`TaskType` 与 worker 并发表时受影响 | [javlibrary-sync.md](javlibrary-sync.md) |
| 名称中文版 (`localized_names/`, 主库表 `localized_names`; NFO 写盘、NFO 名称同步、过期检查、头像推送与列表搜索各一个接入点; 界面 `FacetBadge`、海报卡片、片库 / 演员 / 分类的列表与详情页头) | 无对应设计; 上游改 `write_nfo` 签名、`execute_file_operations`、关键词 / 演员 / 分类搜索条件或上述组件的名字渲染时受影响 | [localized-names.md](localized-names.md) |
| 演员列表前端默认隐藏零作品演员 (`web/src/lib/actors/browse.ts` 默认传 `include_filmless=false`, 列表页可勾选包含; 后端 `include_filmless` 默认仍是 `true`) | 演员列表默认列出全部演员 | [api.md](api.md) |
| HMV 来源 (`crawlers/sites/hmv.py`, 有码默认路由末位、默认按需抓取) | 无对应来源; 上游改默认路由、`on_demand` 默认值机制或 `SiteName` 时受影响 | [content-routes.md](content-routes.md), [crawlers.md](crawlers.md) |
| 徽标 `Badge` 全局不转大写 (`theme.ts`) | 沿用 Mantine 默认大写 | [frontend.md](frontend.md) |
| 浏览页宽屏筛选面板进右侧抽屉 (`browse-page-shell.tsx` 的 `filterOpened` / `onFilterOpenedChange`, 五个浏览页的 `advancedOpen` 默认关闭且不持久化) | 宽屏筛选面板用 `Collapse` 插在列表上方, 展开状态存 ui store | [frontend.md](frontend.md) |
| 按部分重刮 (`ScrapePayload.parts`, `handlers/scrape_parts.py`, `upsert_metadata(keep_fields=)`) | 刮削只有整部一种, 站点可用 `only_sites` 限定 | [task-system.md](task-system.md) |
| 海报挑选 (`media/poster_pick.py`, `pipeline.py` 取图分支, `cover_check.py` 的放宽比例与 `JACKET_PADDED`, `GET /api/images/poster-audit`) | 海报按来源顺序取第一张可用图 | [config.md](config.md) |
| 占位图自动规则 (`media/placeholder_auto.py`, 清单里的 `calibrated_hosts` 与裁决 `by`, `POST /api/placeholders/auto-undo`) | 占位图只靠固定大小下限与手工裁决 | [config.md](config.md) |
| 交互任务提档 (`scheduler/interactive.py`, 各路由入队处标 `(fork) 交互任务提档`, `worker.interactive_priority`) | 所有任务默认优先级 0 按创建时间排队 | [task-system.md](task-system.md) |
| 重审冻结预估范围 (`reviews/rejudge/frozen.py`, 表 `review_rejudge_previews`, `ReviewRejudgePayload.preview_id`) | 重审执行整批核对, 预估后有变动整批作废 | [config.md](config.md) |
| 演员资料多源综合 (`aggregate/actor_vote.py`, `vote_fields(tiebreak_by_order=)`, 默认 `profile_sites` 顺序 `crawlers/actor/profile_order.py`) 与 javdb 按需 (`handlers/actor_javdb_gate.py`, `ActorScrapePayload.ask_javdb`, `actor_scraping.javdb_mode`) | 资料来源按注册顺序填空, 同票算冲突; 每次演员刮削都请求 javdb | [config.md](config.md) |
| 冲突审核「重审」 (`reviews/rejudge/`, `TaskType.REVIEW_REJUDGE`, 日志表 `review_rejudge_log`, `FacetDedupStatus` / `CostarStatus` 的 `WITHDRAWN`, `merge_facet_group` 与 `_void_sougouwiki_pending` 的可选参数) | 无对应设计; 上游改分类重名合并、审核表状态枚举、`TaskType` 与 worker 并发表时受影响 | [review-rejudge.md](review-rejudge.md) |
| 按需站少走一次: 触发原因补不了不请求、javdb 放第三段第二轮 (`aggregate/on_demand_gate.py`, `SiteConfig.on_demand_late`, `engine._collect_rescue` 抽出 `_run_round`); 按需站 `nothing_to_fill` / `trigger_unfillable` 跳过只写报告、不置 `state.fetched` 为 `None` (旧快照交 `_freeze_unrequested_on_demand` 冻结) | 按需站同一轮并发请求, 只要允许字段里有空就请求 | [crawlers.md](crawlers.md) |
| 工作位软让位 (`concurrency/net_activity.py`、`concurrency/slot_lease.py`、`scheduler/slot_park.py`、`WorkerConfig.max_parked`、`WebClient._send` / `WebClient.acquire` / `queue_wait` / 存档门的排队段记 `net_waiting()`) 与门前按任务优先级放行 (`concurrency/priority.py` 的 `PrioritySemaphore` 与 `task_priority`, `RateLimiters.slot`、`SpacedLimiter`、代理池名额改用它) | 排队等限速也占着工作位; 限速门前先来先得 | [task-system.md](task-system.md) |
| 代理池 (`net/proxy_pool.py`、`crawlers/archive_pool.py`、`NetworkConfig.proxy_exits`、`SiteConfig` 的 `proxy_exits` / `rate_limit_scope` / `sticky_exit` / `exit_region`、`WebClient._send` 的出口选择与换出口、`AppRuntime.exit_health`、`HttpExchangeMeta.exit` 与 `record_http(exit=)`、`archive._gated(..., *, url)` 与 `archive_still` 的 `url` 参数、`secret_scrub` 对所有 URL 值登记其中的凭据; 无账号站默认出口 `NetworkConfig.default_exits`、Cloudflare 质询暂停出口 `BLOCK_LADDER`、账号站只用一个出口、按主机的限速层次 `HOST_LIMITS` 与整站暂停、限速桶统计 `net/bucket_stats.py` 与 `WebClient(bucket_stats=)`、`GET /api/network/exits` 的 `buckets`; Surfshark 节点 `net/surfshark*.py`、`net/mihomo_exits.py`、`net/original_route.py`、`NetworkConfig.surfshark`) | 一个全局代理 `network.proxy` 与站点 `proxy`, 无出口选择; 存档只有单个 `ArchiveGate` | [proxy-pool.md](proxy-pool.md), [crawlers.md](crawlers.md) |
| 顶栏搜索主体在 `web/src/components/layout/global-search.tsx` (输入时按名字列出演员 / 系列 / 标签等分类, 用 `GET /facets/{kind}`); `app-shell.tsx::HeaderSearch` 只留片库页隐藏判断 | 顶栏搜索是 `HeaderSearch` 里的普通表单, 只跳片库 | 上游改 `HeaderSearch` 时, 把改动移植到 `global-search.tsx` |
| 分类详情主体在 `web/src/components/media/facet-detail-view.tsx` (路由 `catalog.$kind_.$facetId.tsx` 只是薄壳, 系列补全的 `series-gaps_.$facetId.tsx` 也复用); 演员详情页头在 `web/src/components/media/actor-detail-header.tsx` | 主体与页头写在路由文件里 | 上游改这两个路由文件时, 把改动移植到对应的新文件 |
| 演员数据回撤 (`aggregate/actor_withdraw.py`, `handlers/actor_withdraw.py`, `db/repos/actor_trust.py` (表 `actor_trusted_sites`), `api/routes/actor_trust.py`, 设置 `actor_scraping.withdraw_untrusted`) | 无对应设计 | [crawlers.md](crawlers.md) |
| 共演名单清洗与补抓收窄 (`crawlers/cast_names.py`, `aggregate/costar_gate.py`, `aggregate/reference_cast.py`, `engine` 的 `costar_narrow`, 设置 `scraping.costar_gap_narrow`) | 共演缺口触发整批兜底站 | [crawlers.md](crawlers.md) |
| 兜底站失败记录 (表 `rescue_failures` / `rescue_site_health`, `handlers/rescue_failures.py`, `db/repos/rescue_failures.py`, `lineage/site_gaps.py` 的 `source="rescue"`, 设置 `scraping.rescue_*`) | 兜底站失败只写日志 | [lineage.md](lineage.md) |
| 图片待审「本地已有」图的只读读取 (`api/routes/unresolved_reviews.py` 的 `/reviews/images/{id}/local`) | 无 | [review-rejudge.md](review-rejudge.md) |
| 第六批审核自动判定 · 封面: 主选封面网址带本片番号即自证身份, 不报「各站封面差别太大」「与已有本地图片不同」 (`crawlers/editions.py::url_names_number`, `check_covers(number=)`, `CoverCheck.notes`, `replace_image_reviews(notes=)`, `rejudge/image.py::judge_image(number=)`) | 无对应设计; 上游改 `check_covers` / `judge_image` 签名时保留 `number` 参数, `scrape.py` 调用处照传 | [review-rejudge.md](review-rejudge.md) |
| 第六批 · 打码还原: 片假名/拉丁字母与汉字相邻、`々` 不算紧挨的汉字; 同片各来源原始文本作证据 (`UnmaskMethod.EVIDENCE`); 多候选无证据时大模型在候选里选 (`UnmaskMethod.LLM`, `aggregate/unmask_llm.py`, `llm/adjudicator.py::adjudicate_unmask`, 门槛 `unmask.min_confidence`, 各候选打分); 重审 `rejudge/unmask.py` 重写, `settle_unmask_rejudge` / `undo_unmask_rejudge` | 无对应设计; 上游改 `_BaseAdjudicator` 或 `handlers/scrape.py` 的打码处理顺序时受影响 (`_llm_unmask` 在 `_swap_masked_sources` 之后) | [review-rejudge.md](review-rejudge.md), [llm.md](llm.md) |
| 第六批 · 演员字段: `actor_unverified` 永不挡落盘 (`handlers/unresolved.py::NEVER_GATING_KINDS`); 身体数据平票按 `actor_scraping.profile_sites` 顺序自动定 (`vote_fields(tiebreak_fields=)`, `FieldVote.tiebreak`, `Resolution.tiebreaks`, `AUTO_MAJORITY` / `AUTO_PRIORITY`); 演员字段重审搬到 `rejudge/actor_field.py` | 上游改 `vote_fields` 平票分支或 `enabled_kinds` 时保留这两处 | [review-rejudge.md](review-rejudge.md) |
| 第六批续三 · 分类重名第二条证据: `handlers/unresolved.py::NEVER_GATING_KINDS` 含 `actor_field`; 新增 `aggregate/actor_second_evidence.py` 与 `aggregate/actor_pair_settle.py` (只由 `StageNameUpdater.pair_check` 调用), `StageNameUpdater.second_evidence / hard_contradictions` 与 `rejudge/facet_dedup.py` 在独立作品不足时自动合并, `facets.py::get_pair_cast_context` | 上游改 `enabled_kinds` 或 `StageNameUpdater.apply` 时保留这几处 | [review-rejudge.md](review-rejudge.md) |
| 第六批 · 共演与分类重名: 名单里已有 / 同一实体 / 只有旧 NFO 给出的共演不进待审 (`scrape._drop_listed_costars`); 演员刮完自动重判挂着他名字的待审共演 (`handlers/actor_costar_recheck.py`, 挂在 `ActorScrapeHandler._finished`); sougouwiki 别名为短假名、共用别名或一方零作品时不算证据 (`actor_stage_name.is_short_kana` / `_link_weakness` / `has_no_films`) | 无对应设计; 上游改演员刮削完成钩子或共演判定时受影响 | [review-rejudge.md](review-rejudge.md) |
| 第六批 · 旧 NFO 与身份核对 (12-19 起改为): 旧 NFO 只在网上完全没有值时兜底 (`handlers/legacy_nfo.py`), 不比对、不进身份证据 (`handlers/file_witness.py`) | 上游仍拿旧 NFO 与网上比对、裁决; 同步时按本条取舍 | [llm.md](llm.md), [task-system.md](task-system.md) |
| 第六批续 · 演员字段「库内」一票 (Q207): 库内值 (来源是真实站点或手填、本次不在场; 旧 NFO / 来源查不出的不算) 作为 `LIBRARY_SITE` 一组参与 `vote_fields(library=)`, 生日也加入 `TIEBREAK_FIELDS` (平票按来源顺序), 库内值卷进平票时不让来源覆盖 (生日差 1 年以上 / 身体数据差出容差转冲突待审); 疑似同一人的旧 NFO 演员不再记共演待审 (删 `scrape._add_duplicate_costars` 循环、`review_retry` 的 `add_costar_suspects`、`conflict_rules.duplicate_costar_entry`); Claude CLI 限额判定收窄为 CLI 提示格式 (`llm/claude_cli.py::_LIMIT_PATTERNS`) 并把原始报错前 500 字记进冷却日志; 重审 AUTO 写演员值与行结案、日志同一写事务 (`rejudge_apply_row(in_transaction=)`, `apply_corrections_in_session`) | 无对应设计; 上游改 `merge_actor_scrape_result` / `resolve_site_results` / `vote_fields` 签名时保留 `library` 参数, `actor_scrape._resolve_identity` 照传 | [review-rejudge.md](review-rejudge.md) |
| 影片版本 (`release_version/`, 设置 `release_versions`, 表 `metadata_release_versions`, `cascade_delete_metadata` 一行) 与字段分歧按版次比 (`aggregate/disagreement.py` 的 `kinds` / `demoted` / `file_minutes` 参数, `engine` 调用处照传) | 无版本概念; 字段分歧跨所有站计多数 | [fork-special-edition.md](fork-special-edition.md) |
| Q207 收紧 (用户 12-18): 库内值只有「多源核对采用」(采用时 >= 2 个独立来源组给出同一个值, 依据记在 `Actor.field_sources["<字段>#basis"]`, 见 `aggregate/actor_basis.py`) 或「人工审定」(待审里点保留 / 来源 `manual`) 才算一票; 旧 NFO、单一来源、来源不明的不算; 新增 `vote_fields(stored=)` + `stored_values`: 新值只有一个独立来源、与库里有真实来源但没核对过的生日差一年以上 -> 保留库内值转人工审 (`FieldVote.single_source`, 重审同样); 生日错开一天或只差年份的几种写法一起计票 (`aggregate/birthday_slip.py`, 接入点在 `vote_fields` 平票处与末尾、`resolve_site_results`、`demote_birthdays`); 存量用缓存重算 (`ACTOR_SCRAPE use_cache=[metadata]`, 不联网) 补依据 | 无对应设计; 上游改 `vote_fields` / `resolve_site_results` / `library_values` 时保留 `library`、`stored` 参数与 `#basis` 保留键, `merge_actor_checked` 记依据、`unresolved.resolve_actor_field_review` 记人工依据 | [review-rejudge.md](review-rejudge.md) |
| 完整度的「来源没有」要等能给这一项的站都答复过 (表 `online_checks`、`handlers/online_check.py`、`db/completeness.py::_unchecked_sql`), `missing_required` 不含「来源没有」、另有 `required_source_none` | 只看已有快照, `missing_required` 含「来源没有」 | [lineage.md](lineage.md), [api.md](api.md) |
| 图片代理原址没缓存时按 DMM 剧照的存档键取 (`api/routes/resources.py::proxy_image`); 完整度的图片项只认真下到的资源 (`api/routes/metadata.py::_ObtainedImages`、`db/repos/metadata.py` 的 `missing_downloaded` / `usable_resource_keys`) | 无 | [data-model.md](data-model.md), [api.md](api.md) |
| 代理端点 `/resources/proxy` 的「已下架」判定随 coalesce 共享给并发等待方, 上游答 404 / 410 回 404 并进负缓存 (`api/routes/resources.py`, `app/proxy_failure_cache.py`; Q208) | 失败一律 502, 各请求自己判定 | [api.md](api.md) |
| r18 镜像同片商品查询在一次刮削内共用, `anchor_cid` 先查成锚点行再与整行锚点走同一路径 (`crawlers/r18dev/edition_cache.py`, `edition_lookup.py`; Q179) | 无对应设计; 上游改 `find_edition_rows` 或 DMM 版次选择时受影响 | [crawlers.md](crawlers.md) |
| 下载失败 404 / 410 记 WARNING 而非 ERROR (`WebClient.download`; Q220) | 一律 ERROR | [crawlers.md](crawlers.md) |
| HEAD 核对: 同主机连续 3 次 405 后 6 小时内不再发, 交回 `RemoteInfo.skipped` (`WebClient.head_info`, `ResourceStore` 记「跳过」; Q221) | 每次都发 HEAD | [crawlers.md](crawlers.md) |
| 上游占位图记录落盘跨重启保留, 变动合并延迟写盘, 关闭时 flush (`ResourceStore._mark_placeholder_dirty` / `flush_placeholder_memory`, `upstream_placeholders.json`; Q201) | 只放内存 | [data-model.md](data-model.md) |
| 演员身份核对: 不在场站的锚按当前库里影片重算, 清空档案同时删身份判定记录 (`aggregate/actor_identity.py::prior_anchor_sites`, `db/repos/facets.py`; Q198) | 沿用上次的判定 | [crawlers.md](crawlers.md) |
| 用户手动发起的管理类任务入队优先级高一级 (`api/support/task_resolve.py::MANAGEMENT_TASK_TYPES`; Q224) | 一律优先级 0 | [task-system.md](task-system.md) |
| 规则变更登记表与只读接口 (`lineage/rule_changes.py`, `api/routes/lineage.py`; Q182 ③); 影片规则登记、启动后自动重算采用与 CI 漏登记检查 (`lineage/rule_changes_movie.py`, `handlers/rule_rerun.py`, `scripts/check_rule_registration.py`) | 无对应设计; 上游改 `lineage.db` 判定表结构时受影响 | [lineage.md](lineage.md) |
| 媒体库多文件夹: `Library.extra_paths` 列 (迁移 `e7c2a9d41b58`), `roots` / `root_of` / `root_for` / `contains`; 扫描接力、监控每个文件夹一条 (`scheduler/watcher.py::_watches` 改为列表)、整理清点按 `contains`、各处理环节取文件所在文件夹 | 一库一根目录; 上游加改库根的地方时, 拿文件取根要用 `root_for`, 列全部库根要展开 `roots` | [data-model.md](data-model.md) |
| 整理前拦截空占位符: 视频与附属文件路径里有字段没有值就不落盘、写进整理记录 (`organize/template.py::TemplateEngine.unknown_fields`, `organize/path_templates.py::missing_template_fields`, `handlers/file.py`); 系列库里 `(自定义)` 文件夹的单集片不再豁免, 算放错 (`organize/misfit.py::is_misfit`) | 渲染成 `Unknown` 照常落盘; `(自定义)` 文件夹豁免 | [data-model.md](data-model.md) |
| `web/openapi.json` 与 `web/src/client/` 不入库 (`.gitignore`), `Justfile` 删除 `_check-openapi`、`check-web` 依赖 `generate`, `Dockerfile` 增加 `openapi` 阶段 | 生成物入库, CI 比对漂移 | [frontend.md](frontend.md) |
| 选路径弹窗: `GET /files/roots` 列盘符 (含映射网络盘的目标)、放行文件夹; 前端「此电脑」、后退 / 前进 / 向上、未放行的盘灰显 (`api/routes/files.py`, `web/src/components/path-picker/`) | 只能在安全目录里浏览 | [api.md](api.md) |
| 破解影片的「AI破解」与模型名两个标签 (`handlers/crack_tags.py`, 模型表 `cloud115.crack_models`; 接入点在 `handlers/scrape.py` 类别收敛之后, `data/genre_seed.json` 一条) | 破解来源标识并入识别关键词, 不写标签 (#583) | [cloud115.md](cloud115.md) |
| 外部程序统一登记、检查新版与更新 (`src/amane/dependencies/`, `api/routes/dependencies.py`, `web/src/components/dependencies/`, 设置 section `dependencies`; 接入点 `sr/binary.py::_install_dir`、`llm/local_service.py::_program`、`app/bootstrap.py`) | 超分程序版本固定, 其余由用户自己更新; 本机服务、CLI、浏览器、psql 的设置分散在各页 | [dependencies.md](dependencies.md) |
| 数据库备份按库分层保留并在后台清理, 新备份先写 `.part` 并做完整性检查 (`db/backup_retention.py`, `db/backup_check.py`, `db/backup_new.py`, `db/backup_judge.py`, `db/backup_state.py`, `db/backup_trash.py`, `db/backup_files.py`, `app/backup_janitor.py`, `api/routes/backups.py`; 接入点 `db/sqlite_migrate.py::backup_sqlite_database` 末尾一处、`app/bootstrap.py`、`app/data_usage/clear.py`) | 做完备份按修改时间只留最新 5 份 (`prune_migrate_backups`, 函数与测试保留, 不再调用) | [database.md](database.md) |
| 视频转码 (`src/amane/transcode/`, `api/routes/transcode.py`, `web/src/components/transcode/`, 设置 section `transcode`, `TaskType.TRANSCODE_REPLACE`; 接入点 `app/bootstrap.py`、`app/runtime.py`、`sr/gpu_guard.py::_NON_LLM_TASKS`) | 无对应设计; 上游改 `media_files` 的字段、任务互斥表或显存判断时受影响 | [transcode.md](transcode.md) |
| 合集识别 (`src/amane/compilation/`, `api/routes/compilations.py`, `web/src/components/compilation/`, 设置 section `compilation`, `TaskType.COMPILATION_SYNC`; 接入点 `app/bootstrap.py`、`app/runtime.py`、`handlers/scrape.py` 的种类标签、`handlers/file.py::OrganizeHandler` 的整理去向、`localized_names/nfo.py::nfo_view`、影片列表的筛选与角标) | 无对应设计; 上游改整理去向或影片列表接口时受影响 | [compilation.md](compilation.md) |
| 命令行 `amane upgrade` 只提示「这是改过的版本, 请合并上游后自己打包」(`cli/internal/app/upgrade_fork.go` 的开关 `upstreamUpgradeEnabled`, 接入点在 `app/upgrade.go`; `doctor` 提示、帮助与 Skill 文本同改), 接入引导 `/api/agent-guide` 不给上游下载地址 (Q350); 软件里的版本检查照旧 | `amane upgrade` 与接入引导从上游 Releases 下载 CLI | [agent.md](agent.md) |
| curl_cffi 应答的 JSON 一律用标准库解析 (`net/remote_json.py::response_json`; 接入点 `net/http.py::get_json` / `post_json`、`net/browser.py` 的 solver 应答、`performer_flag/fetch.py`、`cloud115/web_api.py::request_json`), 不调 `Response.json()`: 装了 orjson 时它走 `orjson.loads`, 其键名缓存跨请求共用且只比哈希 (GHSA-8w9h-qcf8-jg86, 无修复版). orjson 只由可选组 browser 带进来, 不是直接依赖. 出修复版并升级后可改回 | 直接调 `resp.json()`. 上游新增对 curl_cffi 应答的 `.json()` 时改用 `response_json` (`tests/net/test_remote_json.py` 会拦) | [crawlers.md](crawlers.md) |
| r18 导入 (`crawlers/r18dev/importer.py`; Q373 / Q374): 失败或取消时删临时库, 换名改为「旧库改名让位 → 临时库改正式名 → 删旧库」并可改回, 已有只读角色写入设置里的密码 (带超级用户 / 建角色 / 建库权限的不改) | 临时库只在 schema 校验失败时删; 先 DROP 旧库再 RENAME; 已有角色不改密码 | [crawlers.md](crawlers.md) |
| r18 每周更新 (`crawlers/r18dev/importer.py`、`affected.py`、`database.py`, `crawlers/r18dev_version.py`, `handlers/r18_import.py`、`r18_rollback.py`, `scheduler/cron.py`、`worker.py`): 默认只检查不导入 (`r18.auto_import`), 程序 UA 与存储桶退路, 分段 ETag、行数与本库影片查不到两道门槛, 留上一版 `<库>_prev` 与「R18 退回上一版」任务, 版本写进库内 `amane_import_meta`, 受影响清单 `r18_affected/`, 没过门槛的包不重下, 导入与退回用 advisory lock 互斥, 读库连不上算没取到 (`R18Unavailable`); 定时任务的 `r18_import` 用 `R18ImportRoutineSubmission` (只有 `force`) 替掉 `R18ImportSubmission` | 有新包就导入、不留上一版、没有核对门槛与清单, 读库出错按查不到; 上游改 `R18ImportSubmission`、`R18Config`、导入流程或读库模块时要跟着改 | [crawlers.md](crawlers.md) |
| 限速与取数 (Q374): wikipedia 发往 www.wikidata.org 的请求经主机门 (`WikipediaActorCrawler._wikidata_json`); theporndb 演员与 stash-box 的 GraphQL errors 记为来源失败; 同号条目里没有片长吻合的时超过 `SAME_NUMBER_PROBE_LIMIT` 接着抓 | wikipedia 直接请求; errors 当未命中; 只抓前几个 | [crawlers.md](crawlers.md) |

新增偏离时在本表登记一行, 并在对应文档里写明例外条款.

## fork 内改动的写法

目标是让上游文件里的 fork 改动尽量少、尽量集中, 合并时可据此识别.

- **新功能实现在新模块**: 在 fork 自有的文件或子包里实现 (现有的如 `src/amane/lineage/`、`src/amane/sources/`), 上游文件只保留一处调用、注册或登记.
- **上游文件里的接入点标注 `(fork)` 注释**: 注释写明接入的功能, 合并冲突时据此识别哪些行属于 fork. 新增的可选参数默认值保持上游原行为.
- **标注的口径**: 一个改动块里或它前后 3 行内有 `(fork)` 即算标了; 写在本身已标注的 fork 新增函数里的改动不用再标; 只改 import、注释、文档字符串、空行的块不用标.
- **不在上游文件里附带修改无关代码**: 不重排、不重命名、不重新格式化、不调整导入顺序. 上游文件的缺陷修复保持最小改动, 有条件时同时向上游提 Issue 或 PR.
- **配置只增不改**: 新字段或新 section 按 [config.md](config.md) 增补; 不修改上游字段的名字、类型与默认值. 必须改变上游默认行为时, 新增开关并在 fork 的默认配置里打开.
- **不删除上游文件或字段**: 不再使用的上游配置与代码保留到上游自己删除; 确需删除时在上节登记.
- **迁移**: fork 迁移照常用 `alembic revision` 生成, 不修改上游迁移. 上游旧迁移调用现行解析函数的, fork 改了函数后旧库升级结果会与上游不同, 清单与差别见 [database.md](database.md) 的「迁移工作流」; 合并后的改动碰到 `parse_file_info`、`nfc_path`、`path_key` 时对照那张表.
- **文档**: fork 专属的机制写入 fork 新增的文档或现有文档的独立段落, 不改写上游段落的原句; 例外条款写在上游规则所在的同一句或紧随其后.
- **前端**: 新组件写入新文件; 上游组件只增加可选属性, 不传时行为与上游一致. i18n 键写入独立分组.
