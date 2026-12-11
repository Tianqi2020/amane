# 第二层: 来源追溯 (lineage)

第二层是「项目处理的结果」: 一个库值来自哪个站、那个站当时被判成什么、用的哪一份快照、判定依据是什么. 第一层 (站点原始数据) 在 `metadata.raw` 的快照里, 第三层 (成果) 是写进 Emby 的 NFO 与图片; 三层的划分见项目的「数据三层」约定.

## 存储

独立 SQLite `lineage.db` (数据目录下, 与 `llm_rulings.db` 同类): 只追加, 不经 Alembic, 数据管理页归「受保护」, 会话级单连接 (`lineage.store.LineageStore`), 惰性建连. 主库只多一列 `metadata.lineage_judgment_id` (指向当前判定的指针).

| 表 | 一行是 | 主要列 |
|---|---|---|
| `identity_judgments` | 一部片的一次判定 (刮削 / 窄化 / 用户点选) | 文件时长与容差、文件证据结论 (`witness_*`)、主群 `main_sites`、`settled`、`review_id` |
| `identity_site_verdicts` | 一次判定里一个站的结论 (用户的「是旧 NFO / 网上那部」也记在这里, 不另加列) | `site_key`、`payload_sha256`、`verdict` (accepted / excluded / held / disputed / demoted / released / stale / failed)、`duration_relation`、`dimensions`、`basis`、`product_key` |
| `field_values` | 一次写库里一部片一个字段的一个值 (列表字段逐项一行, 按站的字典每站 / 每个地址一行) | `field`、`item_index`、`item_group`、`value`、`value_hash`、`origin` (site / manual / legacy_nfo / derived / unsourced)、`source_key`、`payload_sha256`、`steps`、`locked` |
| `field_disagreements` | 字段分歧清单 (只记录, 不改值) | `field`、`chosen_source`、`majority`、`values_by_site` |

**写入顺序**: 第一层 (raw 快照) → 第二层 (`LineageStore.record_judgment`, 一个事务) → 主库指针. 第二层写失败只记 error, 不挡刮削、不更新指针, 自检会把这部片列为「库值无来源记录」.

## 通用只追加底座

所有第二层的表 (含和谐词线程的 `unmask_decisions`) 都用 `amane.lineage.append_only` 建表和写入, 公共列由底座填: `created_at` / `superseded_at` / `superseded_by` / `code_version` / `source` / `decided_by` / `note`. 用法与列含义见该模块的 docstring. 取代规则: 带 `key` 追加时, 同键旧行的 `superseded_at` 置为现在, `superseded_by` 填新行 id (值变空时填 0); 一批行用 `append_rows`, 旧行指向这批里同键的第一行. 读取: `current_rows` (只含当前有效) / `history_rows` (含已被取代).

后续项 (本期不做): `unmask_decisions` 与 `unmask_records` 改用底座 helper 并迁进 `lineage.db`; `llm_rulings.db` 的 `rulings` 表原样搬进 `lineage.db` (补通用列 `source` / `reason`).

## 写库守卫与契约测试

`Metadata` 的值列只能在 `lineage.guard.lineage_write(origin)` 范围里被改 (仓库层写值的函数用 `@lineage_entry(origin)` 声明). 守卫监听 ORM 的 `before_insert` / `before_update` 和核心 `update(Metadata)` 语句: 范围里的改动在范围结束时写成 `field_values` 记录 (刮削自己写完整记录, 用 `manual_record=True`); 不在任何范围里的改动是违规, 测试里直接抛 `LineageViolation`, 运行时记 warning. `lineage.fields` 登记每个值列 (`RECORDED`) 或豁免理由 (`EXEMPT`), 契约测试枚举 `Metadata` 全部列与登记逐一核对: **新增值列没有登记, CI 就不过**.

## 来源追溯

- `POST /api/lineage/trace`: 条件可组合 (番号、字段、来源类别、来源站、来源站判定、与文件时长的关系、快照哈希、时间段、商品编号不一致、曾经受影响、锁定值来源有问题); `selfcheck` 为真时做自检.
- `POST /api/lineage/rescrape`: 对选中的片排刮削任务, `ScrapePayload.fresh_sites` 里的站不复用库里快照、强制重新请求, 其余站照常用缓存; 不落盘、不整理.
- `GET /api/lineage/movie/{metadata_id}`: 影片详情「字段来源」面板.
- 界面: 「来源追溯」页 (`/lineage`) 与影片详情的「字段来源」面板.
- 商品编号规则 (`lineage.product`): 从 DMM 一系的来源网址和图片网址里取 cid, 拆成「厂牌前缀数字 + 字母 + 数字 + 后缀」, 数字按整数比, 前缀数字或后缀不同算不同商品.

**自检** (`lineage.trace.selfcheck`): 列出没有判定记录 / 指针不是当前判定 / 某字段库里有值却没有来源记录 / 记录里的值与库里对不上 / 值来自被排除、定不下、存疑的站 / 找不到来源的值.

## 缓存与可疑站

快照带 `_identity` 标记 (`excluded` / `held` / `disputed` / `demoted` 的缓存模式都重新请求; 只有 `released` 的复用). 被排除、定不下、存疑的站提供的任何东西 (图片、预告片、评分、外部 ID、链接、剧照) 都不能进库值; 降级的站只在没有别的站有值时才作最后的来源.
