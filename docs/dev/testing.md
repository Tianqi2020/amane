# 测试

> 运行方式见 `just test`. 爬虫 TOML 见 [crawler-testing.md](crawler-testing.md). 夹具路径见下; 测试范围与禁止形态见文末.

优先使用现成 fixture, 不能自建引擎: `repo` / `resource_store` (`tests/conftest.py`) 已拷 head schema; HTTP 经由 `client` 或 `make_app` (`tests/api/conftest.py`), 后者会 `copy_schema` 并把 `worker.poll_interval` 压到配置下限.

必须自开文件库时调用 `copy_schema` (`tests/schema_template.py`), 不能在每个测试里 `create_all` / Alembic. **例外**: 测迁移本身必须从空文件起步. GET `/config` 全量相等用 `hot_for_tests()`, 不能与裸 `HotSettings()` 比较 (夹具 poll 不是生产默认). 真文件系统的 watcher 集成把 `observer_timeout` / `check_interval` 收到 0.1 / 0.05; 否定断言用短 `wait_for(duration=…)`, 先后顺序用事件判据 (`tests/helpers.py::LoopProgressProbe`), 条件等待上限用 `tests/helpers.py::LOAD_TOLERANT_TIMEOUT`; 不能用 sleep 长短或真实耗时代替同步原语 — 超售的 CI runner 上单次事件循环轮转可达数百毫秒.

(fork) 前端单元测试 (`web/src/**/*.test.{ts,tsx}` 与 `web/vite-lan-access.test.ts`) 由 `just check-web` 运行, CI 随 `just ci-static-web` 执行 (只在 Linux), `ci-test` / `ci-windows` 不含.

## 测试分层

语义在哪一层实现, 就在哪一层测. HTTP 集成必须存在, 但不能用 `client` 覆盖 repo / 纯函数已经覆盖的表.

| 语义 | 测试位置 | HTTP 只留 |
|------|--------|-----------|
| 分类 rename/merge/delete/规则 | `tests/db/test_facets.py` | `tests/api/test_facets_write.py` 状态码与 JSON |
| 标签译名表 repo / 刮削翻译标签 / 字形转换 / 补救任务 / 剩余标签翻译 / 旧 NFO 生成型标签 | `tests/db/test_tag_translations.py` · `tests/handlers/test_tag_translation.py` · `tests/handlers/test_tag_translation_repair.py` · `tests/handlers/test_tag_translate_leftover.py` · `tests/handlers/test_nfo_tag_repair.py` · `tests/parsing/test_generated_tags.py` · `tests/utils/test_utils.py` | `tests/api/test_tag_translations.py` 状态码与分类页改名联动 |
| 标签类别表 (判定纯函数 / 管线与补救任务 / 大模型答复解析) | `tests/parsing/test_genre_canon.py` · `tests/handlers/test_genre_canon.py` · `tests/llm/test_genre_judge.py` | `tests/api/test_genres.py` 改显示名联动、待审判定 |
| 比对键 / 写库期按键归一 / 查重审核 repo | `tests/utils/test_name_key.py` · `tests/db/test_facet_key_align.py` · `tests/db/test_facet_dedup_reviews.py` | `tests/api/test_facet_dedup_reviews.py` 状态码与同步任务 |
| 演员最新艺名 (sougouwiki 解析 / avbase 与库里影片的署名 / 采信门槛 / 改名并入 / 存量核对) | `tests/crawlers/test_sougouwiki.py` · `tests/crawlers/test_actor_avbase_credits.py` · `tests/aggregate/test_latest_stage_name.py` · `tests/aggregate/test_film_name_credits.py` · `tests/db/test_actor_stage_name.py` · `tests/handlers/test_actor_stage_name.py` | — |
| (fork) FC2 社区记载 (fc2cmadb 登录与反查 / 入库与历史 / 艺名对照) | `tests/crawlers/test_fc2cmadb.py` · `tests/community_cast/test_store_and_service.py` | `tests/api/test_community_cast.py` 读接口不请求、刷新失败不动记录 |
| 演员字段筛选 / `ActorBrowseParams` 校验 | `tests/db/test_actor_browse.py` | `tests/api/test_actors.py` 列表剥字段、详情 / PATCH / 刮削 |
| metadata/media/task 列表筛选、级联删除、任务链 | `tests/db/test_repository.py` / `test_task_links.py` | 空列表、422、响应里的 DTO 字段 (如 `file_phase` / `child_count`) |
| 来源 merge (`compute_merge_updates`) | `tests/aggregate/test_merge_updates.py` | 400/404/422 与一次写库 |
| 影片 `FilmActor` coerce / 聚合填空 / 建演员写入 | `tests/crawlers/test_film_actor.py` · `tests/aggregate/test_engine.py` · `tests/db/test_actor_gender_seed.py` | — |
| 写出用性别表 (「只收女演员」: 正面男性证据、女性证据否决) | `tests/db/test_film_actor_genders.py` | — |
| 旧 NFO 独有的名字之后成了别名 / 实体 / 合并时补挂 (Q185 后续) | `tests/db/test_actor_relink_unlinked.py` | — |
| (fork) 依赖项 (版本记录与下载 / 检查与自动更新的规则 / 各程序的试运行与退回) | `tests/dependencies/` | `tests/api/test_dependencies.py` 列表、202/404/409/422、日志 |
| 只留女演员 (名单剔除男演员)、别名与异性演员同键 | `tests/aggregate/test_actors_female_only.py`、`tests/db/test_actor_alias_gender_clash.py` | — |
| 各站已查、来源没有资料 / 演员站点失败定期重排 | `tests/handlers/test_actor_data_exhausted.py`、`tests/handlers/test_actor_retry.py`、`tests/handlers/test_actor_image_retry.py`、`tests/handlers/test_actor_first_fetch.py` | — |
| 身份核对补强: unchecked 记待审、性别 / 影片变了排离线重算、影片侧佐证与合并待审、缓存按天数过期 | `tests/handlers/test_actor_identity_recheck.py`、`tests/crawlers/test_actor_film_paging.py` | — |
| 演员重复核对 (站点 id 判定、合并 / 待审、预演) / 旧 NFO 独有的人不建实体 (Q185) | `tests/aggregate/test_actor_dup.py`、`tests/handlers/test_actor_dup_merge.py`、`tests/db/test_legacy_only_actors_no_entity.py` | — |
| 任务 batch 计数 / 跳过链 / 取消 fallback | `tests/db/test_task_batch.py` (无 lifespan) | `POST /tasks/batch` 接线 |
| feed item 搜索 / 忽略状态 / 已读 / 分组 / 关键词忽略 | `tests/db/test_feeds.py` · `tests/db/test_feed_keywords.py` | CRUD、poll、按 feed 配置入队刮削 |

