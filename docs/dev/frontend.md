# 前端架构

> 入口: `web/src/`. 本文只写信息架构、跨模块约定与易回归点; 段内细节见所指向的文件与注释.

## 信息架构

导航按域拆分, 不是扁平功能列表. 首页 `/` 是产品对话 (Amane), 不是片库. 每个页面在侧栏或别页分页里的归处、旧地址跳转见 [fork-settings-layout.md](fork-settings-layout.md) (fork).

| 域 | 路由 | 页面文件 | 主要协作文件 |
|----|------|---------|-------------|
| **Browse** | `/` | `routes/index.tsx` | `components/agent/` (`agent-home.tsx` 为对话主体), `lib/agent/` |
| **Browse** | `/meta` | `routes/meta.tsx` + `meta.index.tsx` | `components/media/` (`poster-grid` / `meta-table` / `facet-filter-controls`), `lib/media/browse.ts` |
| **Browse** | `/meta/$metadataId` | `routes/meta.$metadataId.tsx` | `components/media/playback-panel.tsx` → `playback-player.tsx`, `comment-section.tsx` → `comment-body.tsx`, `components/markdown/`, `lib/media/comment-markdown.ts`, `lib/media/metadata-fields.ts`, `components/media/field-lock.tsx`; (fork) 下半部的三个页签 `components/metadata/detail-tabs.tsx`, 页头「更多」`film-more-menu.tsx` |
| **Browse** | `/actors` | `routes/actors.tsx` + `actors.index.tsx` | `components/media/actor-grid.tsx` / `actor-table.tsx`, `lib/actors/browse.ts` |
| **Browse** | `/actors/$actorId` | `routes/actors.$actorId.tsx` | `components/media/actor-card.tsx` / `actor-edit-dialog.tsx` / `field-lock.tsx`, `lib/actors/fields.ts`, `hooks/use-facet-identity-actions.tsx` |
| **Browse** | `/catalog/...` | `routes/catalog.tsx` + `catalog.index.tsx` + `catalog.$kind.tsx` + `catalog.$kind_.$facetId.tsx` | `components/media/catalog-facet-table.tsx`, `facet-rules-panel.tsx`; 「查找重复」`components/metadata/facet-dedup-button.tsx` (分类页与演员页共用) |
| **Browse** | `/saved-queries` | `routes/saved-queries.index.tsx` | `components/saved-query/`, `lib/saved-query/` |
| **Browse** | `/saved-queries/$queryId` | `routes/saved-queries.$queryId.tsx` | `components/saved-query/`, `lib/saved-query/` |
| **Files** | `/libraries` | `routes/libraries.tsx` + `libraries.index.tsx` | `components/library/library-form.tsx` |
| **Files** | `/libraries/$libraryId` | `routes/libraries.$libraryId.tsx` | `components/library/` (文件表与扫描 / 整理入口) |
| **Files** | `/cloud115` | `routes/cloud115.tsx` | (fork) `components/cloud115/` (见 [cloud115.md](cloud115.md)) |
| **Files** | `/transcode` | `routes/transcode.tsx` | (fork) `components/transcode/` (见 [transcode.md](transcode.md)) |
| **Fetch** | `/feeds/sources` | `routes/feeds.sources.tsx` | `components/feeds/feed-sources-table.tsx`, `lib/feeds/opml.ts` |
| **Fetch** | `/feeds` | `routes/feeds.tsx` (页头与「阅读 / 订阅源」切换) + `feeds.index.tsx` | `components/feeds/feed-reader.tsx` / `feed-sidebar.tsx`, `lib/feeds/` |
| **Fetch** | `/forum-links` | `routes/forum-links.tsx` | 分页 (`?tab=`): 链接、追踪列表、下载列表 (`components/forum/`, 见 [forum-download.md](forum-download.md)), JavLibrary 同步 (`components/javlibrary-sync/`) |
| **Progress** | `/tasks` | `routes/tasks.tsx` | `components/task/task-tree.tsx`, `lib/task/`; `?tab=schedules` 是定时任务分页 (`components/schedule/schedules-page.tsx`, `components/cron-picker/`, `lib/cron.ts`) |
| **Browse** | `/series-gaps` | `routes/series-gaps.tsx` | 系列补全总览 / 订阅 (共用 `series-filter-bar.tsx` 与 `lib/series-list-filter.ts`: 搜索、种类多选、缺口 / 订阅 / 新片 / 出错筛选都存进地址, 查询、排序、分页在 `GET /series-catalogs` 接口层, 详情页靠 `from` 返回原状态); 系列详情页 (`/catalog/series/$facetId`) 的「全部作品」区在 `components/series/` |
| **Progress** | `/nfo-reviews` | `routes/nfo-reviews.tsx` | 「待处理」: 分页 (`?tab=`) 按要定的是什么分组 (`TAB_GROUPS`; `components/reviews/`); 导入 / 还原入口在 `components/library/library-media-table.tsx` |
| **Program** | `/data` | `routes/data.tsx` | 分页: 占用与清理 (`components/data-usage/`, `lib/data-usage.ts`; 名称与说明由前端按后端的 `type` 翻译 (`dataUsage` 命名空间), 本机目录分四块取 (`part`), 先算好的先显示, (fork) 资源那块算出来前先显示后端记着的上一次结果并标时间; 媒体库不随页面扫描, 点「统计媒体库」才请求)、回收站 (`components/data-usage/trash-panel.tsx`: 按库看旧图片与整理后的旧文件)、来源追溯 (`components/lineage/lineage-panel.tsx`, 查询条件也在地址里, 参数定义由该组件导出、数据页并入自己的 search, 切换分页只留 `tab`)、离线重算 (`components/lineage/recompute-panel.tsx`)、日志 (`components/log/logs-page.tsx`, `stores/logs.ts`; 等级按钮是「显示哪些等级」, 默认信息及以上, `lib/log-levels.ts` / `lib/log-filter.ts`) |
| **Program** | `/settings` | `routes/settings.tsx` | `components/schema-form/`, `hooks/use-config.ts`; 账号与密钥页 (`components/connections/` 各站、密钥、本机服务能不能用)、代理与网络页的网络检测 (`components/network-check/`, `hooks/use-network-check.ts`)、插件页 (`components/plugins/`, `components/path-picker/`) |

