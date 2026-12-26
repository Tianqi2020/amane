# 界面规范 (fork)

> 新增或改动页面一律按本文写; 前端文件索引与跨模块约定见 [frontend.md](frontend.md). 共享件在 `web/src/components/common/` 与 `web/src/lib/ui-colors.ts` (fork 自有文件). 可机检的条目由 `web/scripts/ui-lint.mjs` 把关 (规则 id 标在各条末尾的方括号里), 其余条目靠审查与截图对比.

起因: 功能陆续加入后, 各页面各写一套标题区、筛选、空状态、徽标与颜色. 2026-12-15 逐页审计 (宽 1440 / 窄 420), 分批统一 (PR 217、219、221 与第 5 批); 本文是统一后的唯一标准, 以后的界面改动以此为准.

## 1. 页面骨架

- **宽度**: 页面全宽、左对齐; 阅读型正文 (手册、长说明) 只在内部容器限宽 (`maw={880}` 上下). 路由根不加 `maw` / `Container`. [page-maw]
- **间距**: 根 `Stack gap="md"`, 区块之间 `gap="lg"`; 卡片 `Paper withBorder radius="md" p="md"`.
- **标题区**: `PageHeader` — `breadcrumbs?` / `title` / `count?` / `description?` / `actions?`.
  - 计数紧跟标题, 写「共 N 条」(带分页的页面例外: 计数进分页工具栏行, 见下); 说明只一行 sm dimmed.
  - 主动作至多一个: `filled` `size="sm"` + 16px 左图标; 次动作 `variant="default"` sm; 纯图标 `HintedActionIcon`.
  - 详情页: 面包屑在标题上方, 动作在标题行右侧 (影片、演员、分类、查询预设、系列补全的系列详情都是这一形).
- **浏览 / 列表页**: `BrowsePageShell` (search / extras / pageSize / filterPanel / primaryAction / tabs 槽) + `ListToolbar` + `ListPagination`; `fill` 只给 list 视图, grid / cloud 不用.
- **Tabs**: 标签超宽时横向滚动 (`ScrollTabsList`), 不折行、不被相邻控件盖住, 选中项自动滚到可见处; tab 上的计数用 `CountBadge`.

### 带分页的页面 (第 12 批)

起因: 任务页三个分页 (按请求 / 全部任务 / 定时任务) 各自渲染页头, 切换时横幅消失、标题换字、右上按钮变样、分页切换控件上下跳. 凡一个路由里用 Tabs / `EnumToggle` 切换分页 (任务、系统、数据、待处理、下载、RSS 订阅、系列补全), 一律按这个结构:

1. **页头由路由页统一渲染一次, 各分页共用**: 页面级横幅 (如任务页的 `ResumeBanner` / `HeldBanner`) → `PageHeader` (标题是页面名, 不随分页变; 只放页面级操作, 如任务页的暂停 / 批量刮削 / 更多) → 分页切换控件 (固定在页头正下方, 不放进内容组件).
2. **分页内容组件不渲染 `PageHeader`、不渲染标题**. 分页自己的计数、说明、筛选开关与操作 (如「新建定时任务」「清空」「刷新」) 放在内容区顶部的工具栏行 `TabToolbar` (`components/common/tab-toolbar.tsx`): 左侧计数 / 说明 / 筛选开关, 右侧操作, 最小高度 36. [nested-page-header]
3. **计数放工具栏行, 不放页头** (选定这一种, 全应用一致): 计数描述的是当前分页的内容, 各分页数量口径不同 (全部任务 N 条记录 / 定时任务 N 条), 放页头会让「任务 · 4297 条记录」在切到定时任务时变成别的数或消失, 页头就得跟着变; 放工具栏行则页头恒定, 计数随分页自己的内容出现. 因此带分页的页面 `PageHeader` 不传 `count`.
4. **钉高的分页** (日志、任务两个列表视图) 由路由页外壳设 `height: APP_SHELL_MAIN_HEIGHT`, 内容组件根用 `flex: 1; minHeight: 0`, 自己消化剩余高度; 其余分页走普通文档流. 页头、分页切换 `flexShrink: 0`.
5. 窄屏: 页头只留页面级图标按钮 (暂停、「…」菜单), 分页自己的筛选 / 批量操作进该分页工具栏行的图标与菜单.
6. 分页之间只允许内容区变化; 页头区 (横幅、标题、页头按钮、分页切换) 的位置与高度切换前后差 ≤1px. 验收: 无头切换每个分页量 boundingBox.
7. 只在页面上方有一条条件性的行 (如待处理页的「只看某部影片」徽标) 不得放在页头与分页切换之间, 放到分页切换之后的内容区, 免得它出现 / 消失时分页切换跳动.

## 2. 筛选

- 开关统一叫「筛选」: `IconFilter` + `HintedActionIcon size={36}`, 有生效条件时 filled.
- 面板 `BrowseFilterPanel` + `BrowseFilterSection`, 默认收起; 窄屏经 `filterPanel` 槽进底部抽屉, 不在 children 里放 `<Collapse>`.
- 控件选型:

