"""库值列与第二层记录的对应表.

``Metadata`` 的每一列要么在这里登记为「会被第二层记录」(``RECORDED``), 要么登记为豁免并写明理由 (``EXEMPT``). 契约测试
(``tests/lineage/test_contract.py``) 枚举 ``Metadata`` 的全部列, 与这里的登记逐一核对: **新增一个值列而没有在这里登记, CI 就不过**,
于是不可能出现悄悄绕过来源记录的新字段.
"""

from __future__ import annotations

# 标量: 值 (JSON) 一行, ``item_index`` 为 0.
SCALAR_FIELDS: tuple[str, ...] = (
    "title",
    "plot",
    "studio",
    "publisher",
    "series",
    "release",
    "release_physical",
    "release_digital",
    "runtime",
)
# 名单 / 地址列表: 逐项一行 (``item_index`` 为序号).
LIST_FIELDS: tuple[str, ...] = (
    "actors",
    "directors",
    "tags",
    "poster_urls",
    "thumb_urls",
    "trailer_urls",
)
# 按站存放的字典: 每个站 (或每个站的每个地址) 一行, ``item_group`` 为站名.
GROUPED_FIELDS: tuple[str, ...] = ("extrafanart_urls", "scores", "external_ids", "source_urls")
# 由别的值推出的字段: ``derived_from`` 记它由哪些行算出.
DERIVED_FIELDS: tuple[str, ...] = ("rating",)

RECORDED: frozenset[str] = frozenset({*SCALAR_FIELDS, *LIST_FIELDS, *GROUPED_FIELDS, *DERIVED_FIELDS})

EXEMPT: dict[str, str] = {
    "id": "主键",
    "number": "身份键, 不是取自来源的值",
    "variant": "身份键",
    "content_type": "条目创建时由番号判定, 不随刮削变化",
    "user_rating": "用户本人的打分, 不是来源取值 (经 PATCH 写入, 不走刮削)",
    "field_sources": "第二层的摘要 (兼容合并界面与取值顺序), 本身不是取值",
    "raw": "第一层的缓存 (来源快照), 不是库值",
    "lineage_judgment_id": "第二层的指针",
    "locked_fields": "用户的锁定状态, 记在 field_values.locked",
    "user_locked_fields": "锁定状态的附注 (哪些锁是用户加的), 不是取值",
    "discarded_at": "弃置标记",
    "discard": "弃置记录",
    "created_at": "时间戳",
    "updated_at": "时间戳",
}

ACCESS_SKIP_BASES = ("circuit_open", "account_suspended", "budget_exhausted")
"""没发请求是因为站点访问被拦下的几种依据 (登录失效熔断 / 账号被停用 / 请求预算用完): 补抓清单把它们列为 ``circuit_skipped``.
按需站没触发 (``on_demand_not_triggered``) 也记 ``skipped`` 但不是问题, 不在其内."""

COVERAGE: dict[str, str] = {**dict.fromkeys(RECORDED, "recorded"), **{k: f"exempt: {v}" for k, v in EXEMPT.items()}}
