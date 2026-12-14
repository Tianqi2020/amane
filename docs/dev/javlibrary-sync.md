# JavLibrary 状态同步

(fork) 把片库状态写到 JavLibrary 账号, 并存下账号上的「我想要」清单. 总开关 `javlibrary_sync.enabled` 默认关: 写接口的 `type` 对应关系 (`javlibrary_sync/gateway.py::FAVORITE_TYPE`) 与表单头还没实测核对, 核对前不要打开.

## 规则

| 片库里的片 | 账号上应有 |
|-----------|-----------|
| 在库 | 已拥有 + 看过了 |
| 弃置 (`Metadata.discarded_at` 有值) | 只有已拥有 (撤掉看过了) |
| 彻底删除 (账本里有、库里没有) | 由 `javlibrary_sync.include_deleted` 定: 真 = 撤掉两个标记; 假 = 不动; 空 (默认) = 不处理, 结果里报待决定的数量 |

「我想要」清单只存 (`javlibrary_wanted`), 以账号现状整体对账 (新增记首次看到时间, 不在清单里的删), 只在三份清单都读完后才对账.

## 读与写

- 读: `mv_owned.php` / `mv_watched.php` / `mv_wanted.php`, 每页 20 条, 走 `HttpClient.get_html`, 翻页间隔 `list_interval_*`. 清单页是登录页时停并触发登录熔断.
- 写: `POST /ajax/ajax_cv_favoriteadd.php` / `ajax_cv_favoriteremove.php`, 表单 `type`、`targetid` (详情页脚本里的 `$ajaxid`). 站点有 Cloudflare, 必须经过滤服务: `SolverBackend.post_form` (FlareSolverr `request.post`, 不用会话), 入口 `HttpClient.post_form_via_solver`; 没配 `network.browser.solver_url` 报 `CRAWLER_UNAVAILABLE`.
- 请求预算与刮削共用 (每小时 / 每天的站点上限, 经 `web.acquire`); 预算用完停在当前位置, 下次接着做.
- 每部片写入前随机等 `interval_min_s`~`interval_max_s`, 同一部的两次写入间隔固定 3 秒. 连续 5 部失败即停.

## ajaxid 的来源

按顺序取, 取到即写账本: 账本 -> `Metadata.raw.javlibrary.ajax_id` (爬虫解析详情页时顺手记, 不进聚合) -> 第一层 `sources.db` 页面观测关联的 `raw-pages.db` 详情页原文 -> 网络 (已知站内编号开详情页, 否则按番号检索). 站点上找不到的片 7 天内不再搜.

## 存储与任务

- 主库两张表 (迁移 `64785162b6ad`): `javlibrary_sync_entries` (账本: 番号、站内编号、ajaxid、我们最后写入的 owned / watched、最后同步时间与错误类别; 不对 `metadata` 建外键) 与 `javlibrary_wanted`.
- 任务 `JAVLIBRARY_SYNC` (`handlers/javlibrary_sync.py`, 逻辑在 `javlibrary_sync/executor.py`), 并发 1. 定时由 `javlibrary_sync/auto.py` 按设置 `cron` 入队 (本机时间, 重启不补跑); 已有同类任务时不重复入队.
- 日志只写番号、动作、结果类别, 不写 cookie 与页面内容.

## 接口与界面

`/api/javlibrary-sync/`: `GET status`、`POST run` (关闭或已有任务返回 409)、`PUT include-deleted`、`GET wanted`. 设置页「JavLibrary 同步」面板 `web/src/components/javlibrary-sync/javlibrary-sync-card.tsx` (总开关与「删掉的片」选择在面板里, 对应字段在通用表单中隐藏).
