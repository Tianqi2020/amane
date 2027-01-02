"""(fork) 分类规则变更的登记数据 (``lineage/rule_changes.py::RULE_CHANGES`` 展开这里的行); 影片的登记在 ``rule_changes_movie.py``.

分类 (系列 / 片商 / 厂牌 / 标签 / 导演) 的取名、合并、收敛规则变了, 库里存量要重跑对应的**不调模型**的任务才会落到旧数据上
(12-21 审计 P2: 影片有登记 + 启动自动重算, 分类没有, 全靠人记得手动跑). 登记一行 = 一次规则变更 + 要重跑哪些「方案」:

- ``dedup``: ``FACET_DEDUP`` 系列 / 片商 / 厂牌 / 标签 ``deterministic_only``, 导演 / 演员 ``auto_only_key``;
- ``names_sync``: ``FACET_NAMES_SYNC`` (片商 / 厂牌显示名映射);
- ``genre``: ``GENRE_CANONICALIZE`` ``use_llm=False`` (标签收敛);
- ``series_reclassify``: ``SERIES_REFRESH`` ``reclassify`` ``use_llm=False`` (系列清单作品种类, 不联网刷新清单).

方案为空 = 「已核对, 不重跑」(历史规则: 第二轮审计在副本上把这些任务全套重跑, 零差异). 开发版启动时 (影片重算不在跑时) 对还没记录的、有方案的登记
排一组任务, 全部做完才记已重跑 (``handlers/facet_rule_rerun.py``, 复用 ``rule_reruns``).

**改了下面 ``FACET_RULE_PATHS`` 里的文件就要在 ``FACET_RULES`` 末尾登记一行**, 确实不改变已有分类取值的在 PR 正文写 ``rule-change(facet): none <理由>``
(CI 由 ``scripts/check_rule_registration.py`` 检查). 一个文件只归一张表 (按它影响谁): 放进两张的, 改一处就要两边登记、全库影片白重算一遍;
真两边都影响的写进 ``SHARED_RULE_PATHS`` 并说明理由. 标签收敛的规则 (``handlers/genre_canon.py`` / ``parsing/genre_canon.py``) 是刮削管线的一步,
改了影片标签就变, 归影片表; 只有旧 NFO、没有网上快照的片离线重算算不了, 要一并跟上时在这里另登记一行 ``genre`` 方案. 只放纯数据、只用标准库: CI 脚本不装依赖, 直接执行本文件取路径.
"""

from __future__ import annotations

FACET_RULE_PATHS: tuple[str, ...] = (
    "src/amane/handlers/facet_dedup.py",
    "src/amane/handlers/facet_names_sync.py",
    "src/amane/handlers/series_classify.py",
    "src/amane/handlers/series_mask_naming.py",
    "src/amane/handlers/series_official_names.py",
    "src/amane/db/repos/series_official_names.py",
    "src/amane/crawlers/series_kinds.py",
    "src/amane/db/facet_names.py",
    "src/amane/db/facet_rules.py",
    "src/amane/db/repos/facet_names.py",
    "src/amane/db/repos/genres.py",
    "src/amane/utils/name_key.py",
    "src/amane/utils/name_variant_key.py",
    "src/amane/utils/name_variants.py",
    "src/amane/utils/series_name_check.py",
)
"""影响分类取名 / 合并 / 收敛的规则所在 (前缀匹配)."""

FACET_RULE_EXCLUDES: tuple[str, ...] = ()

SHARED_RULE_PATHS: dict[str, str] = {
    "src/amane/crawlers/series_kinds.py": "主要定系列清单作品的种类; 其中合集关键词与长片门槛也被 aggregate/special_edition.py 用来认影片是不是合集版次",
}
"""同时在影片表与这张表里的文件 → 为什么两边都影响 (``tests/lineage/test_rule_paths.py`` 核对没有多也没有少)."""

PLANS: tuple[str, ...] = ("dedup", "names_sync", "genre", "series_reclassify")

