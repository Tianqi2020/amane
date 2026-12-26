"""(fork) 片商 / 发行商复合写法拆分的库内部分: 读库里已有的写法 (``MakerLexicon``) 与落库前的兜底拆分. 口径见 ``aggregate/maker_composite.py``."""

from __future__ import annotations

import asyncio
import time
import weakref
from collections.abc import Iterable
from typing import Any

import structlog
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..aggregate.maker_composite import MakerLexicon, parse_composite, siblings_from_raw, split_value
from ..enums import MetadataField
from ..utils.name_key import match_key
from .facet_rules import RulesByKind
from .models import FacetKind, FacetRule, FacetRuleAction, Metadata, Publisher, Studio
from .rules_cache import cached_read

logger = structlog.get_logger()

_TTL = 120.0
_CACHE: weakref.WeakKeyDictionary[Any, tuple[float, MakerLexicon]] = weakref.WeakKeyDictionary()
_LOCKS: weakref.WeakKeyDictionary[Any, asyncio.Lock] = weakref.WeakKeyDictionary()
"""同一引擎同时只有一个载入在跑: 并发的调用等它做完直接用缓存, 不各读一遍."""


async def load_maker_lexicon(session: AsyncSession, *, fresh: bool = False) -> MakerLexicon:
    """库里已有的片商 / 发行商写法 (影片、实体表、自动规则的来源名与目标名) 与片商规则里复合名成对的上级写法; 只读, 同一引擎 120 秒内共用缓存."""
    engine = session.get_bind()
    cached = _CACHE.get(engine)
    if not fresh and cached is not None and time.monotonic() - cached[0] < _TTL:
        return cached[1]
    async with _LOCKS.setdefault(engine, asyncio.Lock()):
        now = time.monotonic()
        cached = _CACHE.get(engine)
        if not fresh and cached is not None and now - cached[0] < _TTL:
            return cached[1]  # 排队期间别的调用已经载好了
        names: list[str | None] = []
        for column in (Metadata.studio, Metadata.publisher):
            names.extend((await session.exec(select(col(column)).distinct())).all())
        names.extend((await session.exec(select(col(Studio.name)))).all())
        names.extend((await session.exec(select(col(Publisher.name)))).all())
        pairs: list[tuple[str, str | None]] = []
        for kind, source, target in await cached_read(session, "maker_rule_names", _read_maker_rule_names):
            names.extend((source, target))
            if kind == FacetKind.STUDIO:
                pairs.append((source, target))
        lexicon = MakerLexicon.build(names, pairs)
        _CACHE[engine] = (now, lexicon)
        if lexicon.canonical:
            groups: dict[str, list[str]] = {}
            for key, unified in sorted(lexicon.canonical.items()):
                groups.setdefault(unified, []).append(key)
            logger.info("maker parent spellings unified", groups=groups)
        return lexicon


async def _read_maker_rule_names(session: AsyncSession) -> tuple[tuple[FacetKind, str, str | None], ...]:
    stmt = select(col(FacetRule.kind), col(FacetRule.source_name), col(FacetRule.target_name)).where(
        col(FacetRule.kind).in_([FacetKind.STUDIO, FacetKind.PUBLISHER])
    )
    return tuple((kind, source, target) for kind, source, target in (await session.exec(stmt)).all())


def _raw_value(meta: Metadata, name: str) -> str | None:
    """dmm 快照里这个字段的原值 (有复合写法的原值是统一上级的依据)."""
    for key, snap in (meta.raw or {}).items():
        if str(key).split(":", 1)[0] == "dmm" and isinstance(snap, dict) and isinstance(snap.get(name), str):
            return snap[name]
    return None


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
        new, notes = helper.split_final(field_name, value, _raw_value(meta, name))
        if notes and new and new != value:
            setattr(meta, name, new)
            logger.info(
                "composite maker split at write", number=meta.number, field=name, before=value, after=new, notes=notes
            )


def composite_roundtrip(
    lexicon: MakerLexicon,
    field_name: MetadataField,
    source: str,
    target: str | None,
    also: Iterable[str] = (),
) -> bool:
    """「同步片商 / 厂牌名」要把 ``source`` 改成复合名 ``target``, 而 ``target`` 按取值层的口径拆完 (发行商取品牌, 片商取上级并统一写法) 与 ``source`` 同键:
    这个名字本来就是拆好的写法, 同步不该把它改回复合名 (改回去重刮也拆不回来). 目标不是复合名的 (復刻版 → Fukkokuban 这类正常规则) 一律不算.

    不看 ``decide``: 库里的名字恰好是目标复合名的品牌段 / 上级段, 本身就是拆过的证据 (词表还没认出这个上级时也一样).
    ``also`` 是这个牌子的其余名字 (日文 / 英文), 只用于片商: 取值层按原值 (日文) 的上级取值并统一写法 (エマニエル → Emmanuelle), 而显示名的上级
    可能是 r18dev 另起的英文名 ("Aquamall/Hero"), 所以其余名字的上级 (原样或统一后) 也算拆好的写法. 发行商只比显示名的品牌段: 别的名字 (英文
    品牌名) 换成显示名是正常的翻译规则 (All-Japan Amateur Photographers Union → 全日本カメコ協同組合/妄想族), 不能当成已处理."""
    parsed = parse_composite(target)
    if parsed is None:
        return False
    spelled = {match_key(split_value(field_name, parsed))}
    if field_name == MetadataField.STUDIO:
        for name in (target, *also):
            other = parse_composite(name)
            if other is None:
                continue
            spelled.add(match_key(split_value(field_name, other)))
            if unified := lexicon.canonical.get(match_key(other.parent)):
                spelled.add(match_key(unified))
    return match_key(source) in spelled


async def maker_origins(session: AsyncSession, kind: FacetKind, names: Iterable[str]) -> dict[str, set[str]]:
    """这些复合名的「原值」: 指向它的别名规则的来源名, 以及挂着它的影片 DMM 快照里的原始写法; 有片但没有 DMM 快照的, 复合名自己也算一个原值 (没有则为空集).

    取值层按原值判断上级 (``NormalizedMakers.split_final`` 的 ``raw``): 规则会把「アクアモール/エマニエル」映射成「Aquamall/Hero」, 查重合并时
    不能只看映射后的名字, 否则会把同名不同家的片商并到一起、还会改写指向它的规则."""
    wanted = set(names)
    out: dict[str, set[str]] = {n: set() for n in wanted}
    if not wanted:
        return out
    for source, target in (
        await session.exec(
            select(col(FacetRule.source_name), col(FacetRule.target_name)).where(
                col(FacetRule.kind) == kind,
                col(FacetRule.action) == FacetRuleAction.ALIAS,
                col(FacetRule.target_name).in_(sorted(wanted)),
            )
        )
    ).all():
        if target in out:
            out[target].add(source)
    column = Metadata.studio if kind == FacetKind.STUDIO else Metadata.publisher
    field_name = "studio" if kind == FacetKind.STUDIO else "publisher"
    for name, raw in (
        await session.exec(select(col(column), col(Metadata.raw)).where(col(column).in_(sorted(wanted))))
    ).all():
        found = False
        for key, snap in (raw or {}).items():
            if str(key).split(":", 1)[0] == "dmm" and isinstance(snap, dict) and isinstance(snap.get(field_name), str):
                out.setdefault(name or "", set()).add(snap[field_name])
                found = True
        if not found:
            out.setdefault(name or "", set()).add(
                name or ""
            )  # 没有 DMM 快照的片: 它自己的写法就是原值 (取值层只有这一个可看)
    return out
