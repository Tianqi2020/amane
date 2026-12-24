"""(fork) 存量译文按现行的译后检查重判一遍, 只有不合格的排队重译; 顺带补上断掉的译文记录.

启动后跑一次 (``lineage/rule_reruns.py`` 里记 ``REJUDGE_ID``, 检查规则再改时换一个编号). 合格的一个字不动; 重译排在队尾,
新译文不比库里的好就留库里的 (``handlers/scrape.py`` / ``actor_overview_translate.py``). 翻译没启用时不跑、不记.

- 影片: 现行简介对照来源快照的原文; 没有原文可对的 (旧 NFO 来的) 只查译文本身. 暂停处理的片不看.
- 演员: 现行简介的译文; 中文简介里整句没译的日文也算.
- 译文记录: 现行简介是某条已作废记录清理过的样子时, 补一条接替记录 (只补记录, 不改文字).
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import structlog

from .. import failures
from ..db.actor_overview import overview_source, source_hash
from ..db.models import OverviewTranslationStatus, TaskType
from ..enums import Language, MetadataField
from ..lineage.rule_reruns import mark_rerun, rerun_rule_ids
from ..lineage.store import TRANSLATIONS
from ..lineage.translation_link import carried_by, successor_row
from ..llm.translation_check import check_translation
from ..utils.text import strip_promo_boilerplate
from .legacy_nfo import NFO_SOURCE
from .models import ActorOverviewTranslatePayload, CacheKind, ScrapePart, ScrapePayload
from .translate_terms import actor_terms, film_terms
from .translation_retry import RETRY_PRIORITY

if TYPE_CHECKING:
    from collections.abc import Sequence

    from ..config import HotSettings
    from ..db.models import Metadata
    from ..db.repository import Repository
    from ..lineage.store import LineageStore

logger = structlog.get_logger()

__all__ = ["REJUDGE_ID", "film_has_problems", "rejudge_translations", "relink_translation_records"]

REJUDGE_ID = "translation-check-1"
_ACTOR_BATCH = 200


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


def film_has_problems(meta: Metadata, unmasked: Sequence[tuple[str, str]], target: Language) -> bool:
    plot = (meta.plot or "").strip()
    if not plot:
        return False
    source = _source_plot(meta, unmasked).strip() or plot
    required = film_terms([*meta.actors], [*meta.directors], [], [], source)[0]
    return bool(check_translation(plot, source, target, required))


async def relink_translation_records(repo: Repository, store: LineageStore) -> int:
    """现行简介对得上、但已标作废且没有接替的译文记录: 补一条接替记录. 返回补的条数."""
    history: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in await store.rows(TRANSLATIONS, {"field": str(MetadataField.PLOT)}, current=False):
        history.setdefault((str(row["number"]), str(row["variant"] or "")), []).append(row)
    items: list[tuple[str, str, str, list[dict[str, Any]], str | None]] = []
    for meta_id in await repo.live_metadata_ids():
        meta = await repo.get_metadata(meta_id)
        if meta is None or not meta.plot:
            continue
        rows = history.get((meta.number, meta.variant or ""), [])
        if not rows or any(r["superseded_by"] is None for r in rows):
            continue
        match = next((r for r in reversed(rows) if carried_by(str(r["output"] or ""), meta.plot)), None)
        if match is not None:
            row = {**successor_row(match, meta.plot), "metadata_id": meta.id}
            items.append((meta.number, meta.variant or "", str(MetadataField.PLOT), [row], "接替清理文字前的记录"))
    if not items:
        return 0
    return sum(await store.record_translation_batch(items, source="relink"))


async def _queue_films(repo: Repository, target: Language) -> int:
    ids = list(await repo.live_metadata_ids())
    held = await repo.held_metadata_ids(ids)
    payloads: list[ScrapePayload] = []
    for meta_id in ids:
        meta = None if meta_id in held else await repo.get_metadata(meta_id)
        if meta is None or not meta.plot:
            continue
        unmasked = [
            (r.original, r.restored) for r in await repo.list_unmask_records(meta_id) if r.field == MetadataField.PLOT
        ]
        if not film_has_problems(meta, unmasked, target):
            continue
        payloads.append(
            ScrapePayload(
                number=meta.number,
                content_type=meta.content_type,
                variant=meta.variant or "",
                use_cache={CacheKind.metadata},
                parts={ScrapePart.translation},
                no_organize=True,
                translation_retry=1,
            )
        )
        await asyncio.sleep(0)
    if payloads:
        await repo.create_tasks(TaskType.SCRAPE, payloads, priority=RETRY_PRIORITY)
    return len(payloads)


async def _queue_actors(repo: Repository, target: Language) -> int:
    known = await repo.list_protected_names()
    bad: list[int] = []
    for actor_id in await repo.list_overview_translate_candidates(include_done=True):
        actor = await repo.get_actor(actor_id)
        source = overview_source(actor) if actor is not None else None
        if actor is None or source is None:
            continue
        row = (await repo.live_overview_translations([actor])).get(actor_id)
        if row is None or row.source_hash != source_hash(actor.overview):
            continue  # 还没译过的由下面的补译处理
        if row.status is OverviewTranslationStatus.OK:
            shown = row.translated_text or ""
        elif row.status is OverviewTranslationStatus.SKIPPED and row.source_lang == "zh":
            shown = source.text
        else:
            bad.append(actor_id)  # 以前没译成的: 换了做法, 再试
            continue
        required = actor_terms(actor.name, await repo.get_actor_aliases(actor_id), source.text, known)[0]
        if check_translation(shown, source.text, target, required):
            bad.append(actor_id)
        await asyncio.sleep(0)
    for start in range(0, len(bad), _ACTOR_BATCH):
        payload = ActorOverviewTranslatePayload(actor_ids=bad[start : start + _ACTOR_BATCH], force=True, retried=1)
        await repo.create_task(TaskType.ACTOR_OVERVIEW_TRANSLATE, payload, priority=RETRY_PRIORITY)
    # 没译过的 (含改判为日文的) 与一句话介绍
    await repo.create_task(TaskType.ACTOR_OVERVIEW_TRANSLATE, ActorOverviewTranslatePayload(), priority=RETRY_PRIORITY)
    return len(bad)


async def rejudge_translations(repo: Repository, store: LineageStore, hot: HotSettings) -> None:
    """跑过一次就不再跑; 失败只记日志, 下次启动重来."""
    target = hot.scraping.field_language.get(MetadataField.PLOT)
    if target is None or not hot.llm.enabled or not hot.llm.api_key:
        return
    try:
        if REJUDGE_ID in await rerun_rule_ids(store) or not await repo.has_live_metadata():
            return
        linked = await relink_translation_records(repo, store)
        films = await _queue_films(repo, target) if MetadataField.PLOT in hot.llm.translate_fields else 0
        actors = await _queue_actors(repo, target) if MetadataField.PLOT in hot.llm.translate_fields else 0
        await mark_rerun(store, [REJUDGE_ID], run_id="", task_id=None)
        logger.info("translations rejudged", films_queued=films, actors_queued=actors, records_linked=linked)
    except Exception as exc:
        logger.warning("translation rejudge failed", exc_info=True)
        failures.note("translation_rejudge", "译文重判没做成", exc, threshold=1, hint=failures.NEXT_START)