`client` 每次进入都付一次 FastAPI lifespan. 同一资源的 CRUD / 校验 / 空列表放入**同一个**测试函数, 用循环执行表测试, 不能用 `@pytest.mark.parametrize` 乘 `client`. 建库默认会入队 REFRESH, 不测扫描时显式 `scan=False`. 必须独占 worker 的 (claim、复用活跃任务) 才用 `stop_worker`; 解析 / 爬虫 / 纯函数测试不经由 lifespan, 不必为墙钟去合并.

CI 的 Windows job 仍执行全套 Python 测试 — 盘符、原生分隔符、跨盘 `commonpath` 并不都标 `skipif`; 前端与类型检查与 OS 无关, 不在 Windows 安装 pnpm / Node.

## 浏览器测试 (fork)

`web/e2e/` 用 Playwright 点真实界面: 合成数据起的真后端 + 构建好的 `web/dist`, 入口 `just e2e` (仅 Linux), CI 见 [`ui-test.yml`](../../.github/workflows/ui-test.yml). 只测界面语义 (渲染、地址里的状态、交互、出错显示); 后端规则按上表在后端测, 纯函数与组件用 `web/src/**/*.test.ts(x)` (`pnpm test`).

| 文件 | 守什么 | 新增页面或功能时 |
|---|---|---|
| `smoke.spec.ts` | 每个页面能打开, 切换视图的控件点遍不报错 | 在 `support/routes.ts::PAGE_URLS` 登记地址, 不登记直接失败 |
| `empty.spec.ts` | 一部影片都没有时各页能用 | 随 `PAGE_URLS` 自动覆盖 |
| `combos.spec.ts` | 片库筛选两两组合的结果等于按合成数据算出的集合 | 新筛选条件加一个维度 |
| `edges.spec.ts` | 乱写的地址参数、超界页码、不存在的条目、接口失败、窄屏溢出 | 新列表页加进超界页码清单 |
| `uat-*.spec.ts` | 按真实用法走完的流程, 判据是刷新后仍成立 | 新功能加一条 |
| `bulk.spec.ts` | 上万部影片时的翻页、排序、搜索 | 只在每晚跑 |

