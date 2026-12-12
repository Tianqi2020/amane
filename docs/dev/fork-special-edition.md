# 特典版 (Q157)

同一番号下, 厂商常发行内容不同的商品: 追加特典影像的特典版 (cid 后缀 `v` / `ex` / `sp` 等, 或另起番号)、分割成两部的版本、重制版, 以及内容相同只是包装不同的版本. 刮削按文件实际片长选与之吻合的商品, 并在结果里留下版次记录; 本文记录跨模块的契约与对上游文件的改动, 字段与签名去源码.

## 分类按数据, 不按后缀表

`crawlers/editions.py::classify` 给一个商品定版次 (`EditionKind`), 判据依次为:

1. 同号、无后缀的是普通版.
2. 标题带特典标记 (`special_marker`) 是特典版; 标题带「リマスター」是重制版.
3. 与同一柜台 (配信 / 通販) 的普通版比片长: 长出 `max(3 分, 3%)` 是特典版, 短出同样量是分割版, 差在容差内是包装版 (内容相同).
4. 没有可比片长时, `v` / `ex` / `sp` 后缀按特典版候选, 其余按包装版.

同一个后缀可以是两种东西 (`sp`: FSDSS-887-SP 比普通版长 50 分、标题不同, 是特典版; GAS-519SP 与普通版等长, 是包装版), 所以后缀只在没有数据时兜底. 另号 (B 类, 如 CAWB-077 / 078: 同片商、发行日相近、标题前缀相同、一方带特典标记) 在 r18dev 镜像里按这四条找 (`r18dev/edition_rows.py`).

## 谁选商品

- **r18dev** (`R18Repository.get_detail(file_duration=...)`): 主行片长与文件对不上时, 在同号全部商品里按 `pick_by_duration` 重选; 有吻合的普通版就用它 (配信优先), 否则在特典版 / 分割版里选吻合且最接近的. 并列时只有同一版次才选 (`sp` 与 `sptk` 取短的), `v` 与 `ex` 并列不选. 结果的 `edition` 是版次记录 (`EditionRef`), `edition_candidates` 是镜像里内容不同的其它商品.
- **DMM** (`DmmCrawler`): 先在搜索结果里找同号不同后缀的商品页 (`_edition_by_duration`, 取自 `fix/q157-special-edition`); 找不到 (商品已下架, 如 SDDE-733) 再按镜像给出的特典版 cid、没有镜像时按选定页的 cid 加 `v` / `ex` / `sp` 推导 (`_edition_for_file`, 至多 3 页), 片长吻合才采用. 选定的页面本身就是特典版时补上版次记录.
- 其它来源不带版次: 它们的片长与普通版相同, 不会被选为标题 / 片长的取值来源.

## 版次记录的去向

| 去向 | 内容 |
|---|---|
| 第一层来源快照 (`metadata.raw[site]`) | `edition` (`EditionRef`: 版次、商品编号、dvd_id、片长、判定依据) 与 `edition_candidates`; 首次重刮时快照多出这两个键, 哈希随之变一次 |
| 标签 | 标题或片长的取值来源选中特典版商品时, 聚合结果加「特典版」(`aggregate/special_edition.py`); 标签在 `data/genre_seed.json` 登记为固定类别 (`keep`), 类别收敛原样保留 |
| 第二层 (`identity_site_verdicts.edition`) | 一站的版次记录 (JSON); 该列在打开 `lineage.db` 时幂等追加 (`store._ensure_appended_columns`), 旧库只加一列. `product_key` 仍是商品键 (`1:sdde:733:v`) |
| 第二层 (`field_values.origin = file`) | 找不到商品时的片长, 见下 |
| 查重 | NFO 带「特典版」标签的文件是单独的内容版次, 与同号普通版互不算重复 (`organize/duplicates.py`); 流出 / 破解 / 无码的版本与水印不受影响 |

## 找不到商品的特典版

文件比标称片长长 (超出容差), 且没有来源给出片长吻合的特典版商品时, 看有没有特典版证据 (`aggregate/special_edition.py::unfound_special_edition`): 文件名里的特典标记, 旧 NFO 的标题带特典标记或其商品编号带 `v` / `ex` / `sp` 后缀, 镜像里确有这部片的特典版商品 (`edition_candidates`). 有证据时刮削处理器把片长写成文件实测分钟数, `field_sources.runtime` 记 `file_measured`, 第二层来源记 `file`; 因为标称与实际一致, 不再进「片长不符」待审, 并记一条警告. 只是更长、没有证据的照旧进待审. 这种情形不加「特典版」标签 (没有商品可指).

## 对上游文件的改动

合并上游时留意这几处 (其余是新增文件):

| 文件 | 改动 |
|---|---|
| `crawlers/models.py` | `MediaMetadata` 加 `edition`、`edition_candidates` |
| `crawlers/r18dev/{models,mapper,repository}.py`、`crawlers/sites/r18dev.py` | `get_detail` 加 `file_duration` 参数与重选; 详情带出两个字段 |
| `crawlers/sites/dmm.py` | `fetch` 末尾按文件片长找特典版; `_edition_by_duration`、`_edition_for_file` 及其辅助 |
| `aggregate/engine.py` | `aggregate()` 里 `_sanitize_aggregated_lists` 之前调 `apply_special_edition_tag` |
| `handlers/scrape.py` | `apply_witness_fallback` 之后调 `_apply_unfound_special_edition` |
| `lineage/{store,recorder}.py` | 逐站结论追加 `edition` 列; `_origin_of` 认 `file_measured` |
| `organize/duplicates.py` | `FileVersion.special_edition`; `are_duplicates` 先比它 |
| `data/genre_seed.json` | 加「特典版」一行 (种子条数测试同步 +1) |
| `web/src/components/metadata/lineage-labels.ts`、两份 `lineage.json` | 来源 `file` 的文案 |

## 已知边界

- 镜像里没有任何普通商品行的番号 (如 STARS-859), `get_detail` 找不到主行, 不重选.
- 短于普通版超出容差一律按分割版看待, 不再要求短于一半; 分割版只在文件片长吻合时才被选中.
- `ex` 类商品常只多 10 分钟左右, 在默认容差内时按「普通版吻合就不换」处理.
