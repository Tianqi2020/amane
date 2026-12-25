# 冲突审核「重审」(fork)

按现行规则把已有待审行重新判一遍. 每个审核 tab 的待审视图有「重审」按钮: 先 `dry_run` 预估 (自动处理 / 撤回 / 改写理由 / 保持 / 需重刮 / 需大模型各多少, 每种带样例), 用户在确认框里确认后才执行.

## 原则

- 只用库里已有的数据: 不联网、不调大模型、不碰整理 (整理只由用户本人发起). 重审绝不产生 `ORGANIZE` 任务, 默认也不产生 `NFO_FIELD_SYNC` (分类重名自动合并后同步 NFO 要在确认框里勾选).
- 自动处理只做「现行规则本来就会自动做」且可撤销的事; 撤回不删行 (只改状态并留原因); 判不了的 (需重刮 / 需大模型) 只计数, 重刮由确认框里勾选后排带缓存的重刮 (不整理).
- 判定 (`judge`) 只读; 落库逐行在写锁内核对行版本 (`snapshot`), 与审核行改动同一事务写 `review_rejudge_log` (前后列值), 之后行被改动过则跳过 / 撤销时 409.
- 执行要 `confirm` 加预估 `token` (`<行摘要>.<组>=<判定摘要>;...`): 路由只核对待审行摘要 (行 id + 行版本, 不整批重判, 409 = 预估后行又变了); 判定只在任务里做, 按组 (普通类别一组, 落盘前确认每个子类别一组) 落库前现判, 与预估时该组的判定摘要不同 (含前面几组写库带来的变化) 就整组跳过计入「跳过」, 普通类别整体作废 (`stale`).
- 旧 NFO 不是可靠来源 (用户 12-15): 重审任何类别都不把 `local_nfo` 当证据. 共演: 名单来源是旧 NFO 时不能判「已在名单 / 与名单里的人同一个」, 一律保持, 理由「只有旧 NFO 名单, 不作依据」. NFO 字段比的是旧 NFO 与网上两边是否一致, 不是拿 NFO 当真源; 视频身份 (是不是这部片) 不看旧 NFO (12-19), 只看站与站之间的核对加文件片长; 没有「旧 NFO 有就自动处理」的判定.
- 撤销: 单条 `POST /reviews/rejudge-log/{id}/undo`; 整批 `POST /reviews/rejudge-log/undo?task_id=` 从新到旧撤销 (行之后又被改过的跳过并列出). 撤销自动合并: 合并还原、审核行回到待审 (不是「已撤销」)、同一次合并连带撤回的日志、本条日志盖章同一个写事务. 演员简介译文 (`actor_overview_translations`) 进合并存档, 撤销时一并建回.
- 范围: `ids` (审核行) 或 `metadata_ids` (影片页 / 落盘前确认选中的影片); 没有影片列的类别 (分类重名、演员字段) 不在影片范围内.

## 代码

- `reviews/rejudge/`: `protocol.py`(协议与结果枚举)、`service.py`(预估 / 执行 / 重刮后继)、`registry.py`(类别 -> 重审器)、各类别重审器.
- `db/review_rejudge_models.py`、`db/repos/review_rejudge.py`: 日志表与按列撤销 (`undo_rejudge_columns`)、改了影片取值的 NFO 字段撤销 (`undo_nfo_value_rejudge`).
- `handlers/review_rejudge.py`(任务)、`api/routes/review_rejudge.py`(`POST /reviews/{kind}/rejudge`、`GET /reviews/rejudge-log`、`POST /reviews/rejudge-log/{id}/undo`).
- 前端 `web/src/components/reviews/rejudge-*.tsx`、`use-rejudge.ts`; i18n 在 `nfoReviews.rejudge.*`.

## 各类别判定

