"""(fork) 片商 / 发行商复合写法拆分的库内部分: 读库里已有的写法 (``MakerLexicon``) 与落库前的兜底拆分. 口径见 ``aggregate/maker_composite.py``."""

from __future__ import annotations

import time
import weakref
from typing import Any

import structlog
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..aggregate.maker_composite import MakerLexicon, parse_composite, siblings_from_raw
from ..enums import MetadataField
from .facet_rules import RulesByKind
from .models import FacetKind, FacetRule, FacetRuleOrigin, Metadata, Publisher, Studio

logger = structlog.get_logger()

_TTL = 120.0
_CACHE: weakref.WeakKeyDictionary[Any, tuple[float, MakerLexicon]] = weakref.WeakKeyDictionary()


async def load_maker_lexicon(session: AsyncSession) -> MakerLexicon:
    """库里已有的片商 / 发行商写法 (影片、实体表、自动规则的来源名与目标名) 与片商规则里复合名成对的上级写法; 只读, 同一引擎 120 秒内共用缓存."""
    engine = session.get_bind()
    cached = _CACHE.get(engine)
    now = time.monotonic()
    if cached is not None and now - cached[0] < _TTL:
        return cached[1]
    names: list[str | None] = []
    for column in (Metadata.studio, Metadata.publisher):
        names.extend((await session.exec(select(col(column)).distinct())).all())
    names.extend((await session.exec(select(col(Studio.name)))).all())
    names.extend((await session.exec(select(col(Publisher.name)))).all())
    kinds = [FacetKind.STUDIO, FacetKind.PUBLISHER]
    pairs: list[tuple[str, str | None]] = []
    manual: list[str | None] = []
    for kind, source, target, origin in (
        await session.exec(
            select(
                col(FacetRule.kind), col(FacetRule.source_name), col(FacetRule.target_name), col(FacetRule.origin)
            ).where(col(FacetRule.kind).in_(kinds))
        )
    ).all():
        if origin == FacetRuleOrigin.MANUAL:
            manual.append(target)
        names.extend((source, target))
        if kind == FacetKind.STUDIO:
            pairs.append((source, target))
    lexicon = MakerLexicon.build(names, pairs, manual)
    _CACHE[engine] = (now, lexicon)
    return lexicon


def _locked(meta: Metadata, field_name: str) -> bool:
    return field_name in (meta.locked_fields or []) or field_name in (meta.user_locked_fields or [])


async def split_composite_makers(
    session: AsyncSession, meta: Metadata, rules_by_kind: RulesByKind, before_rules: dict[str, str | None]
) -> None:
    """自动写入 (刮削) 落库前的兜底: 规则 (别名) 套完后片商 / 发行商又成了「品牌/上级」复合写法, 且能确认后段是一家片商时再拆一次
    (片商取上级并统一写法, 发行商取品牌). 跳过: 用户锁定的字段、来源是手动的字段、逐片结论改过的值、用户手动写的规则的目标.
    ``before_rules`` 是套规则之前 (逐片结论之后) 的值. 依据 ``composite_split`` 由取值层记进 ``field_notes``, 这里只记日志."""
    values = {f: getattr(meta, str(f), None) for f in (MetadataField.STUDIO, MetadataField.PUBLISHER)}
    if not any(parse_composite(v) for v in values.values()):
        return
    lexicon = await load_maker_lexicon(session)
    siblings = siblings_from_raw(meta.raw)
    from ..aggregate.maker_composite import NormalizedMakers

    helper = NormalizedMakers(views={}, siblings=siblings, lexicon=lexicon)
    for field_name, value in values.items():
        name = str(field_name)
        if parse_composite(value) is None or _locked(meta, name):
            continue
        if str((meta.field_sources or {}).get(name, "")).split(":", 1)[0] == "manual":
            continue
        if before_rules.get(name) == value:
            continue  # 规则没改过这个值: 取值层已经判过 (拿不准的保持原样), 这里不重判
        new, notes = helper.split_final(field_name, value)
        if notes and new and new != value:
            setattr(meta, name, new)
            logger.info(
                "composite maker split at write", number=meta.number, field=name, before=value, after=new, notes=notes
            )