弃置 (`components/metadata/discard.tsx`): 详情页「更多」里的「弃置」与对话框 (预设多选加自填原因加评价)、弃置态面板 (原因、评价、压缩包位置, 撤销前先查 `discard/archives`, 压缩包缺失只提供「只清除弃置状态」), 提交后轮询任务到结束再刷新; 弃置态不挂播放面板, 只留预告片. 列表海报卡有「弃置」角标, 浏览页有 `discarded` 三态筛选 (选项名「都显示 / 只显示弃置 / 不显示弃置」, 对应不传 / `true` / `false`, 存在 URL 搜索参数里, 默认都显示).

测试模式卡片 (`components/test-mode/test-mode-card.tsx`) 由 `routes/settings.tsx` 插在 `test_mode` 一节表单之上, 顶栏标记在 `app-shell.tsx` (读配置查询, 不轮询状态接口; 状态接口会扫描存放处, 只由卡片使用 `hooks/use-test-mode.ts`); 撤回结果在任务面板里列出跳过 / 失败项.

「受影响的片」卡片 (`components/provenance/affected-films-card.tsx`, 数据 `hooks/use-provenance.ts`) 由 `routes/settings.tsx` 放在设置页顶部: 改设置的地方就是产生受影响片的地方, 保存后的提示也在该页; 没有受影响的片时不渲染. 保存成功后 `routes/settings.tsx` 比较保存前后的各步骤指纹与活跃任务数, 按需弹出提示, 入口回到该卡片.

Settings 的表单由 `HotSettings` schema 自动生成; 左侧的分组、每页由哪些 section 的哪些字段组成、哪些字段收进「高级」, 由登记表 `components/settings-layout/layout.ts` 决定 (本 fork 自加, 见 [fork-settings-layout.md](fork-settings-layout.md)). 新增一节要同步 `settings.json` 的 `tabs` 与 `fields` 两组文案, 页名与块名在 `layout` 组. 只有 `fields` 与枚举有编译期断言 (`i18n/check/setting-schema.ts`); `tabs` / `sections` 缺 key 不会被 `pnpm check` 挡住, 界面直接回退显示原始 key, 因此这两组要人工核.

路由由 `@tanstack/router-vite-plugin` 从 `routes/` 生成 (`routeTree.gen.ts` 不手改): 文件名的点号即路径层级, 需要独立 URL 又共享布局的一层写成 `xxx.tsx` + `xxx.index.tsx`, 叶页与父级同段时用尾随 `_`. `tanstackRouter()` 必须排在 JSX 转换插件之前, 顺序颠倒时构建失败.

片库 / 演员 / 分类无独立「管理」路由, list 视图才有多选与破坏性操作 (fork 例外: 影片海报墙与分类详情有「多选」, 见 `hooks/use-film-selection.ts`, 片库影片 / 片库系列 / 分类详情共用, 批量动作在 `components/media/film-selection.tsx`); 多选批量一律走批量端点 (一次请求一次落库, 不逐条发请求), 单行按钮复用同一入口. 多选只作用于可见集合: 筛选 / 排序 / 页大小变化即清空, 翻页不清空; 不得用 key 重挂载重置多选, 那会连带销毁表格内的批量标志与弹窗. (fork) 例外: 115 原版核实、115 传输与转码清单翻页即清空 —— 这几张表的批量动作只对当前页查回来的条目算得出能不能做 (状态每几秒刷新), 留着看不见的勾选会让按钮上的动作与实际范围对不上. 订阅阅读器例外, 它用于跨源多选, 切换来源时不清空. Feed 相反, 阅读器与源表不共用布局. 查询预设是管理页例外: `/saved-queries` 只列已保留的预设, 全选与批量操作作用于过滤后的可见集合; 会话页的预设面板反过来只列当前会话的临时预设. 侧栏「全部 / 未分组」不经深链进入. 

