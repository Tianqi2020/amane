"""第一层回填的纯逻辑与写入: 把现有 ``metadata.raw`` 与第 0 期归档 (``archive/raw-snapshots-*.jsonl``) 补进 ``snapshots``.

只读主库与 jsonl, 只写 ``sources.db``; 任务外壳见 ``handlers/sources_backfill.py``.

**怎样知道「哪个任务写了这份快照」** (确定的办法, 不靠猜测, 靠保留下来的 SCRAPE 任务记录):

- 对每部片 (``metadata_id``), 取状态为 DONE 的 SCRAPE 任务里 ``result.metadata_id`` 等于它的那些.
  ``result.outcomes`` 里 ``outcome == "ok"`` 的站 (本次真请求并采用了; ``cache_hit`` 是复用库里旧快照, ``failed`` 没取到),
  以及 ``result.rescue_report`` 里状态为 ``accepted`` / ``unused`` 的兜底站 (真请求拿到了快照, 只是字段用没用上不同;
  ``not_found`` / ``failed`` / ``timeout`` / ``discarded`` / ``skipped`` 没有快照, 不算「真抓到」) 就是这个任务真正抓到的站.
- 一份快照 (``raw[站键]``) 的抓取时间 = **任务号最大**的那个「抓到过该站」的任务的开始时间 (``started_at``, 没有则
  ``created_at``): 之后的任务要么复用缓存、要么失败 (保留旧快照), 都不会改写快照内容, 所以最后一次真抓到的任务就是它的来源.
  ``time_basis = task``, ``task_id`` 填该任务.
- 旧 NFO 快照 (``local_nfo``): 取任务号最大的、带 ``legacy_nfo`` 的 SCRAPE 任务 (载荷 ``legacy_nfo`` 为真或结果带 ``legacy_nfo``
  摘要) 作为「导入它的任务」, 同样用它的开始时间, ``time_basis = import_inferred``.
- 任务记录已被清除时, 取该片刮削来历 (``scrape_provenance``) 里 ``legacy_nfo`` 阶段的 ``at`` 与 ``task_id``, ``time_basis = import_inferred``,
  ``note`` 写「取自刮削来历 legacy_nfo 阶段」.
- 补不出的 (没有这样的任务记录, 任务已被清除; 或快照带 ``_restored_from`` 标记, 是从备份还原的、抓取时间不详):
  用 ``metadata.updated_at``, ``time_basis = import_inferred``, ``note`` 写「无任务记录」.

归档 jsonl 里的行作为「已被取代的旧版本」写入: ``time_basis = archive``, ``fetched_at`` 取 ``archived_at``, ``note`` 记 ``reason``.
哈希一律用现行口径 (``raw_archive.payload_sha256``, 去顶层 ``_`` 标记键) 对 payload 重算, 不信 jsonl 里存的旧哈希.

幂等: 按 ``(site_key, subject_key, payload_sha256, time_basis)`` 去重 (``subject_kind`` 一并比对), 重跑不多出行; 另外非归档的回填行
若内容与同键当前行相同则不写 (实时观测已经记了同一份内容).
归档行若同键历史里已有相同哈希 (任何时间依据的行) 就跳过 (归档的是旧版本, 实时观测或之前的回填已经记过同样内容).
同键的回填行按「归档行在前 (按 archived_at)、现存快照在后」排成链, 每行被后一行取代; ``superseded_at`` 一律不早于该行自己的
``fetched_at`` (取两行抓取时间较晚者; 归档行取它自己的归档时间). 链尾的归档行 ``superseded_by = 0`` (被取代为空: 这个站后来整份没了).
链尾的非归档行遇到同键已有的当前行时:

- 当前行是回填行 (``source = 'backfill'``) 而新项抓取时间更晚: 新项取代它 (和 ``append_row(key=...)`` 一样, 改旧当前行的取代字段), 新项成为当前行;
- 否则 (当前行是实时观测, 或新项不比它新): 新项排在它之前, 被它取代.

每次写完检查这次碰过的行, 违反「``superseded_at`` 不早于 ``fetched_at``」就整批回滚 (``SupersededBeforeFetched``).

**Resource 回填 (``resource_fetches``)**: 主库 ``resources`` 每行 (``derived:`` 与非 http(s) 网址除外) 补下载记录, 规则见 ``resource_items``.
抓取时间怎么定 (``time_basis``): 对每个时刻 (``downloaded_at`` / 历史条目的下载时间 / ``sr_legacy`` 的归档时间), 在 DONE 状态的下载类任务
(``SCRAPE`` / ``RESCRAPE`` / ``ACTOR_SCRAPE`` / ``ORGANIZE`` / ``POSTER_UPSCALE``) 的 ``[started_at, finished_at]`` 窗口里找: **恰好一个**
窗口包含它 -> ``task`` 并填该任务号. 多个窗口重叠 (刮削常常几十个任务并发) 时再按「对象」收窄: 窗口里的 SCRAPE / ACTOR_SCRAPE 任务有它处理的影片 /
演员 (``result.metadata_id`` / ``result.actor_id``), 而 ``metadata.raw`` / ``actors.raw`` 的各站快照里记着这个网址属于哪些影片 / 演员 (原网址在
``poster_urls`` / ``thumb_urls`` / ``trailer_urls`` / ``extrafanart`` / ``image_urls``): 重叠的任务里**恰好一个**的对象引用了这个网址 -> ``task``
(``note`` 记「按对象收窄」); 收窄后仍不是唯一一个 (没有, 或同一对象的多个任务重叠), 或本来没有任何窗口 (任务已被清除 / 时刻不在任何任务里) ->
``import_inferred``, 不填任务号, ``note`` 写原因. 时刻本身缺失时用 ``resources`` 行的 ``downloaded_at`` 兜底.
"""

