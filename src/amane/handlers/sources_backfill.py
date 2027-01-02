"""SOURCES_BACKFILL: 把现有 ``metadata.raw`` 的每份站点快照与第 0 期归档补进第一层来源库 (``sources.db``).

只读主库与 jsonl, 只写 ``sources.db``; 可取消、可重跑 (幂等: 重跑不多出行). 抓取时间怎么补、取代关系怎么写见
``sources/backfill.py`` 的模块说明. SCRAPE 记录是补抓取时间的依据: 批量「清除已完成」只在全范围回填做过之前保留来源库启用前的
SCRAPE / ACTOR_SCRAPE 记录 (``db/repos/tasks.py::retained_scrapes``); 启用后的刮削已实时写进来源库, 不靠任务记录. 可选步骤: ``read_nfo_files`` (读磁盘旧 NFO) 与 ``r18dev_recheck`` (重查本机镜像库), 都默认关.
回填前先对 ``sources.db`` 做一次在线备份 (新文件, 不动原库).
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ..aggregate.edition_decision import EditionTolerance  # (fork)
from ..aggregate.engine import aggregate, compile_priority
from ..aggregate.models import FetchAttempt, SiteObservation
from ..config import VideoInfoConfig
from ..crawlers.hint import can_distinguish
from ..crawlers.models import FileDuration, SearchHint, SearchQuery
from ..crawlers.sites.local_nfo import find_legacy_nfo, is_own_output, nfo_source_page, parse_nfo
from ..db.raw_archive import ARCHIVE_DIRNAME, payload_sha256
from ..db.repos.sources_backfill import RecheckContext
from ..db.sqlite_migrate import BACKUP_DIRNAME, backup_sqlite_database
from ..enums import Language, MetadataField, SiteName
from ..sources import runtime as sources_runtime
from ..sources.backfill import (
    DOWNLOAD_TASK_TYPES,
    BackfillCounts,
    BackfillItem,
    ResourceBackfillItem,
    ScrapeRecord,
    TaskWindowIndex,
    UrlSubjects,
    detail_url_of,
    infer_fetch_time,
    item_from_archive_row,
    read_archive_rows,
    resource_items,
    scrape_record_from_task,
    task_window_from_task,
    window_subject,
    write_resource_fetches,
    write_snapshots,
)
from ..sources.store import RESOURCE_FETCHES, SNAPSHOTS
from .models import SourcesBackfillPayload, SourcesBackfillResult
from .protocol import TaskHandler, TaskResult

if TYPE_CHECKING:
    from ..crawlers.factory import CrawlerFactory
    from ..db.repository import Repository
    from ..parsing.generated_tags import NfoTagRules
    from ..sources.store import SourcesStore
    from .hot_source import HotSource

logger = structlog.get_logger()

__all__ = ["SourcesBackfillHandler"]

_PAGE = 200
_TASK_PAGE = 500
_BACKUP_KEEP = 5
_ARCHIVE_BATCH = _PAGE * 5
NFO_SOURCE = SiteName.LOCAL_NFO.value
_R18_KEY_LANGUAGES = {"r18dev:jp": Language.JP, "r18dev:zh_cn": Language.ZH_CN}


def site_selected(site_key: str, wanted: Collection[str]) -> bool:
    """``wanted`` 为空表示全部; 否则站点键完全相同, 或站名 (冒号前的部分) 与某个条目相同."""
    return not wanted or site_key in wanted or site_key.split(":", 1)[0] in wanted


def _content_id(payload: object) -> str | None:
    """r18dev 快照里的内容 id (``external_id``, 是镜像库里那一行的 ``content_id``)."""
    value = payload.get("external_id") if isinstance(payload, dict) else None
    return str(value).lower() if value else None


def _has_edition_info(raw: Mapping[str, object]) -> bool:
    """库里 r18dev 快照带版本信息 (``edition`` 或非空的 ``edition_candidates``): 说明它是日常刮削按片长重选出的特典 / 分割版 (或带同号别版的候选),
    精确查拿到的行不会再重算这些信息, 写回会把它们丢掉; 这样的片不走精确查, 退回按番号查并带片长 (与日常刮削一样重选)."""
    return any(
        isinstance(payload, dict) and (payload.get("edition") or payload.get("edition_candidates"))
        for key, payload in raw.items()
        if key in _R18_KEY_LANGUAGES
    )


def _lost_edition_info(stored: object, observed: object) -> bool:
    """库里快照有 ``edition`` / ``edition_candidates``、新观测对应项却是空的."""
    if not isinstance(stored, dict) or not isinstance(observed, dict):
        return False
    return any(stored.get(key) and not observed.get(key) for key in ("edition", "edition_candidates"))


def _same_edition(stored: object, observed: object, *, variant: str = "") -> bool:
    """库里 raw 快照与这次查到的是不是同一版: 两边都有内容 id 且不同才算「另一版」; 任何一边缺内容 id 无从比较, 普通片按同一版算,
    但带 ``variant`` 的片 (特典 / 另一版) 比不了就不能认定是同一版 (番号查询默认落在基础版上)."""
    before, now = _content_id(stored), _content_id(observed)
    if before is None or now is None:
        return not variant
    return before == now


def _count_failed(result: SourcesBackfillResult) -> None:
    """(fork) 有一部片的观测没写进来源库."""
    result.failed_writes += 1


class SourcesBackfillHandler(TaskHandler[SourcesBackfillPayload, SourcesBackfillResult]):
    def __init__(
        self,
        repo: Repository,
        *,
        data_dir: Path | None,
        nfo_tag_rules: Sequence[NfoTagRules] = (),
        factory: CrawlerFactory | None = None,
        hot_source: HotSource | None = None,
    ) -> None:
        super().__init__(payload_t=SourcesBackfillPayload, result_t=SourcesBackfillResult)
        self._hot_source = hot_source
        self._result: SourcesBackfillResult | None = None
        """本次 (或最近一次) 运行的结果; 取消 / 崩溃 / 关停时 ``failure_result`` 据此交回, 续跑游标不丢. 任务并发上限 1, 不会串."""
        self._repo = repo
        self._data_dir = data_dir
        self._nfo_tag_rules = nfo_tag_rules
        self._factory = factory

    async def _read_nfo_files(
        self, store: SourcesStore, payload: SourcesBackfillPayload, result: SourcesBackfillResult
    ) -> None:
        """可选步骤: 对有绑定文件的片读磁盘上的旧 NFO (只读), 记一次真实观测 (``backfill_file``, 时间就是读取时刻).
        解析结果与 raw 的 ``local_nfo`` 一致落 seen 行, 不一致追加新快照; 库根不可达的库整库跳过并计数."""
        reachable: dict[int, bool] = {}
        interval = 1.0 / payload.max_per_second
        after = payload.nfo_after_id or payload.after_id
        result.nfo_last_id = after
        while True:
            page = await self._repo.list_backfill_metadata(after, _PAGE, payload.metadata_ids)
            if not page:
                return
            after = page[-1].id
            for row in page:
                result.nfo_last_id = row.id
                stored = row.raw.get(NFO_SOURCE)
                for media in await self._repo.get_media_by_metadata_id(row.id):
                    root_ok = reachable.get(media.library_id)
                    if root_ok is None:
                        library = await self._repo.get_library(media.library_id)
                        root_ok = library is not None and await asyncio.to_thread(Path(library.path).is_dir)
                        reachable[media.library_id] = root_ok
                        if not root_ok:
                            result.unreachable_roots += 1
                    if not root_ok:
                        continue
                    await asyncio.sleep(interval)
                    read_at = datetime.now(UTC)
                    try:
                        found = await find_legacy_nfo(Path(media.path), row.number)
                    except OSError as exc:  # (fork) 读不出单独计数, 不算「没有旧 NFO」
                        logger.warning("legacy nfo unreadable", path=media.path, error=str(exc))
                        result.nfo_unreadable += 1
                        continue
                    parsed = parse_nfo(found.content, row.number, tag_rules=self._nfo_tag_rules) if found else None
                    if found is None or parsed is None:
                        result.nfo_missing += 1
                        continue
                    nfo = parsed.model_dump()
                    if await is_own_output(found):
                        # Amane 自己写的 NFO 不是外部来源: 不记旧 NFO 快照, 只留一条尝试
                        result.nfo_own_output += 1
                        await store.record_observations(
                            on_error=lambda _exc: _count_failed(result),
                            subject_kind="movie",
                            subject_key=row.number,
                            observations=[],
                            attempts=[
                                FetchAttempt(key=NFO_SOURCE, outcome="miss", fetched_at=read_at, reason="own_output")
                            ],
                            metadata_id=row.id,
                            source="backfill_file",
                        )
                        break
                    result.nfo_files_read += 1
                    if isinstance(stored, dict) and payload_sha256(stored) == payload_sha256(nfo):
                        result.nfo_same += 1
                    else:
                        result.nfo_changed += 1
                    await store.record_observations(
                        on_error=lambda _exc: _count_failed(result),
                        subject_kind="movie",
                        subject_key=row.number,
                        observations=[
                            SiteObservation(
                                key=NFO_SOURCE,
                                payload=nfo,
                                detail_url=parsed.source_url,
                                fetched_at=read_at,
                                pages=[nfo_source_page(found, fetched_at=read_at)],
                            )
                        ],
                        metadata_id=row.id,
                        source="backfill_file",
                        note="回填: 读磁盘上的旧 NFO",
                    )
                    break  # 一部片读到一份就够
            await self.report_progress(result.nfo_files_read + result.nfo_missing, 0, "nfo_files")

    async def _recheck_query(
        self,
        metadata_id: int,
        number: str,
        context: RecheckContext | None,
        video_info: VideoInfoConfig,
        *,
        exact_content_id: str | None = None,
    ) -> SearchQuery:
        """按日常刮削的方式构造查询 (``ScrapeHandler._identify`` / ``_build_hint``): 提示只在同号有多个条目时才建 (年份取 variant 是四位年份时的 variant,
        否则取发行日期, 再加条目已有的片商 / 发行商 / 演员 / 标题); 其它情况没有提示. 片长任何时候都带 (取自绑定的媒体文件, 同号异片时据此挑对的那部).
        ``exact_content_id`` 给出时只按库里快照的 content_id 精确查 (就是库里那一版, 不带提示、不过年份核对), 仍带片长供版本重选."""
        seconds: float | None = None
        for media in await self._repo.get_media_by_metadata_id(metadata_id):
            if media.id is not None:
                seconds = await self._repo.copy_duration(media.id)
                if seconds:
                    break
        duration = (
            FileDuration(seconds, video_info.duration_tolerance_percent, video_info.duration_tolerance_minutes)
            if seconds
            else None
        )
        if exact_content_id is not None:
            return SearchQuery(number, known_ids={SiteName.R18DEV.value: exact_content_id}, file_duration=duration)
        hint: SearchHint | None = None
        if context is not None and len(await self._repo.list_metadata_by_number(number)) > 1:
            year = int(context.variant) if context.variant.isdigit() and len(context.variant) == 4 else None
            if year is None and context.release and context.release[:4].isdigit():
                year = int(context.release[:4])
            built = SearchHint(
                year=year,
                studio=context.studio,
                publisher=context.publisher,
                actors=context.actors,
                title=context.title,
            )
            hint = None if built.is_empty else built
        return SearchQuery(number, hint=hint, file_duration=duration)

    async def _r18dev_recheck(
        self, store: SourcesStore, payload: SourcesBackfillPayload, result: SourcesBackfillResult
    ) -> str | None:
        """可选步骤: 对 raw 里有 ``r18dev:*`` 的片重查本机镜像库 (不联网), 把这次查询记成一次真实观测 (``r18dev_recheck``):
        内容一致落 seen 加库版本, 不一致追加新快照. 12-13 以前存量当时是哪一版库补不出来, 这里记的是「此刻」的版本."""
        if self._factory is None:
            return None
        crawlers = await self._factory.get_crawlers([SiteName.R18DEV.value])
        if SiteName.R18DEV.value not in crawlers:
            return None
        priority = compile_priority([SiteName.R18DEV], {}, {})
        video_info = self._hot_source.hot().video_info if self._hot_source is not None else VideoInfoConfig()
        after = payload.r18dev_after_id or payload.after_id
        result.r18dev_last_id = after
        while True:
            page = await self._repo.list_backfill_metadata(after, _PAGE, payload.metadata_ids)
            if not page:
                return None
            after = page[-1].id
            context = await self._repo.recheck_context([row.id for row in page])
            for row in page:
                done_id, result.r18dev_last_id = result.r18dev_last_id, row.id
                variant = context[row.id].variant if row.id in context else ""
                langs = {
                    _R18_KEY_LANGUAGES[k]
                    for k in row.raw
                    if k in _R18_KEY_LANGUAGES and site_selected(k, payload.site_keys)
                }
                if not langs:
                    continue
                field_language = (
                    {MetadataField.TITLE: Language.JP, MetadataField.PLOT: Language.ZH_CN}
                    if langs == {Language.JP, Language.ZH_CN}
                    else {MetadataField.TITLE: next(iter(langs))}
                )
                stored_cid = next(
                    (c for c in (_content_id(row.raw.get(k)) for k in sorted(row.raw) if k in _R18_KEY_LANGUAGES) if c),
                    None,
                )
                observations: list[SiteObservation] = []
                has_edition = _has_edition_info(row.raw)
                ambiguous = False
                found = None
                for exact in (stored_cid, None) if stored_cid is not None and not has_edition else (None,):
                    # 库里快照有 content_id 先按它精确查 (查到就是库里那一版); 查不到再退回按番号查 (带与日常刮削一致的提示) 与版本比对
                    query = await self._recheck_query(
                        row.id, row.number, context.get(row.id), video_info, exact_content_id=exact
                    )
                    if (
                        exact is None
                        and len(await self._repo.list_metadata_by_number(row.number)) > 1
                        and (query.hint is None or not can_distinguish(query.hint))
                    ):
                        # 同号有兄弟条目却拿不出区分这一部片的线索: 与日常刮削一样不采用站点结果 (按番号查到的可能是兄弟条目那一部)
                        ambiguous = True
                        observations = []
                        break
                    found = await aggregate(
                        query,
                        crawlers,
                        priority,
                        field_language,
                        None,
                        multi_lang_sites=frozenset({SiteName.R18DEV}),
                        edition_tolerance=EditionTolerance.from_settings(video_info),  # (fork) 与其它处同一容差
                    )
                    observations = [
                        o
                        for o in found.observations
                        if o.key.startswith(SiteName.R18DEV.value) and site_selected(o.key, payload.site_keys)
                    ]
                    if observations:
                        if exact is not None:
                            result.r18dev_exact_hits += 1
                        break
                if (
                    not observations
                    and found is not None
                    and any(a.outcome == "error" and a.key.startswith(SiteName.R18DEV.value) for a in found.attempts)
                ):
                    # (fork) 镜像库读不出是没取到, 不能记成「镜像里没有」; 停在这里, 连上后从这一部接着跑
                    result.r18dev_last_id = done_id
                    return f"r18 镜像库读取失败, 重查中止; 恢复后用 r18dev_after_id={done_id} 接着跑"
                result.r18dev_rechecked += 1
                if not observations and ambiguous:
                    result.r18dev_hint_ambiguous += 1
                    await store.record_observations(
                        on_error=lambda _exc: _count_failed(result),
                        subject_kind="movie",
                        subject_key=row.number,
                        observations=[],
                        attempts=[
                            FetchAttempt(
                                key=SiteName.R18DEV.value,
                                outcome="miss",
                                fetched_at=datetime.now(UTC),
                                reason="hint_ambiguous",
                            )
                        ],
                        metadata_id=row.id,
                        source="r18dev_recheck",
                    )
                    continue
                if not observations:
                    assert found is not None
                    # 被线索冲突丢掉的 (镜像里有, 但与提示不是同一部片) 与镜像里确实没有分开记
                    dropped = any(
                        a.outcome == "clue_mismatch" and a.key.startswith(SiteName.R18DEV.value) for a in found.attempts
                    )
                    if dropped:
                        result.r18dev_hint_conflict += 1
                    else:
                        result.r18dev_recheck_missing += 1
                    attempt = FetchAttempt(
                        key=SiteName.R18DEV.value,
                        outcome="miss",
                        fetched_at=datetime.now(UTC),
                        reason="hint_conflict" if dropped else "r18dev_not_in_mirror",
                    )
                    await store.record_observations(
                        on_error=lambda _exc: _count_failed(result),
                        subject_kind="movie",
                        subject_key=row.number,
                        observations=[],
                        attempts=[attempt],
                        metadata_id=row.id,
                        source="r18dev_recheck",
                    )
                    continue
                matching = [o for o in observations if _same_edition(row.raw.get(o.key), o.payload, variant=variant)]
                if (
                    has_edition
                    and matching
                    and any(_lost_edition_info(row.raw.get(o.key), o.payload) for o in matching)
                ):
                    # 库里快照有版本信息、这次的新观测没有 (拿不到片长就重选不到特典 / 分割版, 落回同一个 cid 的普通写法): 写进去会替换掉带版本信息的旧行
                    result.r18dev_edition_info_lost += 1
                    await store.record_observations(
                        on_error=lambda _exc: _count_failed(result),
                        subject_kind="movie",
                        subject_key=row.number,
                        observations=[],
                        attempts=[
                            FetchAttempt(
                                key=SiteName.R18DEV.value,
                                outcome="miss",
                                fetched_at=datetime.now(UTC),
                                reason="edition_info_lost",
                            )
                        ],
                        metadata_id=row.id,
                        source="r18dev_recheck",
                    )
                    continue
                if len(matching) < len(observations):
                    # 查到的是同号的另一版 (特典 / 重发 / 另一个条目): 不能当成这部片的当前快照写进去
                    result.r18dev_edition_mismatch += 1
                    await store.record_observations(
                        on_error=lambda _exc: _count_failed(result),
                        subject_kind="movie",
                        subject_key=row.number,
                        observations=[],
                        attempts=[
                            FetchAttempt(
                                key=SiteName.R18DEV.value,
                                outcome="miss",
                                fetched_at=datetime.now(UTC),
                                reason="edition_mismatch",
                            )
                        ],
                        metadata_id=row.id,
                        source="r18dev_recheck",
                    )
                if not matching:
                    continue
                await store.record_observations(
                    on_error=lambda _exc: _count_failed(result),
                    subject_kind="movie",
                    subject_key=row.number,
                    observations=matching,
                    metadata_id=row.id,
                    source="r18dev_recheck",
                    note="回填: 重查本机 r18dev 镜像库",
                )
            await self.report_progress(result.r18dev_rechecked, 0, "r18dev_recheck")

    async def _scrape_index(self, result: SourcesBackfillResult) -> dict[int, list[ScrapeRecord]]:
        index: dict[int, list[ScrapeRecord]] = {}
        after = 0
        while True:
            page = await self._repo.list_done_scrape_tasks(after, _TASK_PAGE)
            if not page:
                return index
            for task in page:
                parsed = scrape_record_from_task(task.id, task.created_at, task.started_at, task.payload, task.result)
                if parsed is not None:
                    index.setdefault(parsed[0], []).append(parsed[1])
                result.scrape_tasks += 1
            after = page[-1].id

    async def _task_windows(self) -> TaskWindowIndex:
        windows = []
        after = 0
        while True:
            page = await self._repo.list_done_task_windows(after, _TASK_PAGE, DOWNLOAD_TASK_TYPES)
            if not page:
                return TaskWindowIndex(windows)
            for task in page:
                window = task_window_from_task(
                    task.id, task.started_at, task.finished_at, window_subject(task.type, task.result)
                )
                if window is not None:
                    windows.append(window)
            after = page[-1].id

    async def _actor_urls(self, urls: UrlSubjects) -> None:
        after = 0
        while True:
            page = await self._repo.list_backfill_actors(after, _PAGE)
            if not page:
                return
            for actor in page:
                urls.add_snapshots("actor", actor.id, actor.raw, key=str(actor.id))
            after = page[-1].id

    async def _resource_urls(self) -> set[str]:
        """``resources`` 表里的全部网址 (只读一遍, 给 ``UrlSubjects`` 当「要登记哪些网址」用, 快照里别的网址不占内存)."""
        wanted: set[str] = set()
        after = 0
        while True:
            page = await self._repo.list_backfill_resources(after, _PAGE)
            if not page:
                return wanted
            wanted.update(row.url for row in page)
            after = page[-1].id

    async def _backfill_resources(self, store: SourcesStore, result: SourcesBackfillResult, urls: UrlSubjects) -> None:
        """每行 ``resources`` 补下载记录 (当前版本 / 历史版本 / 取回原图); 规则见 ``sources.backfill.resource_items``."""
        windows = await self._task_windows()
        await self._actor_urls(urls)
        total = await self._repo.count_resource_rows()
        await self.report_progress(0, total, "resources")
        counts = BackfillCounts()
        after = 0
        done = 0
        while True:
            page = await self._repo.list_backfill_resources(after, _PAGE)
            if not page:
                break
            batch: list[ResourceBackfillItem] = []
            for row in page:
                batch.extend(
                    resource_items(
                        url=row.url,
                        content_hash=row.content_hash,
                        size=row.size,
                        mime_type=row.mime_type,
                        meta=row.meta,
                        downloaded_at=row.downloaded_at,
                        windows=windows,
                        subjects=urls.of(row.url),
                        owner=urls.unique(row.url),
                    )
                )
            result.resource_rows_seen += len(batch)
            counts.add(await write_resource_fetches(store, batch))
            result.resources_scanned += len(page)
            after = page[-1].id
            done += len(page)
            await self.report_progress(done, total, "resources")
        result.resource_written = counts.total_written
        result.resource_written_by_basis = dict(sorted(counts.written.items()))
        result.resource_duplicates = counts.duplicates
        conn = await store.connection()
        async with conn.execute(f"SELECT time_basis, COUNT(*) FROM {RESOURCE_FETCHES} GROUP BY time_basis") as cur:
            result.resource_totals_by_basis = {str(basis): int(count) for basis, count in await cur.fetchall()}

    def failure_result(self, payload: SourcesBackfillPayload) -> SourcesBackfillResult | None:
        """取消 / 崩溃 / 关停时交回已攒下的结果 (含两个续跑游标 ``nfo_last_id`` / ``r18dev_last_id``); 已写进来源库的行本来就不会丢."""
        return self._result

    async def handle(self, payload: SourcesBackfillPayload) -> TaskResult[SourcesBackfillResult]:
        store = sources_runtime.get_store()
        if store is None:
            return TaskResult(False, error="来源库未启用")
        result = SourcesBackfillResult()
        self._result = result
        totals = BackfillCounts()

        if self._data_dir is not None:
            backup = await asyncio.to_thread(
                backup_sqlite_database,
                Path(store.path),
                dest_dir=self._data_dir / BACKUP_DIRNAME,
                keep=_BACKUP_KEEP,
                label="sources-backfill",
            )
            result.backup = str(backup) if backup is not None else None

        index = await self._scrape_index(result)
        url_subjects = UrlSubjects(await self._resource_urls())
        wanted_ids = set(payload.metadata_ids)
        total = len(wanted_ids) if wanted_ids else await self._repo.count_metadata_rows()
        await self.report_progress(0, total, "metadata")
        after = 0
        done = 0
        while True:
            page = await self._repo.list_backfill_metadata(after, _PAGE, wanted_ids)
            if not page:
                break
            items: list[BackfillItem] = []
            stages = await self._repo.legacy_nfo_stages([row.id for row in page])
            for row in page:
                records = index.get(row.id, [])
                url_subjects.add_snapshots("movie", row.id, row.raw, key=row.number)
                for site_key, snapshot in row.raw.items():
                    if not isinstance(snapshot, dict) or not site_selected(site_key, payload.site_keys):
                        continue
                    result.snapshots_seen += 1
                    when = infer_fetch_time(records, site_key, snapshot, row.updated_at, stages.get(row.id))
                    items.append(
                        BackfillItem(
                            subject_kind="movie",
                            subject_key=row.number,
                            site_key=site_key,
                            payload=snapshot,
                            fetched_at=when.fetched_at,
                            time_basis=when.time_basis,
                            metadata_id=row.id,
                            task_id=when.task_id,
                            note=when.note,
                            detail_url=detail_url_of(snapshot),
                        )
                    )
            totals.add(await write_snapshots(store, items))
            result.metadata_scanned += len(page)
            after = page[-1].id
            done += len(page)
            await self.report_progress(done, total, "metadata")

        await self.report_progress(0, 0, "archive")
        archive_dir = (
            self._data_dir / ARCHIVE_DIRNAME if self._data_dir is not None and payload.include_archive else None
        )
        if archive_dir is not None:
            files: set[str] = set()
            lines = read_archive_rows(archive_dir)
            try:
                while True:
                    # 读 jsonl 是阻塞 IO, 一批一批放进线程里读, 不堵事件循环
                    chunk = await asyncio.to_thread(lambda: list(islice(lines, _ARCHIVE_BATCH)))
                    if not chunk:
                        break
                    batch: list[BackfillItem] = []
                    for name, _line, row in chunk:
                        files.add(name)
                        result.archive_rows += 1
                        item = item_from_archive_row(row)
                        if item is None:
                            result.archive_skipped += 1
                            continue
                        if not site_selected(item.site_key, payload.site_keys):
                            continue
                        if wanted_ids and item.metadata_id not in wanted_ids:
                            continue
                        batch.append(item)
                    totals.add(await write_snapshots(store, batch))
            finally:
                try:
                    lines.close()
                except ValueError:
                    # 生成器还在另一个线程里跑 (取消时放进线程的读取还没返回): 关不掉就算了, 不能盖掉正在传播的取消异常
                    logger.warning("sources backfill: archive reader still busy while closing")
            result.archive_files = len(files)

        if payload.include_resources and not wanted_ids:
            await self._backfill_resources(store, result, url_subjects)
        if payload.read_nfo_files and site_selected(NFO_SOURCE, payload.site_keys):
            await self._read_nfo_files(store, payload, result)
        mirror_error = None  # (fork)
        if payload.r18dev_recheck:
            mirror_error = await self._r18dev_recheck(store, payload, result)

        result.snapshots_empty = totals.empty
        result.duplicates = totals.duplicates
        result.written = totals.total_written
        result.written_by_basis = dict(sorted(totals.written.items()))
        conn = await store.connection()
        async with conn.execute(f"SELECT time_basis, COUNT(*) FROM {SNAPSHOTS} GROUP BY time_basis") as cur:
            result.totals_by_basis = {str(basis): int(count) for basis, count in await cur.fetchall()}
        logger.info(
            "sources backfill completed",
            metadata=result.metadata_scanned,
            snapshots=result.snapshots_seen,
            written=result.written,
            duplicates=result.duplicates,
            archive_rows=result.archive_rows,
            failed_writes=result.failed_writes,
        )
        if result.failed_writes:  # (fork) 没写进去的不算补上
            return TaskResult(
                False, result=result, error=f"有 {result.failed_writes} 次没写进来源库, 处理好磁盘后重跑即可补上"
            )
        if mirror_error is not None:  # (fork)
            return TaskResult(False, result=result, error=mirror_error)
        return TaskResult(True, result=result)