**列表默认**: 「设为默认」把 `lib/nav-defaults.ts` 白名单内的列表参数 (排序、筛选、视图) 存进 ui store, 只在进入页面时补进地址, 因此 URL 仍是列表态的唯一事实来源 —— 页面内清除的筛选不会被默认重新写入. 随机排序的种子不进默认: 它是当次浏览的临时态, 每次从侧栏进入都重新抽取. 随机排序只在片库栅格视图有入口 (排序菜单), 列表视图经表头排序没有该项; 演员详情页复用同一份排序项但会过滤掉需要种子的项 (`lib/media/browse.ts` 的 `sortOptionsWithoutSeeded`), 新增消费方须照此处理.

(fork) **上次的选择**: 各页的显示方式、排序、筛选与页签由 `lib/last-view.ts` 统一记住, 页面自己不存也不读. 页内改了地址参数就记变了的那几个; 从别处进入页面时由 `routes/__root.tsx` 补进地址, 设了「设为默认」就只补默认. 后退 / 前进与刷新沿用地址原样; 带筛选或搜索词的链接只补显示方式与排序. 每个参数算哪一类登记在 `lib/last-view-pages.ts` (分类口径见文件注释), 路由新增地址参数或新增带参数的页面必须登记, 漏了由 `last-view.test.tsx` 报错. 记住的筛选必须在页面上看得见、能一键清除. 已在本页时仍要当作「进入」的链接 (侧栏、`FacetBadge`、全局搜索) 须带 `state: { lastView: "arrive" }`; 页内切换页签的跳转须并上 `tabView()`, 否则新页签拿不到自己的筛选. 页签各有自己地址的页面 (片库 / RSS / 助理 / 分类) 登记在 `last-view-pages.ts::SECTION_PAGES`, 侧栏用 `sectionTarget()` 回到上次的页签; 不进地址的面板内选择 (下载列表的进行中 / 已结束) 用 `lib/ui-prefs.ts`.

**表头排序**: 数据表一律用 `SortableTh`; 状态写进 URL 的 `sort` / `order` (`lib/url-state.ts::useUrlSort`, 路由须在 `validateSearch` 声明, 改排序回第 1 页, 取消排序回到接口默认顺序). 服务端分页的表必须把 `sort` / `order` 交给接口 (只排当前页会误导), 白名单字段枚举在 `db/review_sort.py`, (fork) 115 网盘的几张表在 `db/cloud115_sort.py` (来源与整理清单现算出来, 在 `api/cloud115_table_sort.py` 里排完整张表再切页), 转码任务在 `db/transcode_sort.py`; 枚举列按枚举定义的先后排; 同一页几个页签共用 `sort` / `order` 时换页签要清掉; 一次取全的表用 `lib/table-sort.ts` 前端排序 (空值恒排最后). 弹窗与嵌在别页的小表用 `useLocalSort`, 不进地址, 按表名存本机. 弹窗 / 嵌入卡片里服务端分页的表 (标签译名、成果清单问题明细、受影响的片) 用 `useLocalSort` 取状态, 同时把 `sort` / `order` 传给接口, 改排序回第 1 页. 动态列的结果表 (查询预设结果) 的列名即白名单, 服务端按结果里的列校验 (不在则 422); 分组树表 (数据占用) 只排组内条目, 组标题行不动; 查询结果表 (来源追溯) 的排序状态不进地址, 因为地址只记查询条件且提交时整体替换.

**列表筛选**: 片库与演员筛选写入 URL, 桌面面板开关按页持久化. 演员范围实时校验, 按 Enter 或离开输入组提交. 单项组不保留匹配方式; 清空保留排序与视图, 演员空性别表示不限.

**入口分流**: 非演员实体进 `/catalog/$kind/$facetId`, 演员进 `/actors/$actorId` (演员不进入 `/catalog`); `FacetBadge` 默认深链分类, 筛选深链 `/meta`.

