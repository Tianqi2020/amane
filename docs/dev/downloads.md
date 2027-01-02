# 加入下载

(fork) 用户在系列页作品卡、「新片」页签、影片详情页点「加入下载」, 把片放进**下载列表**; 在「下载」页的「下载列表」标签里选「马上开始」或「加入定时任务」才会去论坛搜索 (用户 12-18). 加入时同时把片写进 JavLibrary 账号的「我想要」(见 [javlibrary-sync.md](javlibrary-sync.md)).

## 模块

- `db/download_models.py` 表 `download_requests` (主键番号), `db/repos/downloads.py` 数据访问, `downloads/` 业务: `service.py` (`DownloadService`: 加入 / 取消 / 重新搜索 / 交给论坛 / 对账)、`states.py` (显示状态)、`briefs.py` (列表与卡片用的摘要)、`auto.py` (后台: 每 60 秒把到期的 JavLibrary 写入入队, 每 10 分钟对账).
- 接口 `api/routes/downloads.py` (前缀 `/downloads`): `GET /downloads`、`GET /downloads/by-number/{number}`、`POST /downloads` (加入)、`POST /downloads/cancel`、`POST /downloads/research`、`POST /downloads/start` (`mode` = `now` / `schedule`)、`DELETE /downloads/{number}`. 论坛总开关关着时 `start` 返回 409 `forum_disabled`, 界面先问是否开启并可改定时时间 (cron, UTC). 系列页 (`SeriesWorkItem` / `SeriesAlertItem`) 带 `download` 摘要与 `discarded`.
- 前端 `components/downloads/` (状态矩阵 `download-state.ts`、角标、按钮、`use-download-actions.ts`)、`components/forum/forum-downloads-tab.tsx` (下载列表标签).

## 请求与显示状态

- 请求只存 `active` / `canceled` / `done` 与类别 `download` / `redownload` (弃置过的片重新下载); 「待下载 / 有链接 / 没找到」与搜索阶段 (`listed` 只在列表里 / `scheduled` 已交给论坛 / `searching` / `finished`) 由论坛追踪与链接实时算 (`downloads/states.py`). 「有链接」只算视频来源的链接 (磁力 / ed2k / 网盘), 外挂字幕不算.
- 加入: 片库里已有视频 -> `in_library` (要换版本先弃置); 弃置了且 115 上有视频或压缩包的算已拥有 -> `archived` (不加入, 「重新下载」按钮置灰, 用「撤销弃置」取回); 其余弃置过的 -> `redownload`; 已在列表里 -> `already`. 取消 / 完成: 追踪项还原接管前来源或删除, 链接保留; 取消时我们写过的「我想要」排队撤掉, 没写过的直接作废, 原本就想要的 (`preexisting`) 不撤. 完成 = 片库里出现了视频 (对账), 同样排队撤「我想要」(不论是否用户原本标的), 并标「拥有」: 后续 JavLibrary 同步对已入库的片按规则去重.
- 重新下载到手后: 弃置标记由用户清除 (`restore`); 压缩包还在时也允许「只清弃置状态」(`handlers/discard.py`), 旧压缩包指向存 `download_requests.discard_archives`.
- 版本卡不单独加入 (前端规则): 原片在库不出按钮, 原片不在库显示原片的下载状态; 重发 / 分割 / 合集按自己的番号加入.
- 下载列表另标出 115 上已有这部片 (`DownloadItem.on_cloud115`, 只读 115 索引) 与这次请求以来最近一次云下载或取回 (`transfer`), 都不改变请求状态; 交给 115 云下载见 [cloud115.md](cloud115.md).
- 角标颜色只用状态色 (待下载 蓝 / 有链接 青绿 / 没找到 黄 / 重下 蓝带刷新图标); 弃置的片不另出角标, 只有影片自己的「已弃置」与「重新下载」按钮.

## 停止条件

见 [forum-download.md](forum-download.md): 设置 `forum.stop_min_quality` / `forum.stop_require_subtitle`, 论坛找到的链接与片库已有的视频都按它判断.

## 只读状态

论坛人机验证没过 (`needs_verify`) 时 `GET /forum/status` 的 `login.state` 即为 `needs_verify`, 下载列表页也据此显示提示; 常驻提示由别的批次负责.

## 想要与预先刮削

片库里每部片的「想要」按钮和「只看想要」筛选用的就是下载列表里进行中的请求 (来源 `wanted`); 已经拥有的不能标. 从 JavLibrary 差异里加进来的请求来源是 `javlibrary`.

加入时, 片库里还没有这个番号的资料就排一次不带视频的刮削 (`downloads/prescrape.py`, `no_organize`): 只有资料, 不写 NFO. 同番号已有资料或刮削在排队 / 运行时不重复排. 视频以后入库时按番号接着用这条资料.
