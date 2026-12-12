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
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Generator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import structlog

from ..lineage import append_only as ao
from .store import (
    SNAPSHOTS,
    TIME_BASIS_ARCHIVE,
    TIME_BASIS_IMPORT_INFERRED,
    TIME_BASIS_TASK,
    encode_payload,
    is_empty_snapshot,
    normalize_detail_url,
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
    records: Sequence[ScrapeRecord], site_key: str, snapshot: Mapping[str, Any], updated_at: datetime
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


def _encode_items(items: Sequence[BackfillItem]) -> list[tuple[str, bytes] | None]:
    """每项的 ``(sha256, zstd 压缩的规范 JSON)``; 空快照为 ``None``. 同步 (压缩吃 CPU), 放进线程里调."""
    return [None if is_empty_snapshot(item.payload) else encode_payload(item.payload) for item in items]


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
                if datetime.fromisoformat(superseded_at) < datetime.fromisoformat(fetched_at):
                    raise SupersededBeforeFetched(
                        f"快照 {row_id}: superseded_at {superseded_at} 早于 fetched_at {fetched_at}"
                    )


async def write_snapshots(store: SourcesStore, items: Sequence[BackfillItem]) -> BackfillCounts:
    """把一批回填快照写进 ``snapshots`` (一个事务, 持来源库写入锁); 幂等, 规则见模块说明."""
    counts = BackfillCounts()
    if not items:
        return counts
    encoded = await asyncio.to_thread(_encode_items, items)
    groups: dict[tuple[str, str, str, str], list[tuple[BackfillItem, str, bytes]]] = {}
    for item, packed in zip(items, encoded, strict=True):
        if packed is None:
            counts.empty += 1
            continue
        sha, blob = packed
        key = (item.subject_kind, item.subject_key, item.site_key, normalize_detail_url(item.detail_url))
        groups.setdefault(key, []).append((item, sha, blob))
    conn = await store.connection()
    async with store.write_lock:
        try:
            touched: list[int] = []
            for (kind, subject, site, detail_url), members in groups.items():
                where = {"subject_kind": kind, "subject_key": subject, "site_key": site, "detail_url": detail_url}
                existing = await ao.history_rows(conn, SNAPSHOTS, where)
                seen = {(r["payload_sha256"], r["time_basis"]) for r in existing}
                known_shas = {r["payload_sha256"] for r in existing}
                current = next((r for r in existing if r["superseded_by"] is None), None)
                fresh: list[tuple[BackfillItem, str, bytes]] = []
                for item, sha, blob in sorted(members, key=lambda m: (not m[0].archived, _utc(m[0].fetched_at))):
                    if (
                        (sha, item.time_basis) in seen
                        or (item.archived and sha in known_shas)
                        or (not item.archived and current is not None and current["payload_sha256"] == sha)
                    ):
                        counts.duplicates += 1
                        continue
                    seen.add((sha, item.time_basis))
                    known_shas.add(sha)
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
                    logger.warning("sources backfill: bad archive line", file=path.name, line=number)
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
    subject_id = subject_id if isinstance(subject_id, int) else None
    reason = row.get("reason")
    return BackfillItem(
        subject_kind=kind,
        subject_key=subject,
        site_key=site,
        payload=payload,
        fetched_at=archived_at if archived_at.tzinfo else archived_at.replace(tzinfo=UTC),
        time_basis=TIME_BASIS_ARCHIVE,
        metadata_id=subject_id if kind == "movie" else None,
        actor_id=subject_id if kind == "actor" else None,
        task_id=row["task_id"] if isinstance(row.get("task_id"), int) else None,
        note=f"第 0 期归档: {reason}" if reason else "第 0 期归档",
        detail_url=detail_url_of(payload),
    )