**分类收藏与删除**: 星形控件在列表动作列与详情页标题行 (窄屏动作列只容一个按钮, 一律走详情页), 词云与索引页徽章只有只读星标; 收藏、删除与规则的移除都只有批量入口, 单行提交单元素数组, 收藏整体赋值不逐项取反, 删除确认框带剔除名单勾选 (用户标签没有); 「收藏」筛选与演员页的「有头像 / 无头像」同形, 用共享的三态分段控件放在高级筛选区, 取值是 URL search 上的字符串三态, 只在支持收藏的 kind 上渲染与发送; 索引页顶部的收藏区块按五个 kind 各取一次列表, 全部就绪且至少一项非空才渲染.

(fork) **分类视图**: 词云 / 列表 / 海报; 海报模式请求列表时带 `with_cover`, 图取自响应的 `covers` (取法见 `db/repos/facet_covers.py`), 与列表共用每页条数; 「全部」是 `lib/page-size.ts::PAGE_SIZE_ALL`, 须等于 `api/support/facet_covers.py::FACET_LIST_MAX`. 功能按钮自己的设置入口收进按钮 (`SplitButton` 的下拉或弹窗页脚), 页面上不在它旁边另摆齿轮.

**改名与合并**: 制作商 / 发行商 / 系列 / 演员的确认框带 NFO 说明与「同时按模板整理」(默认不勾, 传 `reorganize`), 标签只带 NFO 说明, 由 `use-facet-identity-actions.tsx` 统一处理; 设置里关了 `facet_dedup.sync_nfo` 时都不显示; 其余分类不带.

**收藏**: 影片与演员各自复用两处动作位 — 列表行内星标 (窄屏并入行菜单) 与批量选择栏; 分类的收藏另有控件 (`facet-favorite-star.tsx`), 两者端点不同, 不要合并. 影片与演员的批量收藏都走 `/batch` 的 `favorite` / `unfavorite`, 提交后失效各自的列表与详情查询.

(fork) **收藏按钮与片库页签** (`components/library-shelf/`): 片库与演员页视图切换右边的「收藏」按钮写 URL `favorite=true`, 列表请求带同名参数, 与筛选同时生效, 清除筛选时保留. 片库的「系列」页签 (`tab=series`) 由路由组件分流到 `library-series-page.tsx`, 与影片页签共用 `metaSearchSchema` (排序另记 `series_sort` / `series_order`), 行取自 `GET /series-shelf`; 海报模式每行滚到附近才按 `series_id` 取影片. 左右翻的计时在 `shelf-carousel.tsx`: 两端悬停挂在位置格上 (翻页只换格里的影片, 鼠标不动就不触发离开), 只认鼠标指针; 等待秒数与开关读设置 `series_shelf`. 分类收藏写入后同时失效 `listSeriesShelf`.

(fork) **系列部数与系列封面**: 系列部数在有补全数据时显示「N/X 部」(`lib/series-count.ts`): X 是系列补全页头部的正片总数 (`series_total` / `total_works`, 与总览的 `total` 同口径), N 是 X 里拥有的部数 (`series_owned` / `owned_works`: 有在库视频, 或有资料且 115 上有视频或压缩包, 弃置的也算, 见 `db/repos/ownership.py`; 正片与它的限定版合算 1, 所以 N≤X), 两个数由后端 `series_catalog_progress` 按批现算, 没关联清单、清单没刷新成功过或清单里没有正片时只显示「N 部」. 一个本地系列至多关联一张清单. 设置 `series_shelf.mosaic_cover` (默认开) 打开时, 分类页与系列补全总览的系列海报在片库满 4 部时用最新 4 部拼 2x2 (`components/media/cover-mosaic.tsx`, 前端 CSS 网格, 后端不合成图), 否则显示最新一部; 封面标记叠在整张图上. 「全部作品」的剧照查看器带上页面当前显示的作品列表 (`FanartLightbox` 的 `works`): 靠图片的一对按钮 (←/→、触屏滑动) 翻同一部的图, 靠屏幕边的一对 (↑/↓、PageUp/PageDown) 换作品. 看图层 (影片详情与系列补全共用) 点图或点图外都关闭, 翻页与缩放按钮除外.

**评论**: 排序存本机, 编辑态只在组件内, 都不写地址栏. 正文按 GFM 渲染; 时间戳经 rehype 插件改写, 链接与代码内的文本不参与; 预览与正式渲染共用组件, 预览中的时间戳不响应点击; 图片直接内联. 编辑与预览按阅读态的正文高度对齐, 模式切换与保存/取消位于 header; 内容超出在正文区内滚动. 自动链接边界由 GFM 决定, 全角标点后的中文会并入地址. 影片详情与演员详情的用户标签与刮削标签分栏; 加减菜单一次提交多名, 但固定为两次请求 — 待新建的名称先经 `POST /api/facets/user_tag` 换成 id, 再与已选 id 一起交给所在页的挂载端点 (影片 `/api/metadata/batch/user-tags`, 演员 `/api/actors/batch/user-tags`), 端点语义见 [api.md](api.md). 演员浏览经由 `/api/actors`, 身份治理仍调用 `/api/facets/actor`, 筛选字段的单一事实源是 `lib/actors/browse.ts`; 演员详情出演作品的排序项与片库同源 (`lib/media/browse.ts` 的 `METADATA_SORT_OPTIONS`), 记忆落在 ui store 的 `actorWorksSort`.