| 用途 | 控件 | 不用 |
|---|---|---|
| 单选枚举 | `EnumToggle` | 裸 `SegmentedControl` [raw-segmented] |
| 多选枚举 | `EnumToggle multiple` | `Chip` [raw-chip]、彩色 light Button、Checkbox 组 |
| 勾选一组影片 | 一部一格的 `Checkbox`, 写番号与片名 (见 `reviews/unmask-group-films.tsx`) | `EnumToggle multiple` |
| 三态 (是 / 否 / 不限) | `TriStateSegment` | |
| 实体多选 (演员、标签…) | `BrowseFacetPicker` | |
| 选项多 (十几个以上) | 可搜索的 `MultiSelect` | 常驻展开的按钮墙 |

- 尺寸: 页面级控件 sm; 表格行内 xs / compact-xs.

## 3. 列表、表格、卡片

- 表格: `ListToolbar` + `SortableTh` + `ListPagination`; 长列表必须分页 [raw-pagination]. 操作列 `HintedActionIcon variant="subtle"`.
- 行内文字按钮 `Button size="compact-xs" variant="light"`; 容器 `wrap="nowrap"` + `flexShrink: 0`, 标题列 `minWidth: 0` 截断 — 按钮文字不得被压成单字.
- 批量条 `SelectionBar` + `Button xs light`; 超过 5 个动作时次要的收进「更多」菜单. 多选只作用于可见集合 (细节见 [frontend.md](frontend.md)); 跨页「选全部 N 条」必须在按钮上写出作用件数.
- 表头: 不被截成「胸…」; 窄列合并或配 Tooltip.
- 窄屏宽表格: 隐藏次要列、动作收进「…」菜单, 或 `Table.ScrollContainer` 横向滚动; 不得截掉操作列.

## 4. 按钮与图标

| 用途 | 写法 |
|---|---|
| 页面主动作 | filled sm + 左图标, 每页至多一个 |
| 工具栏次动作 | default sm |
| 行内 / 批量 | light xs / compact-xs |
| 开关态 | 关 default / 开 filled |
| 危险 | `color="red"` light, 点后走 `lib/confirm` |
| 纯图标 | 一律 `HintedActionIcon` [bare-action-icon] |

- 悬浮说明只用 Mantine `Tooltip` / `HintedActionIcon`, 不用 HTML `title` [html-title]; disabled 控件外再包一层能接收指针事件的元素.
- 图标统一 Tabler (`@tabler/icons-react`), 按钮内左图标 16px.

## 5. 徽标

- 主题已关闭 Badge 大写, 不传 `tt` [badge-tt].
- 表格 / 卡片 / 标签云内 sm; variant 默认 light, outline 只用于空态, filled 只用于强提示 (例: 系列缺集数).
- 数量用 `CountBadge` (sm, 宽度随内容, 超 99 显示 99+), 不用 `circle` [badge-circle].

## 6. 颜色

状态语义一律取自 `lib/ui-colors.ts`, fork 文件用 `toneColor()` / `mediaFileStatusColor()` / `notificationColor()`; 上游文件只改颜色名, 不改结构.

| 语义 | 颜色 |
|---|---|
| 成功 / 已完成 | teal |
| 进行中 / 信息 / 已提交后台处理 | blue |
| 警告 / 待处理 / 需注意 (含弃置、系列缺集提醒) | yellow |
| 危险 / 失败 / 删除 | red |
| 中性 / 跳过 / 未知 | gray |
| 测试模式 (专用) | orange |
| 实体识别色 (演员、系列等, 不表达状态) | grape / violet |

- green / lime / cyan / indigo / pink 不作状态色 [off-palette-color]; 图表系列色 (如对话页 token 用量条) 不是状态色, 经审核记入基线.
- 通知: 已完成 (保存、删除、创建、标记…) teal; 只是提交到后台排队 (「已提交」「开始扫描」「已排队」) blue; 警告 yellow; 失败 red (用户 2026-12-15 定: 一眼分清「做完了」与「只是排上队」). 上游文件同样照此改颜色名. `useAppMutation` 的成功提示用 `toastKind` 选类别 (`submitted` / `warning`, 缺省完成).

## 7. 弹窗与抽屉

