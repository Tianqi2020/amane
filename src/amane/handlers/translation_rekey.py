"""(fork, Q570) 译文缓存的旧行按原文补一份键, 只跑一次.

以前的键是换占位符之后的送翻译写法: 术语表加减了名字, 写法变了, 旧译文就认不到. 现在按原文做键 (``llm/term_guard.SentText``);
这里把认得出来的旧行复制到原文键下 (名字还原后的译文). 旧行不删不改, 认不出原文的照旧按旧写法认.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Iterable, Sequence
from itertools import batched
from typing import TYPE_CHECKING

import structlog

from ..db.actor_overview import overview_source
from ..enums import Language, MetadataField
from ..llm.term_guard import GuardedText, fewer_term_guards, protect
from ..llm.translation_check import check_translation, japanese_sentences, opening_readings
from ..utils.text import strip_promo_boilerplate
from .translate_terms import KnownNames, actor_terms, film_terms, split_parenthetical
from .translation_rejudge import _film_texts

if TYPE_CHECKING:
    from ..db.models import Metadata
    from ..db.repository import Repository
    from ..llm.cache import TranslationCache

logger = structlog.get_logger()

REKEY_ID = "plot_key_by_source"
_BATCH = 200

_Form = tuple[str, GuardedText]
"""``(原文, 一种送翻译写法)``."""


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _forms(text: str, required: Sequence[str], aliases: Sequence[str], hashes: set[str], **kw) -> list[_Form]:
    """``text`` 的各种送翻译写法里, 缓存里有行的那些. 现行术语表的写法与按更少术语换的 (名字是后来才加的)."""
    text = text.strip()
    if not text:
        return []
    out: dict[str, GuardedText] = {}
    for guard in (protect(text, required, aliases, **kw), *fewer_term_guards(text, required, aliases)):
        sent = str(guard.text).strip()
        if guard.terms and sent != text and _sha(sent) in hashes:
            out.setdefault(sent, guard)
    return [(text, guard) for guard in out.values()]


def _listed_names(meta: Metadata) -> tuple[list[str], list[str]]:
    """现行的演员与导演, 加各站快照里记着的: 写旧行时在术语表里、后来合并或改名去掉的名字靠快照认回."""
    out: tuple[list[str], list[str]] = ([*meta.actors], [*meta.directors])
    for snapshot in (meta.raw or {}).values():
        if isinstance(snapshot, dict):
            for names, key in zip(out, ("actors", "directors"), strict=True):
                if isinstance(listed := snapshot.get(key), list):
                    names.extend(n for n in listed if isinstance(n, str))
    return list(dict.fromkeys(out[0])), list(dict.fromkeys(out[1]))


def _film_forms(
    films: Iterable[tuple[Metadata, list[tuple[str, str]], list[str]]], hashes: set[str]
) -> dict[str, list[GuardedText]]:
    out: dict[str, list[GuardedText]] = {}
    for meta, unmasked, aliases in films:
        plot, source, _ = _film_texts(meta, unmasked, aliases)
        texts = [source, plot]
        for snapshot in (meta.raw or {}).values():
            raw = snapshot.get("plot") if isinstance(snapshot, dict) else None
            if isinstance(raw, str) and (text := strip_promo_boilerplate(raw) or ""):
                for original, restored in unmasked:
                    text = text.replace(original, restored)
                texts.append(text)
        for text in dict.fromkeys(t.strip() for t in texts if t):
            actors, directors = _listed_names(meta)
            required, optional, _ = film_terms(actors, directors, aliases, [], text)
            for original, guard in _forms(text, required, optional, hashes):
                out.setdefault(original, []).append(guard)
    return out


def _actor_forms(
    actors: Iterable[tuple[str, list[str], str]], known: KnownNames, hashes: set[str]
) -> dict[str, list[GuardedText]]:
    """``actors`` 是 ``(展示名, 别名, 简介原文)``; 整篇与中文简介里补译的日文整句都算."""
    out: dict[str, list[GuardedText]] = {}
    for name, own, source in actors:
        required, aliases, _ = actor_terms(name, own, source, known)
        for text in dict.fromkeys([source, *japanese_sentences(source)]):
            for original, guard in _forms(text, required, aliases, hashes, droppable=opening_readings(text)):
                out.setdefault(original, []).append(guard)
    return out


async def _copy(cache: TranslationCache, forms: dict[str, list[GuardedText]], counts: list[int]) -> None:
    for original, guards in forms.items():
        added, conflicts, broken = await cache.copy_rows(
            [(str(g.text).strip(), g.restore_whole) for g in guards], original
        )
        counts[0] += added
        counts[1] += conflicts
        counts[2] += broken


def _library_texts(
    films: Iterable[tuple[Metadata, list[tuple[str, str]], list[str]]], target: Language, hashes: set[str]
) -> dict[str, str]:
    """``{原文: 库里现行简介}``: 只收过得了译后检查的, 有毛病的留给重判重译."""
    out: dict[str, str] = {}
    for meta, unmasked, aliases in films:
        plot, source, required = _film_texts(meta, unmasked, aliases)
        if not plot or plot == source or check_translation(plot, source, target, required, stored=True):
            continue
        _, optional, _ = film_terms([*meta.actors], [*meta.directors], aliases, [], source)
        guards = (protect(source, required, optional), *fewer_term_guards(source, required, optional))
        if any(_sha(str(g.text).strip()) in hashes for g in guards):
            out[source] = plot
    return out


async def rekey_translation_cache(
    repo: Repository, cache: TranslationCache, target: Language | None = None
) -> dict[str, int] | None:
    """做过或没有缓存时返回 ``None``, 否则返回 ``{added, conflicts, unrestorable, pinned}``.

    ``target`` 是影片简介现在的目标语言; 给出时, 库里现行译文与补键后会取到的那份不同的, 按库里的记 (``TranslationCache.pin``)."""
    if not cache.exists() or await cache.meta_done(REKEY_ID):
        return None
    hashes = await cache.text_hashes()
    counts = [0, 0, 0]
    pinned = 0
    for batch in batched(sorted(await repo.live_metadata_ids()) if hashes else (), _BATCH, strict=False):
        metas = await repo.get_metadata_by_ids(list(batch))
        unmasked = await repo.list_unmask_records_map([m.id for m in metas if m.id is not None])
        cast = await repo.get_actors_by_names([*{split_parenthetical(a)[0] for m in metas for a in m.actors}])
        known_aliases = await repo.get_actor_aliases_map([a.id for a in cast if a.id is not None]) if cast else {}
        by_name = {a.name: known_aliases.get(a.id or 0, []) for a in cast}
        films = [
            (
                m,
                [(r.original, r.restored) for r in unmasked.get(m.id or 0, []) if r.field == MetadataField.PLOT],
                [alias for a in m.actors for alias in by_name.get(split_parenthetical(a)[0], [])],
            )
            for m in metas
        ]
        await _copy(cache, await asyncio.to_thread(_film_forms, films, hashes), counts)
        if target is not None:
            for source, plot in (await asyncio.to_thread(_library_texts, films, target, hashes)).items():
                pinned += await cache.pin(source, target, MetadataField.PLOT, plot)
    ids = sorted(await repo.list_overview_translate_candidates(include_done=True)) if hashes else []
    people = (await repo.list_protected_names())[0] if ids else []
    known = await asyncio.to_thread(KnownNames.of, (people, [], []))
    for batch in batched(ids, _BATCH, strict=False):
        actors = await repo.get_actors(list(batch))
        aliases = await repo.get_actor_aliases_map(list(batch))
        texts = [
            (a.name, aliases.get(a.id or 0, []), source.text)
            for a in actors
            if (source := overview_source(a)) is not None
        ]
        await _copy(cache, await asyncio.to_thread(_actor_forms, texts, known, hashes), counts)
    result = {"added": counts[0], "conflicts": counts[1], "unrestorable": counts[2], "pinned": pinned}
    await cache.mark_meta(REKEY_ID, result)
    return result