**播放**: 面板先取来源列表 (不调用插件因此立刻渲染), 流列表按需加载; 两级选择经 `EnumToggle` 平铺, 失败信息条给出重试入口. 来源顺序由用户在插件页 `PlaybackOrderSection` 维护, 面板按它重排, **位置 0 即默认探测的来源**. 详情页的预告片与点播经 `playback-player-lazy.ts` 共用同一份播放器声明, 播放画面只由该播放器渲染; 主机侧契约见 [plugins.md](plugins.md), 手势、全屏与浮层的约定见 `components/media/playback-panel.tsx` 与 `playback-player.tsx` 的文件注释. 画面的右键菜单可把当前进度发成一条评论, 写入入口在播放面板 (播放器不加载评论区的 chunk); 触屏没有右键, **暂停态长按**是它的替代入口, 播放态长按仍是倍速.

## 列表分页

**list** 视图与订阅源、库文件表采用 `BrowsePageShell fill`: 标题 / 搜索不滚, 剩余高度交给 children; 视口高度取 `APP_SHELL_MAIN_HEIGHT` (`components/layout/app-shell-metrics.ts`), 不允许再手写一份 calc. `ListToolbar` 是表体壳, **唯一**分页固定于视口底; `grid` / `cloud` 禁止 fill.

(fork) 宽屏的高级筛选面板 (`filterPanel`) 进**右侧抽屉** (440px, 遮罩很淡, 不锁滚动, 点外面或 Esc 关闭; 顶部是「清除全部」), 不再插在列表上方, 展开时不会把影片推出第一屏; 开合由页面上的「筛选」按钮控制, 页面把状态经 `filterOpened` / `onFilterOpenedChange` 传给壳. 抽屉状态是页面内的 `useState(false)`, **进页面默认关闭, 不跨页面、不跨刷新保留**; 已选条件靠按钮高亮与页头下的 `BrowseFilterSummary` 标签行呈现. 面板内的控件在抽屉里常驻展开 (`opened` 恒为 true), 分类下拉在抽屉里一行两个. 列表模式 (`fill`) 同样用抽屉.

窄屏 (md 以下) 的 `BrowsePageShell` 只剩一行: 标题 + 视图切换 + 筛选入口, 摘要 / 搜索 / 高级筛选面板 / 附属控件 / 右侧动作全进底部面板; 带高级筛选的列表页必须把面板经 `filterPanel` 槽传入, 不允许把 `<Collapse>` 放进 children — 否则开关与面板会分处两地. 同一批控件只渲染一处: 两个断点各一份会让搜索框在 DOM 里存在两个. `SelectionBar` 无选中时在窄屏整条不渲染; 订阅浏览页的 `FeedReader` 用同一形态.

图标按钮的悬浮说明必须经 `HintedActionIcon` (Mantine Tooltip), 不允许 HTML `title`; disabled 控件须再包一层可接收指针事件的元素.

## 海报栅格

片库 grid 短边锚定 (`layout="adaptive"`, 行切分见 `lib/media/adaptive.ts`), 演员墙与分类详情列宽相等. 两者都按图片加载后的自然尺寸取比例, 缓存在 `lib/media/poster-image.ts`, 键是卡片实际请求的地址, 跨路由复用, 首屏混合比例的页面因此只重排一次. 自适应栅格另需复用上次测得的容器宽度: 行切分依赖它, 首帧没有行就没有高度, 路由回退的滚动恢复会被限制为列表顶部; 片库、演员墙、演员作品与分类详情的 infinite query 另以 `lib/infinite-list.ts` 的 `BROWSE_GC_TIME` 保留已加载页, 库默认的 5 分钟过期后同样只剩第一页. `ProxyImage` 的每个渲染分支都必须转发 `onLoad` / `onError`, 否则拿不到比例, 失败也不退化为番号占位. 四个浏览栅格的哨兵按一屏预取 (`GRID_PREFETCH_MARGIN`), 并在每页到达后重建观察器: 交叉状态不变时观察器不再回调, 追加一页后哨兵仍在预取区内就会停在底部不再取页. 四个栅格用 `flattenUniquePages` 拼页并按 id 去重: 按更新时间排序时刮削会把条目顶到最前, 已加载的条目后移、下一页再出现一次; offset 仍按原始条数算.

## 窄屏

