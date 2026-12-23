"""(fork) 按名字找东西的公共条件: 顶栏搜索、片库、演员页与分类页的搜索框共用.

除按原文包含匹配外, 另按比对键 (``utils/name_key.py::match_key``) 匹配: 空格、中点、全半角、简繁写法不同也能找到.
演员另匹配别名与中文版; 影片另匹配演员名, 番号不写连字符也能找到.
"""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import ColumnElement, func, or_
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ...enums import NameKind
from ...utils.name_key import match_key
from ..localized_name_models import LocalizedName, LocalizedNameStatus
from ..models import Actor, ActorAlias, Metadata, MetadataActor
from ..search_pattern import LIKE_ESCAPE, contains_pattern
from .localized_names import localized_match

_NUMBER_SEPARATORS = re.compile(r"[\s\-_]+")
#: 不含连字符的番号: 字母、数字都有, 且至少三位; 其余词 (纯文字、纯数字) 不做这层匹配, 免得多出不相干的结果.
_BARE_NUMBER = re.compile(r"(?=.*[a-z])(?=.*\d)[a-z0-9]{3,}", re.IGNORECASE)


def key_match(key_column: Any, text: str) -> ColumnElement[bool] | None:
    """比对键列包含 ``text`` 的比对键; ``text`` 只有标点与空白 (键为空) 时没有这层匹配."""
    key = match_key(text)
    return col(key_column).like(contains_pattern(key), escape=LIKE_ESCAPE) if key else None


def name_match(name: Any, key_column: Any | None, zh_kind: NameKind | None, text: str) -> ColumnElement[bool]:
    """名字、比对键或中文版包含 ``text``; 没有比对键列的 (用户标签) 传 ``None``."""
    pattern = contains_pattern(text)
    matches: list[ColumnElement[bool]] = [col(name).ilike(pattern, escape=LIKE_ESCAPE)]
    keyed = None if key_column is None else key_match(key_column, text)
    if keyed is not None:
        matches.append(keyed)
    if zh_kind is not None:
        matches.append(localized_match(zh_kind, name, pattern))
    return or_(*matches)


def actor_match(text: str) -> ColumnElement[bool]:
    """演员的展示名、中文版或任一别名包含 ``text``; 别名用 ``IN`` 命中, 不产生重复行."""
    return or_(
        name_match(Actor.name, Actor.match_key, NameKind.ACTOR, text),
        col(Actor.id).in_(
            select(ActorAlias.actor_id).where(name_match(ActorAlias.name, ActorAlias.match_key, None, text))
        ),
    )


def film_match(text: str) -> ColumnElement[bool]:
    """影片的番号、片名 (含中文版) 或演员名包含 ``text``."""
    pattern = contains_pattern(text)
    matches: list[ColumnElement[bool]] = [
        col(Metadata.number).ilike(pattern, escape=LIKE_ESCAPE),
        col(Metadata.title).ilike(pattern, escape=LIKE_ESCAPE),
        localized_match(NameKind.TITLE, Metadata.title, pattern),
        col(Metadata.id).in_(
            select(MetadataActor.metadata_id).where(
                col(MetadataActor.actor_id).in_(select(Actor.id).where(actor_match(text)))
            )
        ),
    ]
    bare = _NUMBER_SEPARATORS.sub("", text)
    if _BARE_NUMBER.fullmatch(bare):
        joined = func.replace(func.replace(col(Metadata.number), "-", ""), "_", "")
        matches.append(joined.ilike(contains_pattern(bare), escape=LIKE_ESCAPE))
    return or_(*matches)


async def matched_other_names(session: AsyncSession, names: dict[int, str], text: str) -> dict[int, str]:
    """``names`` (演员 id → 展示名) 里展示名本身对不上 ``text`` 的演员, 是靠哪个别名或中文名找到的."""
    key, folded = match_key(text), text.casefold()

    def shown(name: str) -> bool:
        return folded in name.casefold() or (key != "" and key in match_key(name))

    rest = {actor_id: name for actor_id, name in names.items() if not shown(name)}
    if not rest:
        return {}
    aliases = await session.exec(
        select(ActorAlias.actor_id, ActorAlias.name)
        .where(col(ActorAlias.actor_id).in_(rest), name_match(ActorAlias.name, ActorAlias.match_key, None, text))
        .order_by(col(ActorAlias.position), col(ActorAlias.id))
    )
    found: dict[int, str] = {}
    for actor_id, alias in aliases.all():
        found.setdefault(actor_id, alias)
    missing = {name: actor_id for actor_id, name in rest.items() if actor_id not in found}
    if missing:
        localized = await session.exec(
            select(LocalizedName.source_text, LocalizedName.value).where(
                col(LocalizedName.kind) == NameKind.ACTOR,
                col(LocalizedName.status) == LocalizedNameStatus.OK,
                col(LocalizedName.source_text).in_(missing),
                col(LocalizedName.value).ilike(contains_pattern(text), escape=LIKE_ESCAPE),
            )
        )
        for source, value in localized.all():
            if value:
                found.setdefault(missing[source], value)
    return found
