"""(fork) 按需站 (``SiteConfig.on_demand``, 如 javdb) 的请求闸门: 纯函数, 不读配置与数据库.

按需站被第三段触发 (``rescue.RescueTrigger``) 后, 原先只要它能补的字段里有任何一个为空 (如导演) 就会请求; 但触发原因
(缺简介) 它补不了时, 请求只是白耗限速与请求预算. 这里按「触发原因对应的字段」再收窄一次: 触发原因对应的字段它一个都补不了
(不在允许集合里, 或已有值), 就不请求 (``TRIGGER_UNFILLABLE``).

接入点: ``engine._collect_rescue`` 按需站逐站判断处标 ``(fork)``. 身份存疑 / 旧快照复查不看这里 (它们不靠补字段).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..enums import MetadataField
from .rescue import RescueTrigger

if TYPE_CHECKING:
    from collections.abc import Collection

TRIGGER_UNFILLABLE = "trigger_unfillable"
"""报告 ``reason``: 按需站被触发, 但触发原因对应的字段它补不了 (或已有值), 没请求."""

TRIGGER_FIELDS: dict[RescueTrigger, frozenset[MetadataField]] = {
    RescueTrigger.NO_PLOT: frozenset({MetadataField.PLOT}),
    RescueTrigger.NO_POSTER: frozenset({MetadataField.POSTER_URLS}),
    RescueTrigger.NO_THUMB: frozenset({MetadataField.THUMB_URLS}),
    RescueTrigger.NO_EXTRAFANART: frozenset({MetadataField.EXTRAFANART}),
    RescueTrigger.NO_ACTORS: frozenset({MetadataField.ACTORS}),
}
"""触发原因 → 它想要补的字段 (``rescue.missing_fields`` 的逆)."""

PRIMARY_MISSING_FIELDS = frozenset(
    {MetadataField.TITLE, MetadataField.RELEASE, MetadataField.RUNTIME, MetadataField.STUDIO}
)
"""权威来源没有结果时, 值得请按需站补的基础字段."""


def fillable_trigger_fields(
    reasons: Collection[RescueTrigger],
    allowed: Collection[MetadataField],
    empty: Collection[MetadataField],
) -> frozenset[MetadataField]:
    """触发原因想要补的字段里, 这个站允许补 (``allowed``) 且当前确实为空 (``empty``) 的; 空表示请求也补不了触发原因要的东西.

    只看 ``TRIGGER_FIELDS`` 与 ``PRIMARY_MISSING_FIELDS``: 身份存疑 / 共演缺口 / 旧快照复查不对应字段.
    """
    want: set[MetadataField] = set()
    for reason in reasons:
        want |= TRIGGER_FIELDS.get(reason, frozenset())
        if reason is RescueTrigger.PRIMARY_MISSING:
            want |= PRIMARY_MISSING_FIELDS
    return frozenset(want & set(allowed) & set(empty))