**视口高度统一经 `--amane-vh`**: 默认 `100vh`, 入口检测到 `dvh` 时替换成 `100dvh`. 禁止在样式或组件属性里写死 `dvh` — Chromium < 108 的 WebView 会整条丢弃含它的声明; 第三方样式 (Mantine) 里的 `dvh` 由构建期替换成同一变量. 浮层另取 `--amane-vv-top` / `--amane-vvh` (入口按 `visualViewport.offsetTop` 与 `height` 实时写入; 主题里 Drawer 的定位容器上沿与高度即取它们): 软键盘只缩小视觉视口, 布局视口是否跟着缩、是否被上推由内核决定, 贴布局视口绝对定位的浮层会随键盘跳动, 或在键盘上方留出与上推量同高的空白.

**CSS 数学表达式只能经 `style` 写入**, 禁止作为 Mantine 样式属性的值: 样式属性把字符串中的裸数字视为像素并除以 16 转成 rem, 于是 `calc()` 内出现长度相乘, 该声明在计算时判为无效并退回初始值. 只有以 `calc(` / `clamp(` 开头的字符串原样透传.

`style` 与 `mx="auto"` 并用时必须同时给 `w="100%"`: 外层是 flex 列容器时, `margin-inline: auto` 会取消拉伸, 元素宽度塌缩为内容宽.

导航栏在 `sm` (768px) 折叠, 页面内部布局 (三列标题行、并排分栏、内容侧栏) 一律用 `md` (992px): 768px 上导航栏刚展开, 内容宽度反而收窄. 新增断点只允许落在 `base` 至 `md`, `lg` 以上是已验收的宽屏基线, 不得改动.

显隐用 `visibleFrom` / `hiddenFrom`; 必须更换控件形态时用 `useNarrowViewport()` (`hooks/use-narrow-viewport.ts`), 其断点参数必须与同一处显隐用的 `hiddenFrom` 一致 — 不一致会在中间区间同时渲染两套控件. 钉高页面必须让顶栏 chrome 可折叠: 筛选与批量操作在窄屏收进 `Menu` / `Drawer`, 滚动区给出下界, 外层容器纵向可滚动 — 否则表体被压成 0 高且分页被裁掉. 窄屏侧栏统一采用 `routes/feeds.index.tsx` 的 Drawer 范式: 内容侧 `hiddenFrom`, 抽屉与触发按钮取同一断点. HTML5 拖拽排序在触屏设备不可用, 有序列表必须在窄屏提供等价入口.

## Schema 表单

Settings、任务提交、定时创建、metadata 编辑共用 `components/schema-form/`: Pydantic → OpenAPI → FieldRouter; `x-*` 清单见 `schema/types.ts`, 字段控件细节见该目录与字段注释. 数值字段不设 `min` / `max` / `step`: 越界值由表单校验在字段下方提示, 控件既不钳位也不提供微调箭头, 这是既定形态而非遗漏的参数.

`SchemaForm` 双模式 `patch` (dirty 门控, 只提交 diff) / `create` (完整值); dirty 保存条用 `affix` 固定于视口底, 编辑弹窗里必须抬到 Modal 之上. 空值编码统一经 `schema-form/encode.ts` (按 Create / 列 schema 判空), `x-frozen-keys` 必须保留全部 key; 不允许对着 PATCH partial schema 编码, 手写 Library / Feed 表单经同一个编码器出 body. 任务与定时提交用 `DiscriminatedSchemaForm`; 短枚举共用 `EnumToggle`, 定时 cron 用 `CronPicker` (产出本机时间口径的 5-field, 与后端 croniter 一致; 旧行 UTC 口径的换算见 [task-system.md](task-system.md)). 按 UTC 存的设置 (论坛定时搜索) 标 `x-widget: "UtcCron"`, 设置页与开启弹窗共用 `forum/utc-cron-input.tsx`: 每天 / 每周按本机时间选、存 UTC, 其它写法按 UTC 手填.

## 对话通道

`/` 的实现边界见 [agent.md](agent.md). 前端四点: 对话经 AG-UI (`@ag-ui/client` + `@assistant-ui/react-ag-ui`), 不经 hey-api 也不经 `/ws`, 且 `@ag-ui/client` 必须停留在 0.0.x —— react-ag-ui 的 peer 依赖为 `^0.0.59`, 1.x 调整了 `Message` 内容部件的类型, 与之不兼容; 请求统一经由 `lib/api-token.ts` 的 `apiFetch` (纯透传, 只把 401 转成登录门); 读 assistant-ui 线程状态的 hook (`useAuiState` / `useAgUi*`) 须在 `AssistantRuntimeProvider` 之内 — 持有 provider 的那个组件读不到, 要另起子组件; 展示只认回放行 — `lib/agent/trace.ts::foldTrace` 的产物直接渲染, 本页发起的回合也跟随 `.../agui/events` (从 `after_seq` 接上, 回合未收尾时重开), 运行时的消息虽同步同一份 fold 但不参与渲染, 因此直播与刷新同形, 决不允许另建一份消息状态.

