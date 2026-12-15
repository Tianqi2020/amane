"""(fork) 按需站 (``SiteConfig.on_demand``, 如 javdb) 的请求闸门: 纯函数, 不读配置与数据库.

按需站被第三段触发 (``rescue.RescueTrigger``) 后, 原先只要它能补的字段里有任何一个为空 (如导演) 就会请求; 但触发原因
(缺简介) 它补不了时, 请求只是白耗限速与请求预算. 这里按「触发原因对应的字段」再收窄一次: 触发原因对应的字段它一个都补不了
(不在允许集合里, 或已有值), 就不请求 (``TRIGGER_UNFILLABLE``).

接入点: ``engine._collect_rescue`` 按需站逐站判断处标 ``(fork)``. 身份存疑 / 旧快照复查不看这里 (它们不靠补字段).

第二轮 (``SiteConfig.on_demand_late``, javdb 默认开): 先请求别的站, 再按 ``provisional_rescue_fill`` 预判兜底站 (稍后才由
``_adopt_rescue`` 采用) 会补上哪些字段; 触发原因对应的字段都已被前一轮补上 (``FILLED_BY_EARLIER``) 就不请求本站.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from ..enums import MetadataField
from .rescue import RescueTrigger, candidate_value, consensus_actors

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable

    from ..crawlers.models import MediaMetadata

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
    {
        MetadataField.TITLE,
        MetadataField.RELEASE,
        MetadataField.RUNTIME,
        MetadataField.STUDIO,
        MetadataField.SERIES,
        MetadataField.PUBLISHER,
        MetadataField.TAGS,
    }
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


FILLED_BY_EARLIER = "filled_by_earlier"
"""报告 ``reason``: 第二轮的按需站, 触发原因要补的字段前一轮已经补上 (或预判会补上), 没请求."""


def provisional_rescue_fill(candidates: Iterable[_Candidate]) -> frozenset[MetadataField]:
    """前一轮通过身份核对的兜底结果 (``engine.RescueCandidate``) 稍后交叉验证采用时, 预判会补上的字段 (保守口径).

    - 演员: 用 ``consensus_actors`` 预判, 有采用名单且不是单一来源 (至少两个兜底站一致) 才算已补; 只有一个来源给了名单照常算没补
      (单一来源日后可能被推翻, 本站佐证还有价值).
    - 其余字段 (标量 / 图片): 某个候选想要补 (``wanted``) 且给出了非空值就算已补.
    """
    cands = list(candidates)
    filled: set[MetadataField] = set()
    for field in MetadataField:  # 取不出值的字段 (``candidate_value`` 返回 ``None``) 自然不进
        if field is MetadataField.ACTORS:
            continue
        if any(field in c.wanted and candidate_value(field, c.data) is not None for c in cands):
            filled.add(field)
    consensus = consensus_actors([(c.key, c.data.actors) for c in cands if MetadataField.ACTORS in c.wanted])
    if consensus.adopted and not consensus.single:
        filled.add(MetadataField.ACTORS)
    return frozenset(filled)


class _Candidate(Protocol):
    @property
    def key(self) -> str: ...
    @property
    def data(self) -> MediaMetadata: ...
    @property
    def wanted(self) -> frozenset[MetadataField]: ...
