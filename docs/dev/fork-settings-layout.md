# 设置页分组 (本 fork 自加) 与合并上游

> 上游 (sqzw-x/amane) 的设置页按 `HotSettings` 顶层 section 平铺, 一节一页. 本 fork 加了一层「页面布局登记表」, 按用途把设置分成大类、页与块. 配置文件结构、键名、默认值都和上游一样, 只有界面的组织不同.

## 组成

| 文件 | 来源 | 作用 |
|---|---|---|
| `web/src/components/settings-layout/layout.ts` | fork 新增 | 登记表: 大类 → 页 → 块 (某个 section 的一部分字段) → 哪些字段收进「高级」. 文件末尾有编译期检查: 每个可见字段必须恰好登记一次 |
| `web/src/components/settings-layout/resolve.ts` | fork 新增 | 把登记表套到运行时 schema 上; 没登记的字段落到「其它」页, schema 里没有的登记项跳过; 旧链接 `?section=<section 名>` 落到该 section 第一次出现的页; 已并入别页的旧页 id (如 `checks`、`network`) 在 `LEGACY_PAGE_IDS` 登记 (页 id + 块锚点), `findSettingsTarget` 返回落点页与要滚到的块; `routes/settings.tsx` 发现 `?section=` 与落点页 id 不同时把地址改写成 `?section=<新页 id>&block=<块锚点>` |
| `web/src/components/settings-layout/settings-layout-view.tsx` | fork 新增 | 分组导航 (窄屏是带分组的下拉框) 与页面内容; section 专属卡片 (测试模式、本机翻译服务、变性类演员标记) 在 `SECTION_CARDS` 里挂; `javlibrary_sync` 页例外: 登记表里标 `hidden`, 不进侧栏与分页, `?section=javlibrary_sync` 旧链接由设置路由重定向到订阅源页抽屉 (见 [javlibrary-sync.md](javlibrary-sync.md)) |
| `web/src/routes/settings.tsx` | 上游文件, 改了 | 只把原来的「section 列表 + 逐节渲染」换成上面两个组件; 取数、保存、地址改动确认、受影响的片提示都没动; 另加两处 (fork): 侧栏只取非 `hidden` 的页, `?section=javlibrary_sync` 重定向到 `/feeds/sources?panel=javlibrary` |
| `web/src/components/schema-form/schema-form.tsx` | 上游文件, 改了 | 加了两个可选属性 `advancedKeys` / `advancedLabel` (注释标 `(fork)`), 不传时行为与上游相同 |
| `web/src/i18n/locales/*/settings.json` | 上游文件, 加了键 | `layout` 组 (大类、页、块的名字与块说明、「高级」「其它」) 和 `tabs.r18`, 以及补的十几条字段说明 |

## 页清单 (15 页, 5 大类)

页里的块按下表顺序排列; 块锚点 = 块的 `title`, 没有 `title` 的用 section 名, DOM id 是 `settings-block-<锚点>`. 打开 `?section=<页 id>&block=<锚点>` 会滚到该块.

| 大类 | 页 id | 页名 (zh) | 块 (锚点) |
|---|---|---|---|
| 刮削 | `sources` | 来源与取值 | sourceOrder, rating |
| | `sites` | 网站与网络 | sites, hostRateLimits, network, proxyExits, r18 |
| | `images` | 图片与水印 | images, existingImages, watermark, sr |
| | `actor_scraping` | 演员 | actor_scraping, performer_flag |
| | `names` | 名称 | unmask, facet_names, facet_dedup |
| 整理与写出 | `nfo` | 整理规则 | nfo, organizeChecks, library_defaults |
| | `media_server` | 媒体服务器 | media_server |
| | `cleanup` | 弃置与回收站 | discard, legacy_cleanup, trash |
| 片库 | `library_view` | 片库显示 | completeness, feature_tags |
| | `forum` | 论坛下载 | forum |
| | `javlibrary_sync` | (hidden) | javlibrary_sync |
| AI 服务 | `llm` | 大模型服务 | llm, agent, semantic |
| | `ruling` | 审核与裁决 | nfoImport, ruling, reviews |
| 系统 | `ui` | 常规 | ui, access, series_shelf, test_mode |
| | `tasks` | 任务、文件监控与核对 | worker, watcher, video_info, file_marks |
| | `data` | 来源库与日志 | sources, logging |

