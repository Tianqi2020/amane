"""(fork) 分类规则变更的登记数据 (``lineage/rule_changes.py::RULE_CHANGES`` 展开这里的行); 影片的登记在 ``rule_changes_movie.py``.

分类 (系列 / 片商 / 厂牌 / 标签 / 导演) 的取名、合并、收敛规则变了, 库里存量要重跑对应的**不调模型**的任务才会落到旧数据上
(12-21 审计 P2: 影片有登记 + 启动自动重算, 分类没有, 全靠人记得手动跑). 登记一行 = 一次规则变更 + 要重跑哪些「方案」:

- ``dedup``: ``FACET_DEDUP`` 系列 / 片商 / 厂牌 / 标签 ``deterministic_only``, 导演 / 演员 ``auto_only_key``;
- ``names_sync``: ``FACET_NAMES_SYNC`` (片商 / 厂牌显示名映射);
- ``genre``: ``GENRE_CANONICALIZE`` ``use_llm=False`` (标签收敛);
- ``series_reclassify``: ``SERIES_REFRESH`` ``reclassify`` ``use_llm=False`` (系列清单作品种类, 不联网刷新清单).

方案为空 = 「已核对, 不重跑」(历史规则: 第二轮审计在副本上把这些任务全套重跑, 零差异). 开发版启动时 (影片重算不在跑时) 对还没记录的、有方案的登记
排一组任务, 全部做完才记已重跑 (``handlers/facet_rule_rerun.py``, 复用 ``rule_reruns``).

**改了下面 ``FACET_RULE_PATHS`` 里的文件就要在 ``FACET_RULES`` 末尾登记一行**, 确实不改变已有分类取值的在 PR 正文写 ``rule-change: none <理由>``
(CI 由 ``scripts/check_rule_registration.py`` 检查). 只放纯数据、只用标准库: CI 脚本不装依赖, 直接执行本文件取路径.
"""

from __future__ import annotations

FACET_RULE_PATHS: tuple[str, ...] = (
    "src/amane/handlers/facet_dedup.py",
    "src/amane/handlers/facet_names_sync.py",
    "src/amane/handlers/genre_canon.py",
    "src/amane/handlers/series_classify.py",
    "src/amane/handlers/series_mask_naming.py",
    "src/amane/crawlers/series_kinds.py",
    "src/amane/db/facet_names.py",
    "src/amane/db/facet_rules.py",
    "src/amane/db/repos/facet_names.py",
    "src/amane/db/repos/genres.py",
    "src/amane/parsing/genre_canon.py",
    "src/amane/utils/name_key.py",
    "src/amane/utils/name_variant_key.py",
    "src/amane/utils/name_variants.py",
    "src/amane/utils/series_name_check.py",
)
"""影响分类取名 / 合并 / 收敛的规则所在 (前缀匹配)."""

FACET_RULE_EXCLUDES: tuple[str, ...] = ()

PLANS: tuple[str, ...] = ("dedup", "names_sync", "genre", "series_reclassify")

# 编号, 生效时刻 (UTC), 合入提交, 标题, 要重跑的方案. 按生效时刻排, 新登记加在末尾; 编号全表唯一 (与影片、演员登记共用一个编号空间).
# fmt: off
FACET_RULES: tuple[tuple[str, str, str, str, tuple[str, ...]], ...] = (
    ("F1212-names-order", "2026-12-12T00:00:00Z", "", "片商英文优先、厂牌顺序 (A-23 / A-24)", ()),
    ("F1216-custom-marker", "2026-12-16T00:00:00Z", "", "系列名去「(自定义)」标记", ()),
    ("F1217-mask-merge", "2026-12-17T00:00:00Z", "", "同 DMM 系列编号下打码与完整写法自动合并", ()),
    ("F1221-series-kind-v4", "2026-12-21T00:00:00Z", "", "系列作品种类规则版本升到 4", ()),
    ("PR350", "2026-12-21T09:00:00Z", "", "批量刮削后自动排系列 / 片商 / 厂牌 / 标签的确定性查重", ("dedup",)),
    ("AUDIT2-facet", "2026-12-22T02:00:00Z", "", "第二轮审计修复: 系列只认官方, 重算采用后同样自动查重", ("dedup",)),
)
# fmt: on
