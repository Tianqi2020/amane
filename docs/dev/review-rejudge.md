# 冲突审核「重审」(fork)

按现行规则把已有待审行重新判一遍. 每个审核 tab 的待审视图有「重审」按钮: 先 `dry_run` 预估 (自动处理 / 撤回 / 改写理由 / 保持 / 需重刮 / 需大模型各多少, 每种带样例), 用户在确认框里确认后才执行.

## 原则

- 只用库里已有的数据: 不联网、不调大模型、不碰整理 (整理只由用户本人发起). 重审绝不产生 `ORGANIZE` 任务, 默认也不产生 `NFO_FIELD_SYNC` (分类重名自动合并后同步 NFO 要在确认框里勾选).
- 自动处理只做「现行规则本来就会自动做」且可撤销的事; 撤回不删行 (只改状态并留原因); 判不了的 (需重刮 / 需大模型) 只计数, 重刮由确认框里勾选后排带缓存的重刮 (不整理).
- 判定 (`judge`) 只读; 落库逐行在写锁内核对行版本 (`snapshot`), 与审核行改动同一事务写 `review_rejudge_log` (前后列值), 之后行被改动过则跳过 / 撤销时 409.
- 执行要 `confirm` 加预估 `token`: 路由与任务处理器各重算一次, 与预估不一致整体作废 (409 / `stale`), 不写任何东西.

## 代码

- `reviews/rejudge/`: `protocol.py`(协议与结果枚举)、`service.py`(预估 / 执行 / 重刮后继)、`registry.py`(类别 -> 重审器)、各类别重审器.
- `db/review_rejudge_models.py`、`db/repos/review_rejudge.py`: 日志表与按列撤销 (`undo_rejudge_columns`)、改了影片取值的 NFO 字段撤销 (`undo_nfo_value_rejudge`).
- `handlers/review_rejudge.py`(任务)、`api/routes/review_rejudge.py`(`POST /reviews/{kind}/rejudge`、`GET /reviews/rejudge-log`、`POST /reviews/rejudge-log/{id}/undo`).
- 前端 `web/src/components/reviews/rejudge-*.tsx`、`use-rejudge.ts`; i18n 在 `nfoReviews.rejudge.*`.

## 各类别判定

| 类别 | 判定 (离线) |
|---|---|
| 分类重名 | 页面快照 + 演员库 + 影片关联重算佐证: 够了 -> 自动合并 (可撤销合并); 名字没了 / 用户判过不是同一个 -> 撤回; 无快照 -> 需重刮 |
| 视频身份 | 片长只读复刻判定, 相符 -> 撤回, 数字变了 -> 改写; NFO 部分用现演员库重算差别 (别名放行 -> 自动), 站级差别 / 老记录 -> 需重刮, 仍要裁决 -> 需大模型 |
| NFO 字段 | `plan_rule_pass` / `finish_rule_pass` (与「重试」共用): 规则能定的自动 (改了影片取值的记旧值, 可还原), 要问大模型的只计数, 用户锁着的不动; 取值要翻译的计需大模型 |
| 共演补充 | 已在名单 / 判男 -> 撤回; 现行规则会补入 -> 需重刮; 原因码变了 -> 改写 |
| 打码还原 | 词表版本变了 -> 需重刮, 否则保持 (不写 `unmask_records`) |
| 封面 | 阈值、保留已有图片、主选网址变化 |
| 系列文件夹 / 重复影片 | 现在已一致 / 对方文件已不在或换条目 -> 撤回 (`SOURCE_CHANGED`), 不走会排整理的重新检查 |
| 演员字段 | 给出候选 / 疑似站点的快照已不在演员资料里 -> 撤回 (`rejudge_withdrawn`), 其余保持 |
| 落盘前确认 | 依次组合调用上面各类 (只清待审行, 不写放行记录、不重排整理) |
