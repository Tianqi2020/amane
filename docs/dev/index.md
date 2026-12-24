# 开发文档

> 本目录是**索引**: 只记录跨文件的边界、顺序、契约、取舍与踩坑, 字段、签名、枚举与单文件内部的原因去源码. 归属与判据见 [AGENTS.md](../../AGENTS.md)「内容归属」, 遣词造句见 [writing.md](writing.md), 项目用词见 [terms.md](terms.md).

阅读顺序:

1. [architecture.md](architecture.md) — 模块边界与启动编排
2. [config.md](config.md) — Cold / Hot 与进程内 rebuild
3. [data-model.md](data-model.md) — 所有权与多源聚合
4. [task-system.md](task-system.md) — 任务边界与 Worker

| 主题 | 文档 |
|---------|------|
| 注释 / 文档 / 提交说明 / 对话 | [writing.md](writing.md) (遣词造句) · [terms.md](terms.md) (项目用词, 按需查) |
| Issue 分诊 / 回答用户 (范围外、按设计如此、已定方向) | [decisions.md](decisions.md) |
| 爬虫 / 采集 fixture | [crawlers.md](crawlers.md) (含番号入参) · [crawler-testing.md](crawler-testing.md) |
| 特典版 / 同号多商品 (按文件片长选版) | [fork-special-edition.md](fork-special-edition.md) |
| 弃置片的包、钥匙与包登记 (fork) | [fork-discard.md](fork-discard.md) |
| 暂停处理标记与别的模块怎么判断 (fork) | [processing-hold.md](processing-hold.md) |
| 变性/伪娘类演员标记 (变性人 / 伪娘 / 女装男性: 来源、证据等级、存储) | [performer-flag.md](performer-flag.md) |
| FC2 社区记载出演者 (FC2CMADB 反查、登录、艺名对照) | [community-cast.md](community-cast.md) |
| 名称中文版 (演员 / 系列 / 片商 / 厂牌 / 片名的中文显示与 NFO 写法, 原名不变) | [localized-names.md](localized-names.md) |
| 代理池 (多出口、冷却与换出口、站点按名字选出口、存档多出口门) | [proxy-pool.md](proxy-pool.md) |
| JavLibrary 状态同步 (已拥有 / 看过了 / 想要清单、过盾 POST、账本) | [javlibrary-sync.md](javlibrary-sync.md) |
| 加入下载 (下载列表、请求状态机、JavLibrary 想要写入、示例截图的数据来源) | [downloads.md](downloads.md) |
| 论坛下载 (x1080x / x999x 按番号搜帖、下载附件抽链接、登录窗口、排期与配额) | [forum-download.md](forum-download.md) |
| 115 网盘整理 (登录、盘点、按番号与版本归档、清理垃圾与相同副本、撤销、后台加密重新打包) | [cloud115.md](cloud115.md) |
| 视频转码 (选参数与画质目标、与翻译共用显卡、替换片库里的文件、与 115 的衔接) (fork) | [transcode.md](transcode.md) |
| 合集识别 (总集编、短片合并与重新剪辑各收录了哪些片, 声纹比对, 总集编文件夹) (fork) | [compilation.md](compilation.md) |
| 外部程序的状态、更新、设置与日志 (mihomo、Ollama、超分、WinRAR、ffmpeg 等) (fork) | [dependencies.md](dependencies.md) |
| 来源插件 (影片刮削 / 播放) | [plugins.md](plugins.md) · [crawlers.md](crawlers.md) |
| 站点覆盖 / 默认路由 | [content-routes.md](content-routes.md) |
| API 端点 | [api.md](api.md) |
| 前端文件索引 (路由 → 文件) | [frontend.md](frontend.md) |
| 侧栏归组、页面并到哪、旧地址跳转、设置页分组 (fork) | [fork-settings-layout.md](fork-settings-layout.md) |
| 界面规范 / 界面审查 / 截图对比 (fork) | [ui-guidelines.md](ui-guidelines.md) |
| 表结构 / 迁移 | [database.md](database.md) |
| 第二层: 字段来源 / 身份判定记录 / 来源追溯 | [lineage.md](lineage.md) |
| 第三层: 成果清单 (写盘记录、核对任务) | [outputs.md](outputs.md) |
| 离线重算 (按当前规则重算并与库里比对、采用) | [recompute.md](recompute.md) |
| 翻译 / LLM | [llm.md](llm.md) |
| 助理 (首页对话) | [agent.md](agent.md) |
| 语义检索 (向量 sidecar / 索引生命周期) | [semantic.md](semantic.md) |
| 排障 / 回放刮削 | [observability.md](observability.md) |
| RSS/Atom 远程发现 | [feeds.md](feeds.md) |
| 文件发现 / CloudDrive webhook | [watcher.md](watcher.md) |
| 桌面菜单栏 / 托盘 / 打包 | [desktop.md](desktop.md) |
| Android 壳 (WebView / APK) | [android.md](android.md) |
| 后端测试、浏览器测试 | [testing.md](testing.md) |
| 同步上游 / fork 改动写法 / fork 偏离上游之处 | [upstream-sync.md](upstream-sync.md) |

同一事实只出现在一个文档; 其它位置用相对链接.