# 编号, 生效时刻 (UTC), 合入提交, 标题, 要重跑的方案. 按生效时刻排, 新登记加在末尾; 编号全表唯一 (与影片、演员登记共用一个编号空间).
# fmt: off
FACET_RULES: tuple[tuple[str, str, str, str, tuple[str, ...]], ...] = (
    ("F1212-names-order", "2026-12-12T00:00:00Z", "", "片商英文优先、厂牌顺序 (A-23 / A-24)", ()),
    ("F1216-custom-marker", "2026-12-16T00:00:00Z", "", "系列名去「(自定义)」标记", ()),
    ("F1217-mask-merge", "2026-12-17T00:00:00Z", "", "同 DMM 系列编号下打码与完整写法自动合并", ()),
    ("F1221-series-kind-v4", "2026-12-21T00:00:00Z", "", "系列作品种类规则版本升到 4", ()),
    ("PR350", "2026-12-21T09:00:00Z", "", "批量刮削后自动排系列 / 片商 / 厂牌 / 标签的确定性查重", ("dedup",)),
    ("PR367-facet", "2026-12-22T12:00:00Z", "", "第二轮审计修复: 系列只认官方, 重算采用后同样自动查重", ("dedup",)),
    ("F1223-official-names", "2026-12-23T23:00:00Z", "", "只有片商官网叫法的系列, 按库里别的片两边都有的对照并进 DMM 叫法的系列; 作品清单大半相同的两个系列进待审", ("dedup",)),
    ("F1224-series-kind-v5", "2026-12-24T00:00:00Z", "", "系列清单: 换番号再发 / 租赁蓝光换番号只留一条正片, 补认 BEST8時間 一类合集; 清单按官方资料库更新片长、发售日、演员并另存官方发售日", ("series_reclassify",)),
    ("F1224-genre-table-first", "2026-12-24T00:30:00Z", "", "类别表 / 种子有结论的标签以它为准, 手改译名与脚本写进的手工映射不再盖过它", ("genre",)),
    ("F1224-ambiguous-latin", "2026-12-24T00:40:00Z", "", "拉丁写法对应不止一个牌子的名字级规则只按牌子编号套用; 联动作品结论记依据、变了重判", ("names_sync",)),
    ("PR-recheck-backend-facet", "2026-12-25T00:00:00Z", "", "驳回过的一对拆开再提; 只靠简体转换才相同的不同日文汉字不自动合并 (只影响以后的查重, 不重跑)", ()),
    ("PR425-official-ids", "2026-12-25T20:27:39Z", "", "导演、厂牌的待审按官方资料库编号与作品定 (两个编号各有作品 = 两个; 另一边有条目但 0 部 = 写法变体, 查不到条目的留给人)", ("dedup",)),
    ("PR429-facet", "2026-12-26T03:00:00Z", "", "只有按词组转简体才相同的名字 (仲介 / 中介) 不自动合并、刮削写入也不归并 (只影响以后, 不重跑)", ()),
    ("F1226-bonus-disc", "2026-12-26T05:44:00Z", "", "系列清单: 附赠总集编碟的两碟装不再因赠品写法判成合集", ("series_reclassify",)),
    ("F1226-all-new", "2026-12-26T11:00:00Z", "", "系列清单: 写明全部新拍撮り下ろし的不再因「N枚組」判成合集", ("series_reclassify",)),
    ("F1226-series-kinds-ja", "2026-12-26T14:00:00Z", "", "系列清单: 补认日文合集写法 (卷号精选、N時間、超长成套收录); 同一字母段只凭片长的不再定为重发", ("series_reclassify",)),
    ("Q297-series-edition-dates", "2026-12-29T01:30:00Z", "", "系列清单: 正片与 DOD / BOD / AI 等版本作品的官方发售日分开取, 算不出的旧值清掉", ("series_reclassify",)),
    ("part7a-series", "2026-12-31T12:00:00Z", "", "系列名里的制表横线不算区别; 版本条目的片长不取原片、按本编号的 DMM 页改; DMM 页的片商盖过 r18dev 牌子编号", ("dedup", "names_sync", "series_reclassify")),
    ("b0102-series-kind-v6", "2027-01-01T12:00:00Z", "", "系列作品种类规则版本升到 6: 按旧版本问过大模型的作品下次分类时重问", ("series_reclassify",)),
    ("Q604-series-part-marks", "2027-01-02T01:30:00Z", "", "系列清单: 标题里【前編】【後編】这类分部标记保留, 上下篇不再判成同名重发", ("series_reclassify",)),
    ("b0102-names-sync", "2027-01-02T03:00:00Z", "", "片商名同步: DMM 页的片商盖过 r18dev 牌子编号, 存量重跑一次 (Q533)", ("names_sync",)),
    ("Q476-rental-dash", "2027-01-02T07:30:00Z", "", "系列清单: 租赁版番号只差短横线位置的归到正片 (Q476), 已有系列重排一次", ("series_reclassify",)),
    ("b0102-series-kind-v7", "2027-01-02T07:31:00Z", "", "系列作品种类规则版本升到 7 (Q604 分部标记改了判定): 按旧版本问过大模型的作品下次分类时重问", ("series_reclassify",)),
)
# fmt: on