渲染侧的流式提示按「回合是否在跑」推导, 不来自部件状态, 且只给末条消息: 末段正文带光标, 未拿到回执的工具卡片与仍在产出的活动块显示转圈. 活动块 (一段连续的思考、工具调用与重试) 一律收起, 不设条数阈值; 正文不入块 — 夹在工具与思考之间的回复因此照常显示, 活动被正文切成若干块, 块内的各类内容各自成条, 可单独展开 (思考给首行摘要, 工具给名字, 重试给次数与等待时长). 块标题给块内计数与产出状态 (思考中 / 工具运行中), 收束后按回放行的 `at` 给块内耗时 (不足一秒报 `<1s`), 含未决审批时强制展开. 原始错误只在重试条展开后出现. 用量与回合总计都是该轮消息里的部件, 保留在各轮轮末.

## 实时与状态

`lib/connection.ts` 是模块级 WS 单例 (指数退避 + 断连轮询降级), 入站经 `parseWSEvent` 窄化. 任务查询的失效必须用同形对象前缀 (`[{ _id: "getTaskChildren" }]`), hey-api 生成的 query key 不是字符串前缀. 任务页默认是分组视图 (`components/task/task-group-panel.tsx`: 顶部总览、一次请求一行、展开后行内分页的单任务树复用 `TaskTree`; 搜索参数 `view=tasks` 回到旧的全部任务树). 分组查询 (`listTaskGroups` / `getTaskOverview` / `listTaskGroupTasks`) 只在服务端合并节流后的 `task_group.updated` 与断线轮询时失效 (`invalidateTaskGroupQueries`), 不随逐条 `task.*` 事件失效.

| 数据 | 存储位置 |
|------|--------|
| 列表 / 详情 | TanStack Query (invalidate) |
| 高频流 (进度 / 日志) | Zustand; 任务日志历史在展开详情时经 `GET /tasks/{id}/log` 取, 与实时条目按记录去重合并 (`lib/task/log.ts`) |
| 对话增量 | AG-UI 事件流 (与 WS 正交) |
| 导航态 (筛选 / 排序 / page / view) | URL search |
| 列表密度 / 列宽 / 主题 / 播放源顺序 / 列表默认参数 | Zustand (`amane-web`) |
| (fork) 上次的选择: 地址里的列表参数 | `lib/last-view.ts` (`amane.last.*`) |
| (fork) 上次的选择: 不进地址的显示方式、小表排序、开关 | `lib/ui-prefs.ts` (`amane.pref.*`); 搜索词用 `useVisitText`, 离开即清空 |

(fork) 三条公共约定, 新页面沿用现成的件即生效: 列表分页一律用 `components/common/list-pagination.tsx`, 地址里的页码超界时由它退回末页 (`hooks/use-page-in-range.ts`, 退回用 replace, 不占后退记录); 地址参数解析失败由路由级 `components/route-error.tsx` 只去掉坏的那个 (`lib/search-repair.ts`), 其余条件保留; 带 `UnsavedChangesBar` 的表单在离开前确认 (`hooks/use-unsaved-guard.ts`). 浏览器测试见 [testing.md](testing.md).

OpenAPI 字符串联合若需运行时迭代, 集中放置于 `lib/exhaustive-maps.ts`, 禁止在路由里再手抄一份.

## 图片

外站图经由 `/api/resources/proxy` (`proxyImageUrl`); 评论正文的图片例外: 直接内联, 懒加载且不发送 Referer, 失败降级为链接 — 代理会写入 `Resource`, 评论 URL 不在清理存活集合内. `<img>` 不能带 Authorization, 鉴权靠 cookie. 裁切基准是源图 (海报 `thumb_urls[0]`, 演员头像 `image_urls[0]`) 对应的 Resource 本地文件; 两者共用 `ImageCropDialog`, 只提交像素坐标, 不上传 blob.