from __future__ import annotations

import asyncio
import json
from bisect import bisect_right
from collections.abc import Collection, Generator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import TYPE_CHECKING, Any

import structlog

from ..db import raw_archive
from ..lineage import append_only as ao
from ..net.urls import normalize_detail_url
from .resource_context import snapshot_resource_urls
from .store import (
    RESOURCE_FETCHES,
    SNAPSHOTS,
    TIME_BASIS_ARCHIVE,
    TIME_BASIS_IMPORT_INFERRED,
    TIME_BASIS_TASK,
    decode_payload,
    encode_payload,
    is_empty_snapshot,
)

if TYPE_CHECKING:
    from pathlib import Path

    import aiosqlite

    from .store import SourcesStore

logger = structlog.get_logger()

LOCAL_NFO = "local_nfo"
NO_TASK_NOTE = "无任务记录"
RESTORED_NOTE = "无任务记录 (快照是从备份还原的, 抓取时间不详)"
BACKFILL_SOURCE = "backfill"
ARCHIVE_GLOB = "raw-snapshots-*.jsonl"
_SUBJECT_KIND = {"metadata": "movie", "actor": "actor"}
_RESCUE_FETCHED = frozenset({"accepted", "unused"})
"""兜底站的结果里真拿到了快照的两种 (``RescueStatus.ACCEPTED`` / ``UNUSED``)."""


class SupersededBeforeFetched(RuntimeError):
    """回填写出了「被取代时间早于自己抓取时间」的行: 取代关系算错了, 整批回滚."""


@dataclass(frozen=True, slots=True)
class ScrapeRecord:
    """一次 DONE 的 SCRAPE 任务里与回填有关的事实."""

    task_id: int
    at: datetime
    """任务开始时间 (没有则创建时间), UTC."""
    fetched_sites: frozenset[str]
    """本任务真请求并采用 (``outcome == ok``) 或兜底站真拿到快照 (``rescue_report`` 里 accepted / unused) 的站键."""
    legacy_nfo: bool
    """这是旧 NFO 导入任务."""


def scrape_record_from_task(
    task_id: int,
    created_at: datetime,
    started_at: datetime | None,
    payload: Mapping[str, Any] | None,
    result: Mapping[str, Any] | None,
) -> tuple[int, ScrapeRecord] | None:
    """从一条 DONE 的 SCRAPE 任务取回填用的事实; 结果里没有 ``metadata_id`` 返回 ``None``."""
    if not isinstance(result, Mapping) or not result.get("metadata_id"):
        return None
    sites: set[str] = set()
    for outcome in result.get("outcomes") or []:
        if isinstance(outcome, Mapping) and outcome.get("outcome") == "ok" and isinstance(outcome.get("site"), str):
            sites.add(outcome["site"])
    for report in result.get("rescue_report") or []:
        if isinstance(report, Mapping) and report.get("status") in _RESCUE_FETCHED:
            key = report.get("key") or report.get("site")
            if isinstance(key, str):
                sites.add(key)
    legacy = bool((payload or {}).get("legacy_nfo")) or result.get("legacy_nfo") is not None
    moment = started_at or created_at
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return int(result["metadata_id"]), ScrapeRecord(task_id, moment, frozenset(sites), legacy)


@dataclass(frozen=True, slots=True)
class FetchTime:
    fetched_at: datetime
    time_basis: str
    task_id: int | None
    note: str | None


