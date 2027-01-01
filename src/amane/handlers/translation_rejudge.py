"""(fork) 存量译文按现行的译后检查重判一遍, 只有不合格的排队重译; 顺带补上断掉的译文记录.

启动后跑一次 (``lineage/rule_reruns.py`` 里记 ``REJUDGE_ID``, 检查规则再改时换一个编号). 合格的一个字不动; 重译排在队尾,
新译文不比库里的好就留库里的 (``handlers/scrape.py`` / ``actor_overview_translate.py``). 翻译没启用时不跑、不记.

- 影片: 现行简介对照来源快照的原文; 没有原文可对的 (旧 NFO 来的) 只查译文本身.
- 演员: 现行简介的译文; 中文简介里整句没译的日文也算.
- 译文记录: 现行简介是某条已作废记录清理过的样子时, 补一条接替记录 (只补记录, 不改文字).
- 实体残留: 现行简介里没解码的字符实体 (含全角写错的 ``＆#39;``) 直接按写库口径解码, 不重译; 不依赖模型,
  单独记 ``ENTITY_REPAIR_ID``, 翻译没启用也做. 锁定的简介不动.

只开大模型、翻译字段不含简介时只补译文记录 (记 ``RELINK_ID``), 重判不做也不记.

**名字按次数查** (``NAME_COUNT_ID``, Q602): 整库重判做过的库, 再挑一次「名别处保住、少掉的那处被改写」的片和演员
(``llm/translation_check.rewritten_names``), 只排这些.

**语言判定改过** (``LANGUAGE_ID``): 上面那一遍做过的库, 再挑一次没有译文的演员记录 (``skipped`` / ``failed``) —— 现在判为英文 / 中文、与记下的
来源语言不一样的, 和被判「模型答的不是译文」的 (判法改过) —— 排队重译; 有 ok 译文的不动. 判定再改时换一个编号.
停在「答的不是译文」上的一句话介绍同一步清零次数再看一遍 (只是名字的记 ``skipped``, 不再送模型).

规则登记的重跑做完才开始 (不和它抢). 比对放在线程里分批做; 每批排完任务记一次进度 (同一张表里的 ``REJUDGE_ID/阶段/最后一个 id``),
重启后接着做, 不重复排.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import structlog

from .. import failures
from ..db.actor_overview import overview_source, source_hash
from ..db.models import OverviewTranslationStatus, TaskType
from ..enums import Language, MetadataField
from ..lineage.guard import lineage_write
from ..lineage.rule_reruns import mark_rerun, rerun_rule_ids
from ..lineage.store import TRANSLATIONS
from ..lineage.translation_link import carried_by, successor_row
from ..llm.failures import TranslationFailureKind
from ..llm.translation_check import check_translation, rewritten_names
from ..utils.language import is_chinese_target
from ..utils.text import has_entity, normalize_long_text, strip_promo_boilerplate
from .legacy_nfo import NFO_SOURCE
from .models import (
    OVERVIEW_TRANSLATE_MAX_IDS,
    ActorOverviewTranslatePayload,
    CacheKind,
    ScrapePart,
    ScrapePayload,
)
from .translate_terms import KnownNames, actor_terms, film_terms, source_credits, split_parenthetical
from .translation_retry import RETRY_PRIORITY

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from ..config import HotSettings
    from ..db.models import Actor, ActorOverviewTranslation, Metadata
    from ..db.repository import Repository
    from ..lineage.store import LineageStore

logger = structlog.get_logger()

__all__ = [
    "ENTITY_REPAIR_ID",
    "LANGUAGE_ID",
    "NAME_COUNT_ID",
    "REJUDGE_ID",
    "film_has_problems",
    "rejudge_translations",
    "relink_translation_records",
    "repair_plot_entities",
]

REJUDGE_ID = "translation-check-4"
RELINK_ID = "translation-relink-1"
"""没开简介翻译时只补过译文记录; 整库重判 (``REJUDGE_ID``) 留到开了之后."""
ENTITY_REPAIR_ID = "translation-entities-1"
LANGUAGE_ID = "overview-language-1"
NAME_COUNT_ID = "translation-name-count-1"
_BATCH = 200
_WAIT_SECONDS = 60.0


def _source_plot(meta: Metadata, unmasked: Sequence[tuple[str, str]]) -> str:
    """现行简介的原文 (取值时的样子: 去宣传套话、还原打码); 没有原文可对时为空串."""
    key = str((meta.field_sources or {}).get(str(MetadataField.PLOT)) or "").split(",")[0]
    if not key or key.split(":")[0] == NFO_SOURCE:
        return ""
    raw = meta.raw or {}
    snapshot = raw.get(key) or raw.get(key.split(":")[0])
    plot = snapshot.get("plot") if isinstance(snapshot, dict) else None
    text = (strip_promo_boilerplate(plot) or "") if isinstance(plot, str) else ""
    for original, restored in unmasked:
        text = text.replace(original, restored)
    return text


def _film_texts(meta: Metadata, unmasked: Sequence[tuple[str, str]], aliases: Sequence[str]) -> tuple[str, str, list[str]]:
    """``(现行简介, 原文, 必需名字)``."""
    plot = (meta.plot or "").strip()
    source = _source_plot(meta, unmasked).strip() or plot
    signed = source_credits(meta.raw, (meta.field_sources or {}).get(str(MetadataField.PLOT)))
    return plot, source, film_terms([*meta.actors], [*meta.directors], aliases, [], source, signed=signed)[0]


def film_has_problems(
    meta: Metadata, unmasked: Sequence[tuple[str, str]], target: Language, aliases: Sequence[str] = ()
) -> bool:
    """``aliases`` 是本片演员在库里的别名 (与刮削时的术语表同口径)."""
    if not (meta.plot or "").strip():
        return False
    plot, source, required = _film_texts(meta, unmasked, aliases)
    return bool(check_translation(plot, source, target, required, stored=True))


def _film_name_rewritten(
    meta: Metadata, unmasked: Sequence[tuple[str, str]], target: Language, aliases: Sequence[str] = ()
) -> bool:
    if not (meta.plot or "").strip() or not is_chinese_target(target):
        return False
    plot, source, required = _film_texts(meta, unmasked, aliases)
    return plot != source and bool(rewritten_names(plot, source, required, stored=True))


async def repair_plot_entities(repo: Repository) -> int:
    """现行简介里没解码的字符实体直接解码写回. 返回改了几部.

    不等规则重跑: 库里先筛出候选, 写的时候在同一事务里核对简介没变 (被别处改过的不覆盖)."""
    rows = await repo.plot_entity_candidates()
    fixed = 0
    for meta_id, old in rows:
        if not has_entity(old):
            continue
        plot = normalize_long_text(old)
        if plot == old:
            continue
        async with lineage_write("entity_repair", note="简介里的字符实体解码"):
            fixed += await repo.replace_plot_if_unchanged(meta_id, old, plot)
    return fixed


async def relink_translation_records(repo: Repository, store: LineageStore) -> int:
    """现行简介对得上、但已标作废且没有接替的译文记录: 补一条接替记录. 返回补的条数."""
    history: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in await store.rows(TRANSLATIONS, {"field": str(MetadataField.PLOT)}, current=False):
        history.setdefault((str(row["number"]), str(row["variant"] or "")), []).append(row)
    linked = 0
    for batch in _batches(sorted(await repo.live_metadata_ids())):
        candidates: list[tuple[Metadata, list[dict[str, Any]]]] = []
        for meta_id in batch:
            meta = await repo.get_metadata(meta_id)
            if meta is None or not meta.plot:
                continue
            rows = history.get((meta.number, meta.variant or ""), [])
            if rows and all(r["superseded_by"] is not None for r in rows):
                candidates.append((meta, rows))
        items = await asyncio.to_thread(_successors, candidates)
        if items:
            # 写不进去的项返回 None (已记任务问题), 不计数.
            linked += sum(n or 0 for n in await store.record_translation_batch(items, source="relink"))
    return linked


def _successors(
    candidates: Sequence[tuple[Metadata, list[dict[str, Any]]]],
) -> list[tuple[str, str, str, list[dict[str, Any]], str | None]]:
    items: list[tuple[str, str, str, list[dict[str, Any]], str | None]] = []
    for meta, rows in candidates:
        plot = meta.plot or ""
        match = next((r for r in reversed(rows) if carried_by(str(r["output"] or ""), plot)), None)
        if match is not None:
            row = {**successor_row(match, plot), "metadata_id": meta.id}
            items.append((meta.number, meta.variant or "", str(MetadataField.PLOT), [row], "接替清理文字前的记录"))
    return items


def _batches(ids: Sequence[int]) -> list[Sequence[int]]:
    return [ids[start : start + _BATCH] for start in range(0, len(ids), _BATCH)]


def _cursor(done: set[str], stage: str, rule: str = REJUDGE_ID) -> int:
    """这一阶段已经做到哪个 id; 没做过为 0."""
    prefix = f"{rule}/{stage}/"
    return max((int(i.removeprefix(prefix)) for i in done if i.startswith(prefix)), default=0)


async def _mark(store: LineageStore, step: str) -> None:
    await mark_rerun(store, [step], run_id="", task_id=None)


def _bad_films(
    films: Sequence[tuple[Metadata, list[tuple[str, str]], list[str]]],
    target: Language,
    judge: Callable[[Metadata, list[tuple[str, str]], Language, list[str]], bool] = film_has_problems,
) -> list[ScrapePayload]:
    return [
        ScrapePayload(
            number=meta.number,
            content_type=meta.content_type,
            variant=meta.variant or "",
            use_cache={CacheKind.metadata},
            parts={ScrapePart.translation},
            no_organize=True,
            translation_retry=1,
        )
        for meta, unmasked, aliases in films
        if judge(meta, unmasked, target, aliases)
    ]


async def _queue_films(
    repo: Repository, store: LineageStore, target: Language, done: set[str], rule: str = REJUDGE_ID
) -> int:
    after = _cursor(done, "films", rule)
    judge = _film_name_rewritten if rule == NAME_COUNT_ID else film_has_problems
    ids = sorted(i for i in await repo.live_metadata_ids() if i > after)
    queued = 0
    for batch in _batches(ids):
        metas = sorted((m for m in await repo.get_metadata_by_ids(batch) if m.plot), key=lambda m: m.id or 0)
        unmasked = await repo.list_unmask_records_map([m.id for m in metas if m.id is not None])
        cast = await repo.get_actors_by_names([*{split_parenthetical(a)[0] for m in metas for a in m.actors}])
        known = await repo.get_actor_aliases_map([a.id for a in cast if a.id is not None]) if cast else {}
        by_name = {a.name: known.get(a.id or 0, []) for a in cast}
        films = [
            (
                m,
                [(r.original, r.restored) for r in unmasked.get(m.id or 0, []) if r.field == MetadataField.PLOT],
                [alias for a in m.actors for alias in by_name.get(split_parenthetical(a)[0], [])],
            )
            for m in metas
        ]
        payloads = await asyncio.to_thread(_bad_films, films, target, judge)
        if payloads:
            await repo.create_tasks(TaskType.SCRAPE, payloads, priority=RETRY_PRIORITY)
            queued += len(payloads)
        await _mark(store, f"{rule}/films/{batch[-1]}")
    return queued


_ActorText = tuple[int, str, list[str], str, str]
"""``(id, 展示名, 别名, 原文, 现行译文)``."""


def _bad_actors(texts: Sequence[_ActorText], known: KnownNames, target: Language) -> list[int]:
    return [
        actor_id
        for actor_id, name, aliases, source, shown in texts
        if check_translation(
            shown, source, target, actor_terms(name, aliases, source, known)[0], bio=True, stored=True
        )
    ]


async def _queue_actors(repo: Repository, store: LineageStore, target: Language, done: set[str]) -> int:
    after = _cursor(done, "actors")
    ids = sorted(i for i in await repo.list_overview_translate_candidates(include_done=True) if i > after)
    # 重判只看必需名字, 只来自演员展示名那一组; 片商与别名两组不建
    people = (await repo.list_protected_names())[0] if ids else []
    known = await asyncio.to_thread(KnownNames.of, (people, [], []))
    queued = 0
    for batch in _batches(ids):
        bad: list[int] = []
        texts: list[_ActorText] = []
        actors = await repo.get_actors(batch)
        rows = await repo.live_overview_translations(actors)
        aliases = await repo.get_actor_aliases_map(batch)
        for actor in actors:
            actor_id, source = actor.id, overview_source(actor)
            if actor_id is None or source is None:
                continue
            row = rows.get(actor_id)
            if row is None or row.source_hash != source_hash(actor.overview):
                continue  # 还没译过的由下面的补译处理
            if _misjudged(actor, row):  # 记成不用译、现在判为另一种语言的
                bad.append(actor_id)
                continue
            if row.status is OverviewTranslationStatus.OK:
                shown = row.translated_text or ""
            elif row.status is OverviewTranslationStatus.SKIPPED and row.source_lang == "zh":
                shown = source.text
            else:
                bad.append(actor_id)  # 以前没译成的: 换了做法, 再试
                continue
            texts.append((actor_id, actor.name, aliases.get(actor_id, []), source.text, shown))
        bad += await asyncio.to_thread(_bad_actors, texts, known, target)
        if bad:
            # 只重做简介: 合格的一句话介绍不动
            payload = ActorOverviewTranslatePayload(actor_ids=sorted(bad), force=True, keep_taglines=True, retried=1)
            await repo.create_task(TaskType.ACTOR_OVERVIEW_TRANSLATE, payload, priority=RETRY_PRIORITY)
            queued += len(bad)
        await _mark(store, f"{REJUDGE_ID}/actors/{batch[-1]}")
    # 没译过的 (含改判为日文的) 与一句话介绍
    await repo.create_task(TaskType.ACTOR_OVERVIEW_TRANSLATE, ActorOverviewTranslatePayload(), priority=RETRY_PRIORITY)
    return queued


def _rewritten_actors(texts: Sequence[_ActorText], known: KnownNames) -> list[int]:
    return [
        actor_id
        for actor_id, name, aliases, source, shown in texts
        if rewritten_names(shown, source, actor_terms(name, aliases, source, known)[0], stored=True)
    ]


async def _queue_rewritten_actors(repo: Repository, store: LineageStore, target: Language, done: set[str]) -> int:
    if not is_chinese_target(target):
        return 0
    after = _cursor(done, "actors", NAME_COUNT_ID)
    ids = sorted(i for i in await repo.list_overview_translate_candidates(include_done=True) if i > after)
    people = (await repo.list_protected_names())[0] if ids else []
    known = await asyncio.to_thread(KnownNames.of, (people, [], []))
    queued = 0
    for batch in _batches(ids):
        actors = await repo.get_actors(batch)
        rows = await repo.live_overview_translations(actors)
        aliases = await repo.get_actor_aliases_map(batch)
        texts: list[_ActorText] = []
        for actor in actors:
            actor_id, source = actor.id, overview_source(actor)
            if actor_id is None or source is None or (row := rows.get(actor_id)) is None:
                continue
            if row.source_hash == source_hash(actor.overview) and row.status is OverviewTranslationStatus.OK:
                shown = row.translated_text or ""
                texts.append((actor_id, actor.name, aliases.get(actor_id, []), source.text, shown))
        if bad := await asyncio.to_thread(_rewritten_actors, texts, known):
            payload = ActorOverviewTranslatePayload(actor_ids=sorted(bad), force=True, keep_taglines=True, retried=1)
            await repo.create_task(TaskType.ACTOR_OVERVIEW_TRANSLATE, payload, priority=RETRY_PRIORITY)
            queued += len(bad)
        await _mark(store, f"{NAME_COUNT_ID}/actors/{batch[-1]}")
    return queued


def _misjudged(actor: Actor, row: ActorOverviewTranslation) -> bool:
    source = overview_source(actor)
    if source is None or source.kind == "manual" or row.status is OverviewTranslationStatus.OK:
        return False
    if row.source_lang != source.lang and source.lang in ("en", "zh"):  # 这次改判只改出这两种
        return True
    # (fork) 记成不用译 (中文) 的, 现在判为日文: 页面上是没译的日文
    if row.status is OverviewTranslationStatus.SKIPPED and row.source_lang == "zh" and source.lang == "ja":
        return True
    return row.status is OverviewTranslationStatus.FAILED and row.error_kind == str(
        TranslationFailureKind.INVALID_OUTPUT
    )


async def _queue_misjudged(repo: Repository) -> int:
    """语言判定改过后, 受影响的演员简介排队重译. 返回排了几个演员."""
    bad: list[int] = []
    for batch in _batches(await repo.list_overview_translate_candidates(include_done=True)):
        actors = await repo.get_actors(batch)
        rows = await repo.live_overview_translations(actors)
        bad += [a.id for a in actors if a.id is not None and (row := rows.get(a.id)) and _misjudged(a, row)]
    bad.sort()
    for start in range(0, len(bad), OVERVIEW_TRANSLATE_MAX_IDS):
        # force: 记成 skipped 的不在补译口径里. 改判的只是简介, 译好的一句话介绍不动
        payload = ActorOverviewTranslatePayload(
            actor_ids=bad[start : start + OVERVIEW_TRANSLATE_MAX_IDS], force=True, keep_taglines=True
        )
        await repo.create_task(TaskType.ACTOR_OVERVIEW_TRANSLATE, payload, priority=RETRY_PRIORITY)
    return len(bad)


async def _queue_failed_taglines(repo: Repository) -> int:
    """没译成的一句话介绍排队再看一遍. 不 force: 这些演员已经译好的简介与介绍不动. 返回排了几个演员."""
    ids = await repo.reopen_tagline_failures(str(TranslationFailureKind.INVALID_OUTPUT))
    for start in range(0, len(ids), OVERVIEW_TRANSLATE_MAX_IDS):
        payload = ActorOverviewTranslatePayload(actor_ids=ids[start : start + OVERVIEW_TRANSLATE_MAX_IDS])
        await repo.create_task(TaskType.ACTOR_OVERVIEW_TRANSLATE, payload, priority=RETRY_PRIORITY)
    return len(ids)


async def rejudge_translations(
    repo: Repository,
    store: LineageStore,
    hot: HotSettings,
    ready: Callable[[], Awaitable[bool]] | None = None,
) -> None:
    """跑过一次就不再跑; ``ready`` 为假 (规则重跑还没做完) 时等着. 失败只记日志, 下次启动从记下的进度接着做."""
    try:
        if ENTITY_REPAIR_ID not in await rerun_rule_ids(store) and await repo.has_live_metadata():
            repaired = await repair_plot_entities(repo)
            await _mark(store, ENTITY_REPAIR_ID)
            logger.info("plot entities repaired", films=repaired)
    except Exception as exc:
        logger.warning("plot entity repair failed", exc_info=True)
        failures.note("translation_rejudge", "简介实体修复没做成", exc, threshold=1, hint=failures.NEXT_START)
    target = hot.scraping.field_language.get(MetadataField.PLOT)
    if target is None or not hot.llm.enabled or not hot.llm.api_key:
        return
    try:
        finished = {REJUDGE_ID, LANGUAGE_ID, NAME_COUNT_ID}
        if finished <= await rerun_rule_ids(store) or not await repo.has_live_metadata():
            return
        while ready is not None and not await ready():
            await asyncio.sleep(_WAIT_SECONDS)
        done = await rerun_rule_ids(store)
        translating = MetadataField.PLOT in hot.llm.translate_fields
        if REJUDGE_ID in done:  # 整库重判做过了: 只补语言判定改过的那部分
            if translating and LANGUAGE_ID not in done:
                queued = await _queue_misjudged(repo)
                taglines = await _queue_failed_taglines(repo)
                await _mark(store, LANGUAGE_ID)
                logger.info("misjudged actor overviews queued", actors=queued, tagline_actors=taglines)
            if translating and NAME_COUNT_ID not in done:
                films = await _queue_films(repo, store, target, done, NAME_COUNT_ID)
                actors = await _queue_rewritten_actors(repo, store, target, done)
                await _mark(store, NAME_COUNT_ID)
                logger.info("rewritten names queued", films_queued=films, actors_queued=actors)
            return
        if not translating:  # 重判没做, 不记 REJUDGE_ID: 以后开了简介翻译还要整库重判
            if RELINK_ID not in done:
                linked = await relink_translation_records(repo, store)
                await _mark(store, RELINK_ID)
                logger.info("translation records relinked", records_linked=linked)
            return
        linked = await relink_translation_records(repo, store)
        # 整库重判最后那条补译任务会带上它们
        await repo.reopen_tagline_failures(str(TranslationFailureKind.INVALID_OUTPUT))
        films = await _queue_films(repo, store, target, done)
        actors = await _queue_actors(repo, store, target, done)
        await _mark(store, REJUDGE_ID)
        await _mark(store, LANGUAGE_ID)  # 整库重判已经包含没有译文的记录
        await _mark(store, NAME_COUNT_ID)  # 也已经按次数查过名字
        logger.info("translations rejudged", films_queued=films, actors_queued=actors, records_linked=linked)
    except Exception as exc:
        logger.warning("translation rejudge failed", exc_info=True)
        failures.note("translation_rejudge", "译文重判没做成", exc, threshold=1, hint=failures.NEXT_START)