## 旧页 id 对照 (旧链接 `?section=<旧 id>` 仍可用)

| 旧 id | 现在 |
|---|---|
| `network` / `r18` | `sites` 的 network / r18 块 |
| `art` | `images` 的 watermark 块 |
| `performer_flag` | `actor_scraping` 的 performer_flag 块 |
| `unmask` / `facet_names` / `facet_dedup` | `names` 的同名块 |
| `library_defaults` | `nfo` 的 library_defaults 块 |
| `discard` | `cleanup` 的 discard 块 |
| `agent` | `llm` 的 agent 块 |
| `reviews` | `ruling` 的 reviews 块 |
| `test_mode` | `ui` 的 test_mode 块 |
| `checks` | `nfo` 的 organizeChecks 块 |
| 其它 section 名 (如 `legacy_cleanup`、`semantic`、`nfo_import`) | 按 section 第一次出现的块自动落点 |

合并页里「去执行」直达按块挂 (`settings-action-links.tsx` 的 `BLOCK_ACTIONS`, 键是块锚点), 整页的入口 (`data`、`cleanup`) 仍按页 id.

保存仍按 section 提交部分字段 (`PATCH /api/config {section: {改了的字段}}`), 同一 section 拆在两页时各自保存, 互不覆盖.

## 本 fork 里加设置

照 [config.md](config.md)「配置项增补规范」做完后, 在 `layout.ts` 里把字段放进合适的页:

- 放在某个已有块的 `fields` 里 (整块不写 `fields` 的 section 自动包含新字段, 不用改).
- 阈值、比例、并发、重试、提示词一类不常改的, 再加进该块的 `advanced`.
- 新 section: 新建一页或加到相近的页, 并在 `settings.json` 的 `tabs` (两种语言) 补名字; 新页名写在 `layout.pages`.

漏登记时 `pnpm check` 里的 tsc 报 `Type 'true' is not assignable to type '"<section>.<字段>"'`, 引号里就是缺的路径.

## 合并上游时

1. **上游加了设置字段或 section**: 合并后跑 `just generate` (同步 `schemas.gen.ts`), 再 `pnpm check`. tsc 报出的路径照上一节登记到 `layout.ts`. 万一没重新生成客户端就上线, 运行时这些字段出现在设置页最后的「其它」页, 照常能改.
2. **上游删了或改名字段**: tsc 在 `layout.ts` 的 `fields` / `advanced` 处报类型错误 (名字不在可选值里), 删掉或改成新名即可. 运行时 `resolve.ts` 会跳过 schema 里已经没有的项, 不会报错.
3. **上游改了 `routes/settings.tsx`**:
   - 改的是取数、保存、确认弹窗、提示 (文件上半部分): 一般可以直接合.
   - 改的是左侧导航或逐节渲染 (原 `sectionKeys` 与 `.map` 那段, 本 fork 已换成 `SettingsNav` / `SettingsPageBody`): 保留本 fork 的写法, 把上游的新意图搬进 `settings-layout-view.tsx`. 例如上游给某一节加了卡片 (类似 `key === "llm" ? <LlmServiceCard />`), 就在 `SECTION_CARDS` 里加一行.
4. **上游改了 `schema-form.tsx`**: 冲突只会在标 `(fork)` 的两个属性、`basicProps / advancedProps` 拆分和底部折叠区附近; 保留上游改动, 再把这几处加回去.
5. **上游改了 `settings.json`**: 冲突通常只是相邻行; 两边的键都保留. 本 fork 的 `layout` 组整块放在 `tabs` 后面.
6. 合并完在开发版设置页逐个大类点一遍, 确认没有「其它」页 (有就说明还有没登记的字段).

## 显示的功能 (`ui` 页)

`ui.hidden_features` 只由前端读取 (`lib/feature-visibility.ts`): 导航项按路径前缀过滤, 页面内入口 (详情页的播放与评论) 用 `useFeatureVisible`. 后端接口与页面不变, 直接输地址仍能打开, 顶部由 `components/ui-features/feature-hidden-notice.tsx` 提示. `ui` 页整块是开关卡片 (`settings-layout-view.tsx` 里 `section === "ui"` 分支), 不走通用表单. 新增可隐藏功能: 加 `UiFeature` 枚举值、`featureOfPath` 映射与 `settings.json` 的 `ui.features` 文案.