def infer_fetch_time(
    records: Sequence[ScrapeRecord],
    site_key: str,
    snapshot: Mapping[str, Any],
    updated_at: datetime,
    legacy_stage: tuple[datetime, int | None] | None = None,
) -> FetchTime:
    """一份 ``metadata.raw`` 快照的抓取时间, 规则见模块说明. ``records`` 是这部片的全部 DONE SCRAPE 记录 (任意顺序)."""
    fallback = updated_at if updated_at.tzinfo else updated_at.replace(tzinfo=UTC)
    if "_restored_from" in snapshot:
        return FetchTime(fallback, TIME_BASIS_IMPORT_INFERRED, None, RESTORED_NOTE)
    if site_key.split(":", 1)[0] == LOCAL_NFO:
        imports = [r for r in records if r.legacy_nfo]
        if imports:
            latest = max(imports, key=lambda r: r.task_id)
            return FetchTime(
                latest.at, TIME_BASIS_IMPORT_INFERRED, latest.task_id, f"旧 NFO 导入任务 #{latest.task_id}"
            )
        if legacy_stage is not None:  # 任务记录已被清除时, 刮削来历的 legacy_nfo 阶段还记着导入时间
            at, task_id = legacy_stage
            note = "取自刮削来历 legacy_nfo 阶段" + (f" #{task_id}" if task_id is not None else "")
            return FetchTime(at, TIME_BASIS_IMPORT_INFERRED, task_id, note)
    else:
        fetched = [r for r in records if site_key in r.fetched_sites]
        if fetched:
            latest = max(fetched, key=lambda r: r.task_id)
            return FetchTime(latest.at, TIME_BASIS_TASK, latest.task_id, None)
    return FetchTime(fallback, TIME_BASIS_IMPORT_INFERRED, None, NO_TASK_NOTE)


@dataclass(slots=True)
class BackfillItem:
    subject_kind: str
    subject_key: str
    site_key: str
    payload: Mapping[str, Any]
    fetched_at: datetime
    time_basis: str
    metadata_id: int | None = None
    actor_id: int | None = None
    task_id: int | None = None
    note: str | None = None
    detail_url: str = ""

    @property
    def archived(self) -> bool:
        return self.time_basis == TIME_BASIS_ARCHIVE


def detail_url_of(payload: Mapping[str, Any]) -> str:
    """快照里的详情页网址 (``source_url``) 规范化之后的形式 (见 ``normalize_detail_url``), 没有为空串."""
    value = payload.get("source_url")
    return normalize_detail_url(value) if isinstance(value, str) else ""


@dataclass
class BackfillCounts:
    written: dict[str, int] = field(default_factory=dict)
    """本次新写入的行数, 按 ``time_basis``."""
    duplicates: int = 0
    """已有同样 (站, 对象, 哈希, 时间依据) 的行, 或与同键当前行内容相同而没写."""
    empty: int = 0
    """除番号外没有任何字段的空快照, 不当快照写."""

    def add(self, other: BackfillCounts) -> None:
        for basis, count in other.written.items():
            self.written[basis] = self.written.get(basis, 0) + count
        self.duplicates += other.duplicates
        self.empty += other.empty

    @property
    def total_written(self) -> int:
        return sum(self.written.values())