- 表单弹窗用 `FormModal`: 尺寸两档 (`form` = `min(64rem, 94vw)`, `simple` = lg); 页脚右对齐「取消 default / 保存 filled」, 长表单页脚吸底; md 以下全屏; 保存中 loading, 错误显示在页脚上方. [raw-modal]
- 确认框用 `lib/confirm` (危险动作的确认按钮 red).
- 查看器 (剧照大图、裁切、对比来源) 可以用 `Modal`, 经审核记入基线. 第 11 批审核后基线里留下的 `Modal` 只有这几类: 工具面板的弹窗外壳 (清理、图片回收站、旧文件清理、分类名工具、规则管理; 内容是带自己按钮的面板, 且有 `embedded` 内嵌形态)、自带页脚或吸底保存条的编辑器 (演员 / 影片编辑的 `UnsavedChangesBar`、插件设置、合并来源、裁切)、只读查看或进度 (剧照、弃置 NFO 进度、文件浏览器)、多步向导 (来源清理)、动作不是「取消 / 保存」的弹窗 (用户标签「添加 / 移除」两个动作)、共享件自身 (`lib/confirm`).
- 提示 (`notifications.show`) 与确认框里可以放路由链接: 两个容器只从 `components/app-hosts.tsx` 挂, 进了路由后在路由上下文里面 (挂在外面时链接让整个界面白屏). [host-outside-router]
- `FormModal` 的 `submitColor`: 危险确认传 `red`, 需注意的确认 (弃置、改绑) 传 `yellow`; 确认框要自带勾选或清单时也用 `FormModal` (`submitDisabled` 控制可否确认, `onExitTransitionEnd` 复位勾选).
- 抽屉只用于窄屏筛选 (底部) 与窄屏侧栏 (`routes/feeds.index.tsx` 的范式).

## 8. 空、加载、错误

- 空状态用 `EmptyState`, 区分 `variant="empty"`「没有数据」与 `variant="filtered"`「筛选后无结果」(后者带「清空筛选」).
- 加载: 栅格 / 表格用 Skeleton; 面板内 `Center` + `Loader size="sm"`.
- 错误: `Alert color="red" variant="light"` + 重试 (查询失败直接用 `components/common/query-error.tsx` 的 `QueryError`); 原始英文错误放折叠详情.
- 图片未加载不得露出 alt 文本: 用 `ProxyImage` 的占位.

## 9. 窄屏

细则见 [frontend.md](frontend.md)「窄屏」. 界面层面:

1. 页面主动作保持可见, 不跟进筛选抽屉 (`BrowsePageShell` 的 `primaryAction`).
2. 横幅与行内按钮不收缩 (`flexShrink: 0`).
3. 顶栏图标在 420 宽内完整可见, 放不下的收进菜单.
4. 内部布局断点用 `md`, 导航栏折叠用 `sm`.

## 10. 文案

- 用户可见文字一律走 i18n, 不硬编码英文; 中英两份同时加 (读屏标签、占位、按钮文字也算). [untranslated-text]
- 标点跟上游: zh-CN 逗号用半角「, 」(逗号后一个空格) [zh-fullwidth-comma]; 引用界面名称用「」.
- 术语: 新建、删除 (记录)、清除 (缓存 / 已完成任务)、筛选 (不用「高级搜索」).

## 11. 待定项

暂无. 新的取舍先出前后对比样稿给用户定, 定了写回对应章节.

## 12. 流程与审查

- **改前改后截图**: 用 `scripts/ui-shots.cjs` 拍同一批页面逐页对比 (无头 Chromium, 1440x900 与 420x860, zh-CN, 拦截所有非 GET 的 `/api`, 可连真实后端): `node scripts/ui-shots.cjs --base http://localhost:<端口> --out <目录> [--pages 清单.json] [--only 名1,名2] [--viewports W,N]`; 依赖本机 playwright (`PLAYWRIGHT_PATH` 指向包目录). 起开发服务器不带 `--open`, 并设 `BROWSER=none`, 例如 `BROWSER=none pnpm exec vite --port 5196 --strictPort`. 对比时忽略图片加载时序与实时数据带来的差异.
- **机检**: `pnpm check` 末尾跑 `node scripts/ui-lint.mjs`. 现有违例记在 `scripts/ui-lint-baseline.json`, 只挡新增; 修掉存量后跑 `--update` 收紧基线. 确属规范允许的例外, 经审查后 `--update` 并在 PR 正文写明理由. `--list` 列出全部违例位置.
- **审查**: 动到 `web/src/` 界面的 PR, 合入前由界面一致性线程按下表审一遍 (PR 正文附截图或写明「无可见变化」):

| 查什么 | 依据 |
|---|---|
| 新页面 / 新区块用了共享件 (PageHeader、BrowsePageShell、EmptyState、FormModal、CountBadge) | §1、§7、§8 |
| 带分页的页面: 页头与分页切换只在路由页渲染一次, 分页内容组件里没有 `PageHeader` / 标题, 分页自己的计数与按钮在 `TabToolbar`; 切换分页页头不跳 | §1「带分页的页面」 |
| 同一页各视图的控件形态、位置一致 (例: 任务页两种视图的筛选行) | §2 |
| 颜色按语义表 | §6 |
| 窄屏 420 宽: 主动作可见、表格不截操作列、按钮不被压成单字 | §3、§9 |
| 文案走 i18n、中英都有、标点一致 | §10 |
| `ui-lint` 基线没有无理由地变大 | §12 |