- **判据**: `support/fixtures.ts` 的 `page` 夹具在每条测试末尾检查未捕获异常、`console.error`、接口 4xx/5xx 与错误兜底界面; 有意触发的错误用 `issues.allowHttp` / `allowConsole` 声明. 期望值取自 `manifest.json` (合成数据的定义), 不拿接口返回自证.
- **数据**: `scripts/e2e/seed.py` 在截图数据集上补 fork 的数据, 待处理与论坛在 `seed_reviews.py`. 整轮生成一次模板, 每路测试的后端各拷一份; 会改数据的文件用 `test.use({ dataGroup })` 独占后端.
- **断网**: 后端启动后会自己探测站点、排重算任务, 所以在没有外网的网络命名空间里跑 (`scripts/e2e/run.py` → `offline.py`), 任务类型在测试配置里全部留队. 任务的执行结果在后端测试里测.
- **本地反复跑**: `AMANE_E2E_TEMPLATE` 复用已生成的数据目录, `AMANE_E2E_CHROMIUM` 指向已有的 Chromium. 改了 `web/src` 要重新构建 `web/dist` 才生效.
- **每晚一轮** (`AMANE_E2E_STRENGTH=3`、`AMANE_E2E_BULK=10000`): 三三组合与大片库. 手动触发 UI test 时勾选 `full` 跑同一轮.

`web/scripts/ui-inventory.mjs --base <提交>` 从源码列出界面控件, 比出减少、新增与搬动; PR 的运行摘要里自动附上, 只供核对, 不设门槛.

## 玩具测试

覆盖率是副产品, 不是目标. 测行为与契约, 不能测「源码里已经写着的那个值」或「把实现再抄一遍」:

| 形态 | 判别 |
|------|------|
| 默认值回声 | 构造 `Model()` 后逐字段断言等于源码里的 `Field(default=…)`. 默认值的真源是模型定义与 OpenAPI. |
| 实现复述 | 测试体与被测函数同一套表达式. 把 SUT 换成它自己的拷贝, 测试仍会过, 就是复述. |
| 透传 / mock 回声 | 一层 `return await inner.foo(...)` 的包装: mock 返回 X 再断言 X. 测的是 mock, 不是逻辑. |
| 只断言存在 | `assert obj is not None` 且不再看属性或行为. `None` 作为有意义的分支 (缺密钥不装配) 才算. |
| 常量快照 | `assert MODULE.CONST == {手抄一份}`. 两边一起改仍绿. |
| 写入再回读 | ORM / Pydantic 填字段、commit、断言还是那些字段. |

必须覆盖: 校验拒绝与报错信息; 旧字段 / 迁移; DB 真正强制的唯一 / 检查约束; 解析 / 分类的边界与非法输入; 加枚举成员时必须补齐的 frozen-dict / 路由资格; 易被无意改动的表面 (SDK 按 identity 再导出、capability 工具名集合). 路径拼接若只是 `data_dir / "config.toml"` 一句话, 也不能单开测试. 表测试优先; 合法路径之外必须有非法 / 空输入. 发现玩具测试直接删除, 不能改成「断言得更细的同一回声」.

**不为 `scripts/` 下的脚本创建测试.** 它们由维护者手动运行, 没有对外契约, 内部结构可随时重写, 正确性只在真实运行中确认; 已有的测试等同「实现复述」, 直接删除.

## 推送前先跑相关测试 (fork)

本机推送前先跑跟改动相关的测试, 整套交给 GitHub CI: `just test-changed` 按与 `origin/main` 的差异 (含未提交、未跟踪的文件) 挑测试文件, 照常经下一节的全机排队.

- 挑法 (`scripts/changed_tests.py`): 改了的测试文件本身; `tests/<目录>/conftest.py` → 那个目录; `tests/` 下的辅助模块与被别的测试 import 的测试文件 → 引用它的测试 (含同目录的相对导入); `src/amane/a/b.py` → 提到 `amane.a.b` 的测试 (import 与 monkeypatch 字符串都算) 和 `tests/a/` 下文件名含 `b` 的测试; `scripts/x.py` → 提到 `scripts.x` 的测试.
- 根 `conftest.py`、`tests/conftest.py`、`pyproject.toml`、`uv.lock` 影响整套, 只提示, 不在本机跑整套.
- `just test-changed --list` 只列出挑中的文件和原因; `--base <提交>` 换比较对象; 挑中超过 150 个文件时只列不跑, 交给 CI (`--max 0` 不设上限); 其它参数原样交给 pytest (如 `-x`).

## CI 分片 (fork)