def _utc(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _iso(moment: datetime) -> str:
    return (
        moment.astimezone(UTC).isoformat(timespec="seconds") if moment.tzinfo else moment.isoformat(timespec="seconds")
    )


def _encode_items(items: Sequence[BackfillItem]) -> list[tuple[str, bytes, str] | None]:
    """每项的 ``(sha256, zstd 压缩的规范 JSON, 比较用哈希)``; 空快照为 ``None``. 同步 (压缩吃 CPU), 放进线程里调.

    比较用哈希 (``raw_archive.comparable_sha256``) 只给去重用: ``source_url`` 先规范化, 规范化上线前写下的快照 (网址带跟踪参数) 与
    之后同内容的快照判为同一份; 落库的 ``payload_sha256`` 不变."""
    return [
        None
        if is_empty_snapshot(item.payload)
        else (*encode_payload(item.payload), raw_archive.comparable_sha256(item.payload))
        for item in items
    ]


async def check_superseded_after_fetched(conn: aiosqlite.Connection, ids: Sequence[int]) -> None:
    """不变量: 这次碰过的行, ``superseded_at`` 不早于自己的 ``fetched_at``; 违反就抛 ``SupersededBeforeFetched`` (调用方回滚)."""
    for start in range(0, len(ids), 400):
        chunk = list(ids[start : start + 400])
        async with conn.execute(
            f"SELECT id, fetched_at, superseded_at FROM {SNAPSHOTS} WHERE superseded_at IS NOT NULL "
            f"AND id IN ({','.join('?' * len(chunk))})",
            chunk,
        ) as cur:
            for row_id, fetched_at, superseded_at in await cur.fetchall():
                superseded: datetime = datetime.fromisoformat(superseded_at)
                fetched: datetime = datetime.fromisoformat(fetched_at)
                if superseded < fetched:
                    raise SupersededBeforeFetched(
                        f"快照 {row_id}: superseded_at {superseded_at} 早于 fetched_at {fetched_at}"
                    )


async def write_snapshots(store: SourcesStore, items: Sequence[BackfillItem]) -> BackfillCounts:
    """把一批回填快照写进 ``snapshots`` (一个事务, 持来源库写入锁); 幂等, 规则见模块说明."""
    counts = BackfillCounts()
    if not items:
        return counts
    encoded = await asyncio.to_thread(_encode_items, items)
    groups: dict[tuple[str, str, str, str, int | None], list[tuple[BackfillItem, str, bytes, str]]] = {}
    for item, packed in zip(items, encoded, strict=True):
        if packed is None:
            counts.empty += 1
            continue
        sha, blob, csha = packed
        owner = item.metadata_id if item.subject_kind == "movie" else None  # (fork) 同号两部片各成各的链
        key = (item.subject_kind, item.subject_key, item.site_key, normalize_detail_url(item.detail_url), owner)
        groups.setdefault(key, []).append((item, sha, blob, csha))
    conn = await store.connection()
    async with store.write_lock:
        try:
            touched: list[int] = []
            for (kind, subject, site, detail_url, owner), members in groups.items():
                where = {"subject_kind": kind, "subject_key": subject, "site_key": site, "detail_url": detail_url}
                existing = await ao.history_rows(conn, SNAPSHOTS, where)
                if owner is not None:  # (fork) 别的片的行不参与去重与接链
                    existing = [r for r in existing if r["metadata_id"] in (owner, None)]
                # 去重按「比较用哈希」: 已有行的正文解出来按同一口径算 (只差跟踪参数的 source_url 算同一份)
                existing_c = {
                    int(r["id"]): raw_archive.comparable_sha256(decode_payload(r["payload"])) for r in existing
                }
                seen = {(existing_c[int(r["id"])], r["time_basis"]) for r in existing}
                known_shas = set(existing_c.values())
                live = [r for r in existing if r["superseded_by"] is None]
                if kind == "movie":  # (fork) 自己名下的优先; 没归属的回填项只接没归属的当前行
                    live = sorted(
                        (r for r in live if owner is not None or r["metadata_id"] is None),
                        key=lambda r: r["metadata_id"] is None,
                    )
                current = live[0] if live else None
                current_c = existing_c[int(current["id"])] if current is not None else None
                fresh: list[tuple[BackfillItem, str, bytes]] = []
                for item, sha, blob, csha in sorted(members, key=lambda m: (not m[0].archived, _utc(m[0].fetched_at))):
                    if (
                        (csha, item.time_basis) in seen
                        or (item.archived and csha in known_shas)
                        or (not item.archived and current_c is not None and current_c == csha)
                    ):
                        counts.duplicates += 1
                        continue
                    seen.add((csha, item.time_basis))
                    known_shas.add(csha)
                    fresh.append((item, sha, blob))
                ids: list[int] = []
                for item, sha, blob in fresh:
                    row_id = await ao.append_row(
                        conn,
                        SNAPSHOTS,
                        {
                            **where,
                            "metadata_id": item.metadata_id,
                            "actor_id": item.actor_id,
                            "payload_sha256": sha,
                            "payload": blob,
                            "fetched_at": _iso(item.fetched_at),
                            "time_basis": item.time_basis,
                            "task_id": item.task_id,
                            "page_shas": None,
                            "duration_ms": None,
                            "http_status": None,
                        },
                        source=BACKFILL_SOURCE,
                        decided_by="system",
                        note=item.note,
                        commit=False,
                    )
                    ids.append(row_id)
                    counts.written[item.time_basis] = counts.written.get(item.time_basis, 0) + 1
                touched.extend(ids)
                current_at = datetime.fromisoformat(current["fetched_at"]) if current is not None else None
                for index, (item, _sha, _blob) in enumerate(fresh):
                    own = _utc(item.fetched_at)
                    if index + 1 < len(fresh):
                        successor_id, successor_at = ids[index + 1], _utc(fresh[index + 1][0].fetched_at)
                    elif current is not None and current_at is not None:
                        if not item.archived and current["source"] == BACKFILL_SOURCE and own > current_at:
                            # 新项比旧的回填当前行更新: 新项成为当前行, 旧当前行被它取代 (同 append_row(key=...) 的做法)
                            await conn.execute(
                                f"UPDATE {SNAPSHOTS} SET superseded_at = ?, superseded_by = ? WHERE id = ?",
                                [_iso(own), ids[index], current["id"]],
                            )
                            touched.append(int(current["id"]))
                            continue
                        successor_id, successor_at = int(current["id"]), current_at
                    elif item.archived:
                        successor_id, successor_at = 0, own
                    else:
                        continue
                    await conn.execute(
                        f"UPDATE {SNAPSHOTS} SET superseded_at = ?, superseded_by = ? WHERE id = ?",
                        [_iso(own if item.archived else max(own, successor_at)), successor_id, ids[index]],
                    )
            await check_superseded_after_fetched(conn, touched)
            await conn.commit()
        except BaseException:
            await conn.rollback()
            raise
    return counts


def read_archive_rows(archive_dir: Path) -> Generator[tuple[str, int, dict[str, Any]]]:
    """逐行读第 0 期的 ``raw-snapshots-*.jsonl``: ``(文件名, 行号, 行对象)``; 坏行记日志并跳过. 目录不存在没有行."""
    if not archive_dir.is_dir():
        return
    for path in sorted(archive_dir.glob(ARCHIVE_GLOB)):
        with path.open("rb") as handle:
            for number, line in enumerate(handle, start=1):
                text = line.strip()
                if not text:
                    continue
                try:
                    row = json.loads(text.decode("utf-8", errors="replace"))
                except ValueError:
                    logger.warning("sources backfill: bad archive line", file=path.name, line=number, exc_info=True)
                    continue
                if isinstance(row, dict):
                    yield path.name, number, row


def item_from_archive_row(row: Mapping[str, Any]) -> BackfillItem | None:
    """归档行 -> 回填项; 缺对象标识 / 站键 / 载荷 / 归档时间的返回 ``None`` (调用方计入跳过)."""
    kind = _SUBJECT_KIND.get(str(row.get("kind")))
    subject, site, payload = row.get("subject"), row.get("site"), row.get("payload")
    if (
        kind is None
        or not isinstance(subject, str)
        or not subject
        or not isinstance(site, str)
        or not isinstance(payload, Mapping)
    ):
        return None
    try:
        archived_at = datetime.fromisoformat(str(row["archived_at"]))
    except KeyError, ValueError:
        return None
    subject_id = row.get("subject_id")
    subject_id = subject_id if isinstance(subject_id, int) and not isinstance(subject_id, bool) else None
    reason = row.get("reason")
    # 演员的对象键用 actor_id (字符串), 与实时写入一致, 改名 / 合并后取代链不断; 取不到 id 才退回展示名并写 note
    key_note = None
    subject_key = subject
    if kind == "actor":
        if subject_id is not None:
            subject_key = str(subject_id)
        else:
            key_note = "归档行无 actor_id, 对象键退回展示名"
    return BackfillItem(
        subject_kind=kind,
        subject_key=subject_key,
        site_key=site,
        payload=payload,
        fetched_at=archived_at if archived_at.tzinfo else archived_at.replace(tzinfo=UTC),
        time_basis=TIME_BASIS_ARCHIVE,
        metadata_id=subject_id if kind == "movie" else None,
        actor_id=subject_id if kind == "actor" else None,
        # 归档行里的任务号只是当时记下的值, 不一定对得上现在的任务表: 不填 task_id, 原值写进 note
        task_id=None,
        note="; ".join(
            part
            for part in (
                f"第 0 期归档: {reason}" if reason else "第 0 期归档",
                f"归档行任务号 {row['task_id']}" if isinstance(row.get("task_id"), int) else None,
                key_note,
            )
            if part
        ),
        detail_url=detail_url_of(payload),
    )


# ---------------------------------------------------------------------------------------------------------------------
# Resource 回填
# ---------------------------------------------------------------------------------------------------------------------

_SAME_DOWNLOAD_SLACK = timedelta(seconds=1)
"""回填行与已有 GET 行判为「同一次下载」的时间容差."""

DOWNLOAD_TASK_TYPES = ("scrape", "rescrape", "actor_scrape", "organize", "poster_upscale")
"""会下载图片 / 预告的任务类型 (``TaskType`` 的取值), 用来给 Resource 下载时刻找任务."""
OVERLAP_NOTE = "多个任务时间重叠, 无法确定是哪个"
NARROWED_NOTE = "多个任务时间重叠, 按引用该网址的对象收窄到一个"
SR_UNKNOWN_NOTE = "已被就地超分覆盖, 原图哈希未知"
NO_DOWNLOAD_TIME_NOTE = "历史条目没记下载时间, 时刻是推断的"


@dataclass(frozen=True, slots=True)
class TaskWindow:
    task_id: int
    start: datetime
    end: datetime
    subject: tuple[str, int] | None = None
    """任务处理的对象 (``("movie", metadata_id)`` / ``("actor", actor_id)``), 取自任务结果; 没有为空."""


class TaskWindowIndex:
    """DONE 任务的 ``[started_at, finished_at]`` 窗口, 查「某时刻落在哪些窗口里」. 按开始时间排序 + 前缀最大结束时间, 往回扫到不可能再包含为止."""

    def __init__(self, windows: Sequence[TaskWindow] = ()) -> None:
        self._windows = sorted(windows, key=lambda w: (w.start, w.task_id))
        self._starts = [w.start for w in self._windows]
        self._max_end: list[datetime] = []
        latest: datetime | None = None
        for window in self._windows:
            latest = window.end if latest is None or window.end > latest else latest
            self._max_end.append(latest)

    def __len__(self) -> int:
        return len(self._windows)

    def find(self, moment: datetime) -> list[TaskWindow]:
        moment = _utc(moment)
        found: list[TaskWindow] = []
        index = bisect_right(self._starts, moment) - 1
        while index >= 0 and self._max_end[index] >= moment:
            window = self._windows[index]
            if window.end >= moment:
                found.append(window)
            index -= 1
        return found


def task_window_from_task(
    task_id: int,
    started_at: datetime | None,
    finished_at: datetime | None,
    subject: tuple[str, int] | None = None,
) -> TaskWindow | None:
    """没有开始或结束时间的任务没有窗口."""
    if started_at is None or finished_at is None:
        return None
    start, end = _utc(started_at), _utc(finished_at)
    return TaskWindow(task_id, start, max(start, end), subject)


def window_subject(task_type: str, result: Mapping[str, Any] | None) -> tuple[str, int] | None:
    """任务结果里记的处理对象: SCRAPE 的 ``metadata_id`` / ACTOR_SCRAPE 的 ``actor_id``; 其余任务没有."""
    if not isinstance(result, Mapping):
        return None
    if task_type == "scrape" and isinstance(result.get("metadata_id"), int):
        return "movie", int(result["metadata_id"])
    if task_type == "actor_scrape" and isinstance(result.get("actor_id"), int):
        return "actor", int(result["actor_id"])
    return None


@dataclass(frozen=True, slots=True)
class UrlSubject:
    """引用某网址的一个对象: 对象类型、库内 id、对象键 (影片是番号、演员是 actor_id 字符串)."""

    kind: str
    id: int
    key: str


class UrlSubjects:
    """网址 -> 引用它的对象 (影片 / 演员) 与站点, 回填时按快照逐个登记, 给 Resource 下载时刻收窄任务、补对象与站点用.

    ``wanted`` 给出时 (``resources`` 表里的全部网址) 只登记交集: 快照里引用、却从没下载过的网址不占内存.
    """

    def __init__(self, wanted: Collection[str] | None = None) -> None:
        self._wanted = wanted
        self._by_url: dict[str, dict[UrlSubject, set[str]]] = {}

    def add_snapshots(self, kind: str, subject_id: int, snapshots: Mapping[str, Any], key: str | None = None) -> None:
        who = UrlSubject(kind, subject_id, key if key is not None else str(subject_id))
        for site_key, snapshot in snapshots.items():
            if isinstance(snapshot, Mapping):
                for url in snapshot_resource_urls(snapshot):
                    if self._wanted is None or url in self._wanted:
                        self._by_url.setdefault(url, {}).setdefault(who, set()).add(str(site_key))

    def of(self, url: str) -> frozenset[tuple[str, int]]:
        return frozenset((who.kind, who.id) for who in self._by_url.get(url, ()))

    def unique(self, url: str) -> tuple[UrlSubject, str | None] | None:
        """只有一个对象引用这个网址时返回 ``(对象, 站点)``; 站点只在该对象下仅一个站引用它时给, 否则 ``None``. 多个对象时返回 ``None``."""
        found = self._by_url.get(url, {})
        if len(found) != 1:
            return None
        ((who, sites),) = found.items()
        return who, (next(iter(sites)) if len(sites) == 1 else None)

    def __len__(self) -> int:
        return len(self._by_url)


@dataclass(slots=True)
class ResourceBackfillItem:
    url: str
    fetched_at: datetime
    time_basis: str
    outcome: str
    task_id: int | None = None
    kind: str | None = None
    size: int | None = None
    sha256: str | None = None
    content_type: str | None = None
    prior_sha256: str | None = None
    note: str | None = None
    detail: dict[str, Any] | None = None
    site_key: str | None = None
    subject_kind: str | None = None
    subject_key: str | None = None
    metadata_id: int | None = None
    actor_id: int | None = None


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return _utc(datetime.fromisoformat(value))
    except ValueError:
        return None


def _basis_for(
    windows: TaskWindowIndex,
    moment: datetime,
    note: str | None = None,
    subjects: Collection[tuple[str, int]] = (),
) -> tuple[str, int | None, str | None]:
    """``(time_basis, task_id, note)``: 恰好一个任务窗口包含这个时刻才算 ``task``; 多个窗口重叠时再按引用这个网址的对象收窄."""
    found = windows.find(moment)
    if len(found) == 1:
        return TIME_BASIS_TASK, found[0].task_id, note
    if len(found) > 1 and subjects:
        narrowed = [w for w in found if w.subject is not None and w.subject in subjects]
        if len(narrowed) == 1:
            return TIME_BASIS_TASK, narrowed[0].task_id, f"{NARROWED_NOTE}; {note}" if note else NARROWED_NOTE
    reason = NO_TASK_NOTE if not found else OVERLAP_NOTE
    return TIME_BASIS_IMPORT_INFERRED, None, f"{reason}; {note}" if note else reason


def resource_items(
    *,
    url: str,
    content_hash: str | None,
    size: int | None,
    mime_type: str | None,
    meta: Mapping[str, Any] | None,
    downloaded_at: datetime,
    windows: TaskWindowIndex,
    subjects: Collection[tuple[str, int]] = (),
    owner: tuple[UrlSubject, str | None] | None = None,
) -> list[ResourceBackfillItem]:
    """一行 ``resources`` 补出的下载记录 (按时间从旧到新).

    - ``meta.history`` 里每条旧版本一行: 版本 ``i`` 的下载时间取该条的 ``downloaded_at`` (缺失时退到上一条的 ``replaced_at``), ``sha256`` /
      ``size`` 取该条的 ``content_hash`` / ``size``; 第一个版本是 ``ok``, 之后的是 ``redownloaded`` (上一条标了 ``content_unchanged``
      的是 ``content_unchanged``), ``prior_sha256`` 是上一个版本的哈希, ``detail.reason`` 是上一条记的重下原因.
    - 当前版本一行 (有历史时是 ``redownloaded`` / ``content_unchanged``, 否则 ``ok``): 时间 = ``downloaded_at``, ``sha256`` = 当前
      ``content_hash``; 带 ``sr`` 标记的取 ``sr.src_sha256`` (下载来的原图哈希), 没有 (早先就地超分覆盖, 原图已不在) 时为空并在 ``note`` 说明.
    - ``meta.sr_legacy`` (取回原图前另存的旧超分结果) 一行 ``restored``: 时间 = ``archived_at``, ``sha256`` = 当前 ``content_hash``
      (取回的原图), ``prior_sha256`` = 旧超分结果的哈希.

    ``time_basis`` / 任务号按 ``TaskWindowIndex`` 判定 (见模块说明); 历史条目缺 ``downloaded_at`` 时时刻是推断的, 记 ``import_inferred`` 并在
    ``note`` 写明, 不当成任务内的下载. ``owner`` (``UrlSubjects.unique`` 的结果) 给出时填对象与站点 (引用该网址的只有这一个对象).
    本机文件的增删不是外部观测, 不补.
    """
    meta = meta or {}
    kind = "video" if (mime_type or "").startswith("video/") else None
    history = [h for h in meta.get("history") or [] if isinstance(h, Mapping)]
    sr = meta.get("sr")
    current_sha = content_hash
    current_note: str | None = None
    if isinstance(sr, Mapping):
        src = sr.get("src_sha256")
        if isinstance(src, str) and src:
            current_sha = src
        elif "file" not in sr:
            current_sha, current_note = None, SR_UNKNOWN_NOTE
    out: list[ResourceBackfillItem] = []

    def add(
        moment: datetime,
        outcome: str,
        *,
        sha: str | None,
        item_size: int | None,
        prior: str | None,
        note: str | None = None,
        detail: dict[str, Any] | None = None,
        inferred: bool = False,
    ) -> None:
        if inferred:
            basis, task_id, why = (
                TIME_BASIS_IMPORT_INFERRED,
                None,
                "; ".join(p for p in (note, NO_DOWNLOAD_TIME_NOTE) if p),
            )
        else:
            basis, task_id, why = _basis_for(windows, moment, note, subjects)
        who, owner_site = owner if owner is not None else (None, None)
        out.append(
            ResourceBackfillItem(
                url=url,
                fetched_at=moment,
                time_basis=basis,
                outcome=outcome,
                task_id=task_id,
                kind=kind,
                size=item_size,
                sha256=sha,
                content_type=mime_type,
                prior_sha256=prior,
                note=why,
                detail=detail,
                site_key=owner_site,
                subject_kind=who.kind if who else None,
                subject_key=who.key if who else None,
                metadata_id=who.id if who and who.kind == "movie" else None,
                actor_id=who.id if who and who.kind == "actor" else None,
            )
        )

    versions: list[tuple[datetime, str | None, int | None]] = []
    guessed: set[int] = set()  # 历史条目里自己没记下载时间的 (时刻是从上一条或当前行推出来的)
    previous_end: datetime | None = None
    for entry in history:
        stated = _parse_time(entry.get("downloaded_at"))
        if stated is None:
            guessed.add(len(versions))
        moment = stated or previous_end or _utc(downloaded_at)
        versions.append((moment, entry.get("content_hash"), entry.get("size")))
        previous_end = _parse_time(entry.get("replaced_at")) or previous_end
    versions.append((_utc(downloaded_at), current_sha, size))
    for index, (moment, sha, item_size) in enumerate(versions):
        is_current = index == len(versions) - 1
        if index == 0:
            outcome, prior, detail = "ok", None, None
        else:
            before = history[index - 1]
            outcome = "content_unchanged" if before.get("content_unchanged") else "redownloaded"
            prior = versions[index - 1][1]
            detail = {"reason": before.get("reason")} if before.get("reason") else None
        add(
            moment,
            outcome,
            sha=sha,
            item_size=item_size,
            prior=prior,
            note=current_note if is_current else None,
            detail={**(detail or {}), "backfill": "current" if is_current else "history"},
            inferred=index in guessed,
        )
    legacy = meta.get("sr_legacy")
    sr = meta.get("sr")
    # (fork) 旧超分标记还在 (``sr`` 没有 ``file``) = 取回原图没做完, 盘上仍是超分结果: 不记 ``restored``
    if isinstance(legacy, Mapping) and not (isinstance(sr, Mapping) and "file" not in sr):
        moment = _parse_time(legacy.get("archived_at")) or _utc(downloaded_at)
        file_info = legacy.get("file")
        prior_sha = file_info.get("sha256") if isinstance(file_info, Mapping) else None
        add(
            moment,
            "restored",
            sha=content_hash,
            item_size=size,
            prior=prior_sha if isinstance(prior_sha, str) else None,
            detail={"backfill": "sr_legacy"},
        )
    out.sort(key=lambda item: item.fetched_at)  # 稳定排序: 同一时刻保持上面的先后
    return out


async def write_resource_fetches(store: SourcesStore, items: Sequence[ResourceBackfillItem]) -> BackfillCounts:
    """把一批 Resource 回填行写进 ``resource_fetches`` (一个事务, 持写入锁); 幂等.

    同一网址的回填行与库里已有的 GET 行 (实时观测或上次回填) 合在一起按抓取时间排成一条链: 每行被下一行取代, 最新的一行是当前行.
    已有 (同 ``fetched_at`` / ``outcome`` / ``sha256`` / ``method=GET``, 来源为回填) 的回填行不重复写, 计入 ``duplicates``.
    **回填不顶替实时行**: 同网址已有任何来源的 GET 行, ``sha256`` 相同、回填时间不晚于它 (或相差 1 秒内) 的, 跳过 (同一次下载, 计入 ``duplicates``);
    回填时间先截到秒再合链, 时间打平时已有行排后、作为当前行.
    """
    counts = BackfillCounts()
    if not items:
        return counts
    by_url: dict[str, list[ResourceBackfillItem]] = {}
    for item in items:
        by_url.setdefault(item.url, []).append(item)
    conn = await store.connection()
    async with store.write_lock:
        try:
            for url, members in by_url.items():
                # 链按 (网址, 方法) 排: 回填行都是 GET, 只和已有的 GET 行合链, HEAD 核对行不参与
                existing = await ao.history_rows(conn, RESOURCE_FETCHES, {"url": url, "method": "GET"})
                known = {
                    (r["fetched_at"], r["outcome"], r["sha256"]) for r in existing if r["source"] == BACKFILL_SOURCE
                }
                # 同网址已有任何来源的 GET 行 (实时观测或上次回填), 哈希相同、且这条回填不比它晚 (或相差 1 秒内): 同一次下载, 跳过
                seen_hashes = [
                    (_utc(datetime.fromisoformat(r["fetched_at"])), r["sha256"]) for r in existing if r["sha256"]
                ]
                fresh: list[tuple[ResourceBackfillItem, int]] = []
                for item in members:
                    key = (_iso(item.fetched_at), item.outcome, item.sha256)
                    own = _utc(item.fetched_at).replace(microsecond=0)
                    if key in known or (
                        item.sha256
                        and any(sha == item.sha256 and own <= at + _SAME_DOWNLOAD_SLACK for at, sha in seen_hashes)
                    ):
                        counts.duplicates += 1
                        continue
                    known.add(key)
                    row_id = await ao.append_row(
                        conn,
                        RESOURCE_FETCHES,
                        {
                            "url": url,
                            "site_key": item.site_key,
                            "kind": item.kind,
                            "method": "GET",
                            "subject_kind": item.subject_kind,
                            "subject_key": item.subject_key,
                            "metadata_id": item.metadata_id,
                            "actor_id": item.actor_id,
                            "fetched_at": _iso(item.fetched_at),
                            "time_basis": item.time_basis,
                            "task_id": item.task_id,
                            "http_status": None,
                            "content_type": item.content_type,
                            "size": item.size,
                            "sha256": item.sha256,
                            "outcome": item.outcome,
                            "prior_sha256": item.prior_sha256,
                            "detail": json.dumps(item.detail, ensure_ascii=False) if item.detail else None,
                        },
                        source=BACKFILL_SOURCE,
                        decided_by="system",
                        note=item.note,
                        commit=False,
                    )
                    fresh.append((item, row_id))
                    counts.written[item.time_basis] = counts.written.get(item.time_basis, 0) + 1
                if not fresh:
                    continue
                fresh_ids = {row_id for _item, row_id in fresh}
                # (抓取时间, 新增排前 / 已有在后, id, 是新增, 已被取代)
                merged: list[tuple[datetime, int, int, bool, bool]] = [
                    (
                        _utc(datetime.fromisoformat(row["fetched_at"])),
                        1,
                        int(row["id"]),
                        False,
                        row["superseded_by"] is not None,
                    )
                    for row in existing
                ]
                # 回填时间先截到秒 (库里的时间都是秒); 时间打平时实时行 / 已有行排后, 作为当前行 (回填行不顶替它)
                merged.extend(
                    (_utc(item.fetched_at).replace(microsecond=0), 0, row_id, True, False) for item, row_id in fresh
                )
                merged.sort(key=lambda m: (m[0], m[1], m[2]))
                for (_at, _rank, row_id, is_new, superseded), (next_at, _r, next_id, _n, _s) in pairwise(merged):
                    if is_new or (not superseded and next_id in fresh_ids):
                        await conn.execute(
                            f"UPDATE {RESOURCE_FETCHES} SET superseded_at = ?, superseded_by = ? WHERE id = ?",
                            [_iso(next_at), next_id, row_id],
                        )
            await conn.commit()
        except BaseException:
            await conn.rollback()
            raise
    return counts