| 类别 | 判定 (离线) |
|---|---|
| 分类重名 | 页面快照 + 演员库 + 影片关联重算佐证, 命中与生成待审时同一个函数 (`StageNameUpdater.page_entity_ids` / `link_is_sound`); 两个方向都算, 任一方采信且命中就按那一方判. 只靠多人共用的别名 (按比对键对应 >=2 个演员, 展示名除外) 又没有全名互列 / 佐证作品 -> 撤回 (生成侧同样不再提); (fork) 只靠单独一个名连上、或两个以上独立站点组已把两人分开的, 不论哪个来源提的都撤回, 提待审的各处先问同一个函数 (`StageNameUpdater.settled_names`, 判据见 `aggregate/actor_pair_settle.py`), 官方出演者栏把一方署成另一方的除外; 佐证够了 -> 自动合并 (标准名按现行规则: 页面现名与展示名写法不同时用现名; 可撤销); 双方都未被采信 -> 保持交人工; 名字没了 / 用户判过不是同一个 -> 撤回; 无快照 -> 需重刮. 站点 id 一致作连接依据暂未做. `cast_name` 来源只撤回不合并 (`_judge_cast_name`) |
| 视频身份 | 片长只读复刻判定, 相符 -> 撤回, 数字变了 -> 改写; NFO 部分用现演员库重算差别 (别名放行 -> 自动), 站级差别 / 老记录 -> 需重刮, 仍要裁决 -> 需大模型 |
| NFO 字段 | `plan_rule_pass` / `finish_rule_pass` (与「重试」共用): 规则能定的自动 (改了影片取值的记旧值, 可还原), 要问大模型的只计数, 用户锁着的不动; 取值要翻译的计需大模型 |
| 共演补充 | 已在名单 / 与名单里的人同一个 (名单来自网上来源) / 判男 -> 撤回; 名单只来自旧 NFO、人数核对或可能是改名转出的 -> 保持; 现行规则会补入 -> 需重刮; 原因码变了 -> 改写 |
| 打码还原 | 词表版本变了 -> 需重刮, 否则保持 (不写 `unmask_records`) |
| 封面 | 阈值、保留已有图片、主选网址变化、横竖同类才比; 主选是竖图而候选里有横图时按整部片调主选并结案 |
| 系列文件夹 / 重复影片 | 现在已一致 / 对方文件已不在或换条目 -> 撤回 (`SOURCE_CHANGED`), 不走会排整理的重新检查 |
| 演员字段 | 给出候选 / 疑似站点的快照已不在演员资料里 -> 撤回 (`rejudge_withdrawn`), 其余保持 |
| 落盘前确认 | 依次组合调用上面各类 (只清待审行, 不写放行记录、不重排整理) |

## 补充 (fork, PR225 小问题)

- 预估先在请求里算; 超过 `ASYNC_PREVIEW_SECONDS` (2 秒, 含冻结范围存库) 还没完, 建一条直接是 `RUNNING` 的 `dry_run` `REVIEW_REJUDGE` 任务行, 接口返回 `preview_task_id`, 同一个计算接着跑、算完写回这行 (`api/support/inline_task.py`), 前端轮询任务结果里的 `preview`. 已判的不重来; 不占 worker 工作位, 与全库重算等互斥类型无关. 相同请求在算完前并入同一个任务.
  - 取消: 行标失败后不会被改回; 计算本身跑完即丢弃. 重启 / 关闭: 计算取消, 残留行由中断清扫标失败, 用户重新点预估. 在任务页重试则按普通排队任务由处理器重算.
- NFO 类重审结果带日志编号 `log_ids` (撤销按它找); 撤销接口 `undo` 已有, 结果面板里的「撤销本次重审」按钮留待界面第 6 批.
- 演员改名阶段遇共用别名挡掉的对, 记 debug 日志并计入 `ActorScrapeResult.shared_alias_skipped`.
- 组合重审里后面的类别若与预估不同整组跳过, `ReviewRejudgeResult.skipped_groups` 列出, 界面提示需重新预估.
- 封面主选调整 (`rejudge/image.py::plan_cover_lift`): 按整部片判 (这部片所有待审行必须都能因此结案, 否则谁也不动), 封面字段锁着、新主选与同类候选 / 本地图对不上 (距离用资源缓存里的文件算, 本地图读库目录下的文件; 缓存没有就不动) 都不调; 调整与审核行结案同一写事务, 日志 `follow_ups` 的 `image_cover_order` 记前后顺序, 改动走 `lineage_write("cover_rejudge")` 进第二层; 撤销 (`undo_image_cover_order`) 连顺序一起还原, 按片整组撤用 `POST /reviews/rejudge-log/undo-image-film`. 不重挑海报 (海报按封面裁切的规则另算).
- 图片待审按影片合卡: `GET /reviews/images/groups` 按片分页 (一部片的问题与候选合成一张卡), `POST /reviews/images/groups/{metadata_id}/resolve` 一次选择把这部片全部待审行结案 (选图沿用 `finish_image_review` 的同片结案); 单行接口保留给脚本.
- 图片待审的「本地已有」图: 浏览器打不开服务器本地 / UNC 路径, 改由 `GET /reviews/images/{id}/local` 只读返回. 路径取自库里存的审核行 (不收请求给的路径), 按真实路径 (`resolve`) 必须落在某个库根目录下, 按内容判定为图片, 否则 403 / 415 / 404.