CI 的 Python 测试按文件分成几份, 每份一台机器同时跑: Linux 6 份、Windows 8 份 (Windows 同样的用例慢约 1.8 倍; 改 `ci.yaml` 里 `test` / `windows` 的 `shard` 列表). 插件 `tests/pytest_shard.py` 由根目录 `conftest.py` 加载, 带 `--shard=I/N` 时只收集第 I 份的文件, 别的文件在收集阶段就跳过 (连导入都不做); 不带时什么都不做.

- **分法**: 每个文件的权重是 `tests/shard_weights.json` 里按平台记的秒数, 表里没有的 (新文件) 按文件大小折算; 权重大的先放, 每次放进当前最轻的一份. 同一份代码在同一平台上分法处处相同, 每个文件恰好在一份里, 表过时只影响各份是否均匀, 不会漏测 (`tests/test_pytest_shard.py`).
- **重算权重**: 各份用时差得多了, 或测试文件大批增删后, 用一轮跑完的 CI 重算: `just shard-weights <运行号>` (用 gh 下载该轮的 `junit-linux-*` / `junit-windows-*` 产物, 整平台替换), 改动随普通 PR 提交.
- **本地复现某一份**: `uv run pytest tests/ --shard=3/6 -n 4` (Windows 上分法按 windows 的权重).
- **覆盖率**: 各份只收数据 (`--cov-report=` 并关掉门槛), `coverage` 任务合并后出 `coverage-report-ubuntu` 并按 `pyproject.toml` 的 `fail_under` 查门槛. 有一份红了就不合并.
- **Windows 跑不跑**: PR 一律跑; 手动运行 (`gh workflow run CI --ref <分支>`) 默认只有 `integ/*` 分支跑, 别的分支要跑时加 `-f windows=yes`; main / develop 的推送不跑 (进 main 的都先在 PR 上跑过). 每天 UTC 07:23 定时在 main 上只跑一轮 Windows 测试兜底 (静态检查、Linux 测试、Android 不跑; 并发组带 `-nightly`, 不与 main 的推送互相取消).
- **静态检查** 拆成 `ci-static-python` (lint、pyright 多线程、ty) 与 `ci-static-web` (生成、前端检查与单测、打包) 两个任务同时跑; 本地 `just ci-static` 仍是两者合起来.

## CI 里跑不到的用例 (fork)

下面这些在 Linux、Windows 两边 CI 都会跳过, 跳过理由写在各用例上. 改到相关代码时在满足条件的电脑上跑. 这些原因与条数登记在 `tests/ci_skip_limits.json`: 两个平台都跑了的轮次里, `scripts/check_skips.py` 发现没登记的原因或条数超了就让 CI 失败; 确实要新增时改登记并写明原因.

| 用例 | 条件 | 为什么 CI 不跑 |
|------|------|----------------|
| 真 rar: `tests/library/test_rar.py`、`tests/media/test_packs.py`、`tests/api/test_discard_key_export.py`; `tests/cloud115/repack/test_real_rar.py` 另要 `AMANE_REAL_RAR` | WinRAR / rar 7.12+ (解档工具不够, 这些用例要建档) | rar 是收费软件 (免费试用 40 天); 仓库变量 `CI_INSTALL_RAR` 设为 `true` 时 Linux 分片从 Ubuntu 源安装并跑这些用例 |
| 超分 `tests/sr/test_run.py` | `SR/` 里有 waifu2x、realesrgan, 有 Vulkan 显卡 | CI 机器没有显卡 |
| 爬虫夹具: `tests/crawlers/test_crawlers.py`、`test_actor_crawlers.py`、`test_giga.py` 与 `test_prestige.py` 的一部分、`tests/observability/test_runner.py` | `just fixtures` 能取到私有仓库 amane-testdata | fork 的 CI 没有部署密钥 |
| `tests/llm/test_claude_cli.py` 的真调用 | `AMANE_REAL_CLAUDE_CLI=1` 与已登录的 claude | 要账号、产生用量 |
| `tests/utils/test_script_lang.py` 的开发库名单 | `AMANE_DEV_NAMES_FIXTURE` 指向导出的名单 | 私有数据, 不进仓库 |

转码与声纹用例要的 ffmpeg (带 libx265 与新版 VMAF) 由 CI 用 `scripts/ci_ffmpeg.py` 装; SMB 回环 (`tests/library/test_test_mode_smb.py`) 只在 Windows 上用本机管理共享跑.

## 测试排队 (全机名额)

本机常有多个线程 / 子代理同时跑 pytest, 满核并行 (`-n logical` / `-n auto`) 会把大家一起拖慢并互相超时. 仓库内置插件 `tests/pytest_slot_queue.py`, 由根目录 `conftest.py` 的 `pytest_plugins` 加载, 所以 `pytest` / `uv run pytest` / `python -m pytest` / `just test` 在本仓库里都会生效, 不靠口头约定:

