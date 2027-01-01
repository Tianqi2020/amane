"""(fork) 「只填空」来源: 库里字段已有值时, 来源级声明 ``fill_only`` 的演员来源既不覆盖也不参与覆盖.

通用合并 (``merge_actor_scrape_result``: 本次结果优先, 库内值兜底空位) 一字不改. 做法是在它之前, 把本次聚合结果里
**只由 fill-only 来源提供**、而库里该字段已有值的内容剔除, 于是库内值自然保留; 库里为空的字段照常由它们贡献.
别的来源的取值 (含与 fill-only 来源取值一致的) 一律不动. 库里的值本来就是同一个来源填的, 则换成它现在给的值 (来源改了内容、
清洗规则变了, 存量才跟得上); 计票字段与性别另有改值的规则, 不在此列 (``REFRESHABLE_FIELDS``). 罩杯与最后的胸围出自同一站时也换:
两项是同一次测量 (``actor_cup_pick.py``).

范围: 标量字段 (``_SCALAR_FIELDS``) 逐字段判; 列表字段 ``aliases`` / ``image_urls`` 库里非空时, 只由 fill-only 来源提供的条目不加入.
``provider_ids`` / ``source_urls`` / ``raw`` 是来源自己的标识与快照, 不是「值」, 不受影响.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import TYPE_CHECKING

from ..enums import ActorGender, SiteName
from .actor import _SCALAR_FIELDS, AggregatedActor, _scalar_empty
from .actor_basis import VOTE_FIELDS
from .actor_overview_pick import is_paragraph, is_thin_overview
from .birthday_slip import EARLY_DAY_SITES, shifted_birthday

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping, Sequence

    from ..crawlers.actor import ActorMetadata


REFRESHABLE_FIELDS = frozenset(_SCALAR_FIELDS) - {"gender", *VOTE_FIELDS}
"""同一来源可以更新自己填过的值的字段."""


def apply_fill_only(
    fetched: AggregatedActor,
    current: AggregatedActor,
    *,
    kept: Mapping[str, ActorMetadata],
    fill_only_sites: Collection[str],
    existing_aliases: Sequence[str],
) -> AggregatedActor:
    """返回剔除后的本次聚合结果副本 (``fetched`` 不改); ``kept`` 是通过身份核对、实际参与合并的来源结果."""
    if not fill_only_sites:
        return fetched
    fill = set(fill_only_sites)
    others = {site: meta for site, meta in kept.items() if site not in fill}
    out = fetched.model_copy(deep=True)

    for field in _SCALAR_FIELDS:
        if _scalar_empty(field, getattr(current, field)) or _scalar_empty(field, getattr(out, field)):
            continue
        if out.field_sources.get(field) not in fill:
            continue
        if field in REFRESHABLE_FIELDS and out.field_sources[field] == current.field_sources.get(field):
            continue
        if field == "cup" and out.field_sources[field] == (out if out.bust else current).field_sources.get("bust"):
            continue  # 胸围排在罩杯前面, 此时 ``out.bust`` 已剔过
        value = getattr(out, field)
        if field == "birthday" and _fixes_early_day(current, str(value)):  # (fork)
            continue
        if field == "overview" and is_paragraph(str(value)) and _has_thin_minnano(current):  # (fork)
            continue
        if any(_vote_value(site, meta, field) == value for site, meta in others.items()):
            continue  # 别的来源给了同值: 这是普通来源的取值, 不动
        setattr(out, field, ActorGender.UNKNOWN if field == "gender" else None)
        out.field_sources.pop(field, None)

    if existing_aliases:
        fill_aliases = _names(m for s, m in kept.items() if s in fill)
        other_aliases = _names(others.values())
        out.aliases = [a for a in out.aliases if a in other_aliases or a not in fill_aliases]
    if current.image_urls:
        other_images = {u for meta in others.values() for u in meta.image_urls}
        fill_images = {u for site, meta in kept.items() if site in fill for u in meta.image_urls}
        out.image_urls = [u for u in out.image_urls if u in other_images or u not in fill_images]
        if not out.image_urls:
            out.field_sources.pop("image_urls", None)
    return out


def _has_thin_minnano(current: AggregatedActor) -> bool:
    """(fork) 库里现在的简介是不成介绍的 minnano 文本: 有成段内容的来源可以换掉它 (``actor_overview_pick.py``)."""
    return current.field_sources.get("overview") == SiteName.MINNANO.value and is_thin_overview(current.overview)


def _fixes_early_day(current: AggregatedActor, birthday: str) -> bool:
    """(fork) 现生日来自常早一天的站, 新值正好是它的后一天 (``birthday_slip.better_day`` 改正的就是这一种)."""
    if current.field_sources.get("birthday") not in EARLY_DAY_SITES:
        return False
    try:
        return date.fromisoformat(str(current.birthday)) + timedelta(days=1) == date.fromisoformat(birthday)
    except ValueError:
        return False


def _vote_value(site: str, meta: ActorMetadata, field: str) -> object:
    """(fork, Q538 第四轮) 这个来源在计票里给的值: ``kept`` 是页面原值, xslist 的生日计票时先挪过一天 (``birthday_slip.shifted_birthday``)."""
    value = getattr(meta, field, None)
    return shifted_birthday(site, value) if field == "birthday" and isinstance(value, str) else value


def _names(metas: Iterable[ActorMetadata]) -> set[str]:
    return {a for meta in metas for a in ([meta.name] if meta.name else []) + list(meta.aliases)}
