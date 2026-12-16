"""(fork) 只填空来源按需: avwiki_perfect 与 sougouwiki 同在 seesaawiki.jp, 主机门串行限速, 每位演员各占一次请求.

avwiki_perfect 声明 ``fill_only`` (只填库里和别的来源都没有的空), 开发版里 1091 位有它快照的演员有 1062 位 (97%) 别的来源已经给全了
生日 / 身高 / 三围 / 罩杯, 它真正补上空位的只有 2 位. 所以 ``actor_scraping.fill_only_mode`` 为 ``on_demand`` (默认) 时先不请求它,
等其它站出结果后只在下面几种情况才请求 (旧快照照常参与合并, 当缓存用):

- 档案字段 (生日 / 身高 / 三围 / 罩杯) 库里和其它站结果合起来仍有空;
- 某个字段 (生日 / 身高 / 三围 / 罩杯) 只有一个独立来源给值: 多请求它一次做交叉核对 (互相抄的站算同一个来源);
- 其它站对同一个字段给出相互矛盾的取值 (生日不同, 数值差超过容差): 多源表决要多一个独立来源;
- 用户在单个演员页手动重刮 (``ask_javdb``) 或这是补抓任务 (``no_defer``).

``always`` = 每次都请求 (旧行为).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from ..aggregate.actor_identity import NUMERIC_TOLERANCE, source_group
from ..crawlers.actor import ActorMetadata
from ..enums import SiteName

LAZY_FILL_SITES: frozenset[SiteName] = frozenset({SiteName.AVWIKI_PERFECT})
"""按需请求的只填空来源 (同一主机、会占主机门名额的那几个)."""

FILL_FIELDS: tuple[str, ...] = ("birthday", "height", "bust", "waist", "hip", "cup")
"""avwiki_perfect 能给的档案字段."""

REASON_GAP = "profile_gap"
REASON_DISPUTE = "dispute"
REASON_SINGLE = "single_source"
REASON_ASKED = "asked"


def held_fill_sites(mode: str, *, ask: bool, no_defer: bool, sites: Sequence[SiteName]) -> list[SiteName]:
    """这次先留着不请求的只填空来源 (按需模式、不是用户点名、不是补抓, 且在站点里)."""
    if mode != "on_demand" or ask or no_defer:
        return []
    return [site for site in sites if site in LAZY_FILL_SITES]


def fill_reason(
    results: Mapping[SiteName, ActorMetadata | None], stored: Mapping[str, object], *, ask: bool, no_defer: bool
) -> str | None:
    """其它站的结果出来后, 要不要问只填空来源; 返回原因, 不用问返回 ``None``. ``stored`` 是库里演员现有的 ``FILL_FIELDS`` 取值."""
    if ask or no_defer:
        return REASON_ASKED
    sited = [
        (site, meta.model_dump()) for site, meta in results.items() if meta is not None and site not in LAZY_FILL_SITES
    ]
    hits = [hit for _, hit in sited]
    for field in FILL_FIELDS:
        if all(v in (None, "") for v in (stored.get(field), *(hit.get(field) for hit in hits))):
            return REASON_GAP
    for field in FILL_FIELDS:
        given = [v for v in (hit.get(field) for hit in hits) if v not in (None, "")]
        if _disputed(field, given):
            return REASON_DISPUTE
    for field in FILL_FIELDS:
        groups = {source_group(site) for site, hit in sited if hit.get(field) not in (None, "")}
        if len(groups) == 1:
            return REASON_SINGLE
    return None


def _disputed(field: str, values: list[object]) -> bool:
    numbers = [v for v in values if isinstance(v, int | float)]
    if len(numbers) == len(values) and numbers:
        return max(numbers) - min(numbers) > NUMERIC_TOLERANCE.get(field, 0)
    return len(set(values)) > 1