- **并行数**: `-n auto` / `-n logical` / 大于 4 的 `-n` 一律改成 `-n 4` 并打印一行中文说明; 不传 `-n` 或 `-n 0` 不改, `--dist` 照常.
- **全机名额**: 同时最多 1 组. 本机只跑和改动直接相关的几个, 整套测试在 GitHub 上跑. 名额是锁目录下的 `slot-0.lock` 文件锁 (Windows `msvcrt.locking`, posix `fcntl.flock`); 进程退出或崩溃时由操作系统释放, 不会留下死锁. 单进程也占名额. 抢不到就排队, 每隔几秒重试并打印「排队中: 前面还有 N 组在跑」, 超过最长等待时间 (默认 2 小时) 报错退出.
- **优先级**: 拿到名额后调成低于正常 (Windows `BELOW_NORMAL_PRIORITY_CLASS`, posix `nice +5`), xdist 进程继承.
- **只有 xdist 主控进程抢名额**, worker 不抢; 拿到名额后在环境变量 `AMANE_PYTEST_SLOT_HELD` 记下自己的 pid, 子进程继承到就不再排队 (测试里用 subprocess / pytester 起的嵌套 pytest 否则会和父进程互相等死; `-n` 仍照常改写), 释放名额时清掉该变量; `--collect-only` 不占名额.
- **低优先级**: 主控进程起 worker 之前把自己降到低于正常 (posix 为 nice 10), worker 与子进程继承, 电脑忙时让给别的程序.
- **例外**: `CI` / `GITHUB_ACTIONS` 环境下不排队、不改 `-n`、不降优先级; `AMANE_PYTEST_NO_QUEUE=1` 是逃生开关, **只在排查插件本身的问题时用**, 平时不要设.
- **锁目录**: 默认为系统临时目录下的 `amane-pytest-slots` (不放 `%LOCALAPPDATA%\Amane`, 那是正式版数据目录), 所有线程共用; 可用 `AMANE_PYTEST_SLOT_DIR` 统一指定; 锁文件第 16 字节起写着持有者 pid 与命令行, 排队提示里会带出.

| 环境变量 | 默认 | 作用 |
|---|---|---|
| `AMANE_PYTEST_NO_QUEUE` | 空 | 非空且不为 `0` 时关闭排队、`-n` 改写与降优先级 (逃生用) |
| `AMANE_PYTEST_SLOT_DIR` | 见上 | 锁目录 (测试用临时目录, 别指到真实名额) |
| `AMANE_PYTEST_SLOTS` | 1 | 全机同时运行的组数 |
| `AMANE_PYTEST_WORKERS` | 4 | 每组最多的 xdist 进程数 |
| `AMANE_PYTEST_QUEUE_TIMEOUT` | 7200 | 最长排队秒数, 超时报错 |
| `AMANE_PYTEST_QUEUE_POLL` | 3 | 排队重试间隔秒数 |
| `AMANE_PYTEST_SLOT_HELD` | 自动 | 内部标记, 不要手设: 持有名额进程的 pid, 子进程据此不排队 |

**临时目录**: CI 之外, 同一个插件把 pytest 的临时目录根指到系统临时目录下的 `amane-pytest` (设 `PYTEST_DEBUG_TEMPROOT`; 已经设了它或传了 `--basetemp` 就不动). `pyproject.toml` 里 `tmp_path_retention_count = 1`: 有失败的只留最新一轮 (通过的测试由下一节的插件当场删掉自己的目录); 同时在跑的几组靠各自目录里的 `.lock` 互不删除. 被强行结束的那一轮由下一次启动按锁里的主控 pid 清掉 (pytest 自己要等 3 天). 几组同时跑时留不住也是可能的: pytest 按编号只留最新的, 编号更大的那一组开始或结束时会清掉你这组失败的目录; 要看现场就单独重跑那一条.

限制: 只约束本仓库的 pytest (其它仓库、非 pytest 的重负载不受管); 插件测试见 `tests/test_pytest_slot_queue.py`, 一律用临时锁目录.

## 测试的临时文件夹

整套测试的临时文件有好几 GB. 插件 `tests/pytest_tmp_cleanup.py` (同样由根目录 `conftest.py` 加载) 在每个测试收尾后删掉它的 `tmp_path`; 失败的留着备查, 只留最新一轮. 不要改用 `tmp_path_retention_policy`: 它在 `monkeypatch` 撤掉之前就删, 换掉 `os` 函数的测试会在收尾报错.