(fork) 封面标记是 CSS overlay, 不修改 Resource 像素. 四种封面 (影片、演员、系列作品、分类) 上有哪些标记与默认样子登记在 `lib/cover-marks/registry.ts`, 卡片只把内容交给 `components/cover-marks/cover-marks.tsx` 的 `CoverMarks`, 不自己定位或上色; 用户修改过的项存 `ui.cover_marks` (列表, 只含与默认不同的项; 字典走 PATCH 的逐键合并, 删不掉条目), 设置页是 `components/cover-marks/settings/`. 新增标记: 登记一条, 在 `coverMarks.json` 写名称与示例, 卡片给内容. (fork) 每个标记在自己的角里固定占一行 (`lib/cover-marks/slots.ts`): 行与行高只由设置决定, 与卡片有哪些内容无关, 没内容的行空着; 不会同时出现的几个在登记表里写同一个 `slot` 默认共用一行; 用户能在设置页改 (`ui.cover_marks[].slot` 是行名, 同一位置里行名相同的共用一行, 只存与默认不同的), 行名不要和标记 id 重名. 左右两格在同一个 flex 行内, 左格优先、放不下时省略 — 左右不得各自绝对定位, 相向挤压会重叠. 封面矮到上下两条带会相撞时整体缩小 (`lib/cover-marks/fit.ts`, 字号最小 7.5px, 再放不下先收窄行距, 仍放不下不显示最靠里的行), 位置不变. 换默认位置要写 `legacyPosition`, 旧设置里只有先后的记录按它放. 上游的 `FilePhaseOverlay` 不再使用, 上游在其中新增角标时到登记表补一条. 表格与文件列表仍用 `FilePhaseBadges`. `FanartLightbox` 必须 Portal 到 `document.body`. 外链图片的并发限流见 `components/media/proxy-image.tsx` 与 `lib/image-loader.ts` 的注释; 代理会下载上游原图并写入 `Resource`, 因此「对比来源」面板 (`components/metadata/merge-dialog.tsx`) 的图先渲染为与缩略图同形的占位块, 点击后才加载; 面板头的「加载全部图片」一次放开整个对话框 — 展开面板不得触发回源.

## `lib/` 分层

根目录只放跨域工具 (`confirm` / `exhaustive*` / `api-token` / `connection` / `shell` / `clipboard` / `utils` 等); 只服务一个产品域的模块纳入 `lib/<domain>/` (`actors` / `feeds` / `agent` / `task` / `media`), 不允许再往根上堆叠带域前缀的文件. 不设根 barrel, 调用方直引文件.

**复制一律经 `lib/clipboard.ts`**: `navigator.clipboard` 只在安全上下文 (HTTPS 或 localhost) 中存在, 局域网 http 访问与壳内低版本 WebView 下它是 `undefined`, 直接用会抛错并表现为「复制失败」. 该模块退回 `execCommand` 并返回成功与否, 失败提示由调用方给出.

`lib/shell.ts` 判定是否在壳内并给出壳的动作, 判据与桥的分工见 [android.md](android.md). 壳内顶栏在语言切换旁多一个 `/client` 入口 (手机图标; 不放在侧栏 — 手机上侧栏要先展开才能点到), 页面见 `routes/client.tsx` → `components/shell/client-settings.tsx`; 登录门 (`components/auth/login-gate.tsx`)、错误边界 (`components/error-boundary.tsx`) 与顶栏入口都据此给出「切换服务器」, 非壳环境下整块不渲染. `lib/pull-refresh.ts` 在根上装一次, 把触点处是否还有可向上滚的内容推送至壳. 壳内还会在根元素上写入 `data-amane-shell`, 供样式区分壳环境.

## 界面规范 (fork)

页面骨架、筛选、表格、按钮、徽标、颜色、弹窗、空状态、窄屏、文案的统一写法, 以及改前改后截图、`ui-lint` 机检与界面审查流程, 见 [ui-guidelines.md](ui-guidelines.md).

## 工程入口

`just generate` → OpenAPI 导出 + TS client 生成 (`web/openapi.json` 与 `web/src/client/` 为产物, 不手改). (fork) 两者不入库: 并行 PR 各自提交生成物时, 先合入一个, 其余常在生成物上冲突. 需要生成物的入口自行生成 —— `just dev` / `build` / `check-web` / `ci-static`, 以及 `Dockerfile` 的 `openapi` 阶段; 绕过 Justfile 直接执行 `pnpm dev` / `build` / `check` 前先执行 `just generate`; SPA 产物 `web/dist` 由 `src/amane/api/spa.py` 挂载, 缓存头与条件请求的约定见该文件. `vite.config.ts` 的 `legacy()` 声明运行期下限 (语法目标 + core-js polyfill), 面向版本落后的 Android WebView — 下限取舍见 [android.md](android.md).

前端不保存可配置的 API 基址, 一律以当前 origin 为基址 (相对路径或 `window.location.origin`): 同源是鉴权的前提 (cookie 与 WS 握手都无法跨源, 理由见 [android.md](android.md)). 开发时由 `vite.config.ts` 的 `server.proxy` 把 `/api` 转发到后端, 目标端口取 `AMANE_PORT` (由 Justfile 的 `_dev-web` 注入, 与 uvicorn 同一个变量), 因此改端口只需改环境变量.

路由组件由 `tanstackRouter()` 的 `autoCodeSplitting` 拆为独立 chunk: 只服务单个路由的重型依赖必须留在该路由的 chunk, 从共享模块导入会把它移回入口 chunk. 类型、i18n 与 lint 的硬性约束由 `pnpm check` (tsc / oxlint / oxfmt / i18next extract) 把关.
