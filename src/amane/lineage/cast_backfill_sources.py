"""(fork) 演员表改动补记 (Q336) 的读取器: 从现库、主库旧备份、来源库与第二层库里只读取当时的记录. 不写任何库.

现库 (``amane.db`` / ``sources.db`` / ``lineage.db``) 用 ``mode=ro`` 打开; 备份是静止文件, 用 ``mode=ro&immutable=1``.
备份旁有非空 ``-wal`` 时 ``immutable`` 看不到里面的内容, 按读不了跳过. 读不了的库记进 ``CastBackfillSources.skipped``, 不静默丢.

时间一律返回带时区的 UTC ``datetime`` (主库存的是不带时区的 UTC, 来源库与第二层库带 ``+00:00``).
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Collection, Iterable, Mapping
from compression import zstd
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from types import TracebackType
from typing import Any, Self

from ..sources.safeopen import sqlite_uri
from ..sources.store import SOURCES_DB_NAME, decode_payload
from .recompute import unpack_detail

MAIN_DB_NAME = "amane.db"
LINEAGE_DB_NAME = "lineage.db"
BACKUP_PATTERN = "amane.db.*.bak"
BACKUP_SUBDIR = "backups"

TASK_TIME_SLACK = timedelta(seconds=60)
"""任务的 ``created_at`` 允许比改动时间晚这么多 (两处取时刻的先后差)."""

_RETROACTIVE_SOURCE = "backfill"
"""事后回填的快照行: ``created_at`` 是回填时刻, 有效期起点只能按 ``fetched_at``."""

_STAMP = re.compile(r"(\d{8})T(\d{4}(?:\d{2})?(?:\d{6})?)Z")
_UNREADABLE = (sqlite3.Error, OSError, ValueError)


def parse_time(value: object) -> datetime | None:
    """库里的时间文本转带时区的 UTC 时间; 空或认不出返回 ``None``."""
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment.astimezone(UTC) if moment.tzinfo else moment.replace(tzinfo=UTC)


def _as_utc(moment: datetime) -> datetime:
    return moment.astimezone(UTC) if moment.tzinfo else moment.replace(tzinfo=UTC)


def _json(value: object, default: Any = None) -> Any:
    if not isinstance(value, str | bytes) or not value:
        return default
    try:
        return json.loads(value)
    except ValueError:
        return default


def _connect(path: Path, *, immutable: bool) -> sqlite3.Connection:
    uri = sqlite_uri(path, "ro") + ("&immutable=1" if immutable else "")
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _columns(conn: sqlite3.Connection, table: str) -> frozenset[str]:
    return frozenset(str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})"))


# ---------------------------------------------------------------------------------------------------------------------
# 数据类
# ---------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BackupInfo:
    path: Path
    name: str
    taken_at: datetime
    """备份时刻: 文件名里的时间; 文件名没有时取库里最晚任务的创建时间, 再没有取文件修改时间."""
    first_task_at: datetime | None
    last_task_at: datetime | None


@dataclass(frozen=True, slots=True)
class Skipped:
    path: Path
    reason: str


@dataclass(frozen=True, slots=True, kw_only=True)
class TaskRecord:
    task_id: int
    type: str
    status: str
    payload: Mapping[str, Any]
    result: Mapping[str, Any] | None
    root_task_id: int | None
    group_id: int | None
    operator: str | None
    created_at: datetime | None
    finished_at: datetime | None
    found_in: str
    """取自哪个库文件."""
    root: TaskRecord | None = None
    """链根任务 (自己就是根或没有根时为 ``None``)."""
    conflicting: bool = False
    """别的库里同一个任务号是另一个任务 (清过任务后号被重用)."""

    @property
    def ref(self) -> str:
        return f"task_result:{self.task_id}@{self.found_in}"

    def _value(self, key: str) -> Any:
        return (self.result or {}).get(key)

    @property
    def actor_sources(self) -> dict[str, list[str]]:
        return dict(self._value("actor_sources") or {})

    @property
    def costars(self) -> list[dict[str, Any]]:
        return list(self._value("costars") or [])

    @property
    def warnings(self) -> list[Any]:
        return list(self._value("warnings") or [])

    @property
    def offline(self) -> bool:
        """离线刮削 (采用重算结果走这条)."""
        return bool(self.payload.get("offline"))

    @property
    def run_id(self) -> str | None:
        """重算运行编号: 自己的结果或载荷里有就取自己的, 否则取链根的."""
        for task in (self, self.root):
            if task is None:
                continue
            found = task._value("run_id") or task.payload.get("run_id") or task.payload.get("adopt_run_id")
            if found:
                return str(found)
        return None


@dataclass(frozen=True, slots=True, kw_only=True)
class SnapshotAt:
    """某时刻有效的一份站点快照."""

    snapshot_id: int
    subject_kind: str
    subject_key: str
    site_key: str
    detail_url: str | None
    fetched_at: datetime | None
    valid_from: datetime
    valid_until: datetime | None
    payload: Mapping[str, Any]

    @property
    def ref(self) -> str:
        stamp = self.fetched_at.strftime("%Y-%m-%dT%H:%M") if self.fetched_at else "?"
        return f"snapshot:{self.site_key}@{stamp}"


@dataclass(frozen=True, slots=True, kw_only=True)
class CostarState:
    record_id: int
    status: str
    reason: str | None
    sources: tuple[str, ...]
    written: Mapping[str, str]
    basis: str | None
    updated_at: datetime | None

    @property
    def signature(self) -> tuple[str, str | None, tuple[str, ...], str | None]:
        """判断「变没变」的口径: 状态、原因、来源、依据."""
        return (self.status, self.reason, tuple(sorted(self.sources)), self.basis)


@dataclass(frozen=True, slots=True)
class CostarPoint:
    found_in: str
    at: datetime | None
    """备份时刻; 现库为 ``None``."""
    state: CostarState | None
    """``None``: 这个库里没有这条记录."""


@dataclass(frozen=True, slots=True, kw_only=True)
class CostarChange:
    """两个相邻时点之间记录变了: 变化发生在 ``earlier`` 之后、``later`` 之前."""

    earlier: CostarPoint
    later: CostarPoint

    @property
    def description(self) -> str:
        def label(point: CostarPoint) -> str:
            return f"备份 {point.found_in}" if point.at is not None else "现库"

        def status(point: CostarPoint) -> str:
            return point.state.status if point.state else "无记录"

        return f"在 {label(self.earlier)} 到 {label(self.later)} 之间状态变了：{status(self.earlier)} → {status(self.later)}"


@dataclass(frozen=True, slots=True)
class CostarTimeline:
    metadata_id: int
    name: str
    points: tuple[CostarPoint, ...]
    changes: tuple[CostarChange, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class CorrectionRecord:
    correction_id: int
    batch_id: str
    actor_id: int
    kind: str
    target: str
    old_value: Any
    new_value: Any
    reason: str
    evidence: Mapping[str, Any]
    applied_by: str
    created_at: datetime | None
    reverted_at: datetime | None
    found_in: str


@dataclass(frozen=True, slots=True, kw_only=True)
class ActorRename:
    """同一演员 id 的展示名在两个时点之间变了."""

    actor_id: int
    old_name: str
    new_name: str
    earlier_in: str
    earlier_at: datetime | None
    later_in: str
    later_at: datetime | None
    """现库为 ``None``."""


@dataclass(frozen=True, slots=True, kw_only=True)
class RecomputeRecord:
    result_id: int
    run_id: str
    metadata_id: int
    number: str
    variant: str
    status: str
    changed_fields: tuple[str, ...]
    created_at: datetime | None
    detail: Mapping[str, Any] = field(default_factory=dict)

    @property
    def ref(self) -> str:
        return f"recompute:{self.run_id}"


# ---------------------------------------------------------------------------------------------------------------------
# 备份发现
# ---------------------------------------------------------------------------------------------------------------------


def _stamp_of(name: str) -> datetime | None:
    found = _STAMP.search(name)
    if found is None:
        return None
    day, clock = found.groups()
    fraction = clock[6:]
    try:
        moment = datetime.strptime(day + clock[:4] + (clock[4:6] or "00") + "+0000", "%Y%m%d%H%M%S%z")
    except ValueError:
        return None
    return moment.replace(microsecond=int(fraction or 0))


def _inspect_backup(path: Path) -> BackupInfo:
    wal = path.with_name(path.name + "-wal")
    if wal.exists() and wal.stat().st_size > 0:
        raise ValueError("旁边有未合并的 WAL, 静止读取会漏内容")
    conn = _connect(path, immutable=True)
    try:
        row = conn.execute("SELECT min(created_at), max(created_at) FROM tasks").fetchone()
    finally:
        conn.close()
    first, last = parse_time(row[0]), parse_time(row[1])
    taken = _stamp_of(path.name) or last or datetime.fromtimestamp(path.stat().st_mtime, UTC)
    return BackupInfo(path, path.name, taken, first, last)


def discover_backups(data_dir: Path) -> tuple[list[BackupInfo], list[Skipped]]:
    """数据目录与 ``backups\\`` 下的主库备份, 按备份时刻从早到晚; 读不了的另列并写原因."""
    found: list[BackupInfo] = []
    skipped: list[Skipped] = []
    for folder in (data_dir, data_dir / BACKUP_SUBDIR):
        for path in sorted(folder.glob(BACKUP_PATTERN)):
            try:
                found.append(_inspect_backup(path))
            except _UNREADABLE as exc:
                skipped.append(Skipped(path, f"{type(exc).__name__}: {exc}"))
    found.sort(key=lambda item: (item.taken_at, item.name))
    return found, skipped


# ---------------------------------------------------------------------------------------------------------------------
# 读取器
# ---------------------------------------------------------------------------------------------------------------------


class CastBackfillSources:
    """一次补记用的只读连接集合. 同步接口 (异步处用 ``asyncio.to_thread``; 连接只能在建它的线程里用)."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        main = data_dir / MAIN_DB_NAME
        if not main.is_file():
            raise FileNotFoundError(f"没有主库: {main}")
        self.backups, self.skipped = discover_backups(data_dir)
        self._connections: dict[Path, sqlite3.Connection] = {}
        self._costars: list[tuple[str, datetime | None, dict[tuple[int, str], CostarState]]] | None = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, kind: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None) -> None:
        self.close()

    def close(self) -> None:
        for conn in self._connections.values():
            conn.close()
        self._connections.clear()

    def _open(self, path: Path, *, immutable: bool = False) -> sqlite3.Connection:
        conn = self._connections.get(path)
        if conn is None:
            conn = self._connections[path] = _connect(path, immutable=immutable)
        return conn

    def _optional(self, name: str) -> sqlite3.Connection | None:
        """现库旁的附属库; 文件不在时记进 ``skipped`` (一次) 并返回 ``None``."""
        path = self.data_dir / name
        if path.is_file():
            return self._open(path)
        if not any(item.path == path for item in self.skipped):
            self.skipped.append(Skipped(path, "文件不存在"))
        return None

    def _main_dbs(self) -> Iterable[tuple[str, datetime | None, Path, bool]]:
        """``(库文件名, 备份时刻, 路径, 是否静止)``: 现库在前, 备份从新到旧."""
        yield MAIN_DB_NAME, None, self.data_dir / MAIN_DB_NAME, False
        for item in reversed(self.backups):
            yield item.name, item.taken_at, item.path, True

    def _skip(self, path: Path, exc: BaseException) -> None:
        reason = f"{type(exc).__name__}: {exc}"
        if not any(item.path == path and item.reason == reason for item in self.skipped):
            self.skipped.append(Skipped(path, reason))

    def _query_main(self, path: Path, immutable: bool, sql: str, params: tuple[object, ...]) -> list[sqlite3.Row]:
        """查一个主库或备份; 备份中途读坏记进 ``skipped`` 返回空, 现库读坏照抛."""
        try:
            return self._open(path, immutable=immutable).execute(sql, params).fetchall()
        except sqlite3.DatabaseError as exc:
            if not immutable:
                raise
            self._skip(path, exc)
            return []

    # --- 任务 ---

    def task_result(self, task_id: int, at: datetime | None = None) -> TaskRecord | None:
        """按任务号取任务记录 (连同链根). 现库与各备份里都查.

        ``at`` 给改动发生的时间: 只认在那之前建的任务 (号可能被重用). 同一个任务有几份时优先带结果的, 再按现库、备份从新到旧.
        """
        record = self._find_task(task_id, at)
        if record is None or record.root_task_id in (None, record.task_id):
            return record
        root = self._find_task(record.root_task_id, record.created_at)
        if root is None:
            return record
        return replace(record, root=root)

    def _find_task(self, task_id: int, at: datetime | None) -> TaskRecord | None:
        limit = _as_utc(at) + TASK_TIME_SLACK if at is not None else None
        candidates: list[TaskRecord] = []
        for name, _taken, path, immutable in self._main_dbs():
            for row in self._query_main(path, immutable, "SELECT * FROM tasks WHERE id = ?", (task_id,)):
                record = _task_record(row, name)
                if limit is None or record.created_at is None or record.created_at <= limit:
                    candidates.append(record)
        if not candidates:
            return None
        # 没给时间时认现库 (最先查到的那份) 的任务; 给了时间认最靠近它的那个
        chosen = candidates[0].created_at
        if at is not None:
            chosen = max((c.created_at for c in candidates if c.created_at is not None), default=None)
        same = [c for c in candidates if c.created_at == chosen]
        best = next((c for c in same if c.result), same[0])
        if len(same) == len(candidates):
            return best
        return replace(best, conflicting=True)

    # --- 快照 ---

    def movie_snapshots(
        self, number: str, at: datetime, *, metadata_id: int | None = None, site_key: str | None = None
    ) -> list[SnapshotAt]:
        """这部片在 ``at`` 时刻有效的各站快照 (同站的兄弟条目都返回)."""
        clause, params = "subject_kind = 'movie' AND subject_key = ?", [number]
        rows = self._snapshot_rows(clause, params, site_key)
        if metadata_id is not None:
            seen = {row["id"] for row in rows}
            rows += [
                row
                for row in self._snapshot_rows("metadata_id = ? AND subject_kind = 'movie'", [metadata_id], site_key)
                if row["id"] not in seen
            ]
        return self._valid_at(rows, at)

    def actor_snapshots(self, actor_id: int, at: datetime, *, site_key: str | None = None) -> list[SnapshotAt]:
        """这位演员本人资料页在 ``at`` 时刻有效的快照."""
        rows = self._snapshot_rows("subject_kind = 'actor' AND subject_key = ?", [str(actor_id)], site_key)
        return self._valid_at(rows, at)

    def _snapshot_rows(self, clause: str, params: list[Any], site_key: str | None) -> list[sqlite3.Row]:
        conn = self._optional(SOURCES_DB_NAME)
        if conn is None:
            return []
        if site_key is not None:
            clause, params = f"{clause} AND site_key = ?", [*params, site_key]
        sql = (
            "SELECT id, subject_kind, subject_key, site_key, detail_url, fetched_at, created_at, superseded_at, source, "
            f"payload FROM snapshots WHERE {clause} ORDER BY site_key, id"
        )
        return conn.execute(sql, params).fetchall()

    def _valid_at(self, rows: Iterable[sqlite3.Row], at: datetime) -> list[SnapshotAt]:
        """有效期 ``[起点, superseded_at)``. 起点是行的写入时间 (重新解析出来的行在写入前项目里并没有它);
        事后回填的行写入时间晚于它所代表的时刻, 起点取 ``fetched_at``."""
        moment = _as_utc(at)
        out: list[SnapshotAt] = []
        for row in rows:
            fetched = parse_time(row["fetched_at"])
            created = parse_time(row["created_at"])
            start = fetched if row["source"] == _RETROACTIVE_SOURCE else created
            end = parse_time(row["superseded_at"])
            if start is None or start > moment or (end is not None and end <= moment):
                continue
            try:
                payload = decode_payload(row["payload"])
            except (zstd.ZstdError, ValueError) as exc:
                self._skip(self.data_dir / SOURCES_DB_NAME, ValueError(f"快照 {row['id']} 解不开: {exc}"))
                continue
            out.append(
                SnapshotAt(
                    snapshot_id=row["id"],
                    subject_kind=row["subject_kind"],
                    subject_key=row["subject_key"],
                    site_key=row["site_key"],
                    detail_url=row["detail_url"],
                    fetched_at=fetched,
                    valid_from=start,
                    valid_until=end,
                    payload=payload,
                )
            )
        return out

    # --- 共演记录 ---

    def _costar_states(self) -> list[tuple[str, datetime | None, dict[tuple[int, str], CostarState]]]:
        """各时点的整张共演表, 从早到晚, 现库在最后. 没有这张表的备份不算时点."""
        if self._costars is None:
            points: list[tuple[str, datetime | None, dict[tuple[int, str], CostarState]]] = []
            for name, taken, path, immutable in self._main_dbs():
                if not self._query_main(
                    path,
                    immutable,
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                    ("costar_records",),
                ):
                    continue
                rows = self._query_main(path, immutable, "SELECT * FROM costar_records", ())
                points.append((name, taken, {(r["metadata_id"], r["name"]): _costar_state(r) for r in rows}))
            self._costars = points[::-1]
        return self._costars

    def costar_keys(self) -> list[tuple[int, str]]:
        """任一时点出现过的 ``(metadata_id, name)``."""
        return sorted({key for _, _, states in self._costar_states() for key in states})

    def costar_timeline(self, metadata_id: int, name: str) -> CostarTimeline:
        points = tuple(
            CostarPoint(found_in, taken, states.get((metadata_id, name)))
            for found_in, taken, states in self._costar_states()
        )
        changes = tuple(
            CostarChange(earlier=earlier, later=later)
            for earlier, later in pairwise(points)
            if (earlier.state.signature if earlier.state else None) != (later.state.signature if later.state else None)
        )
        return CostarTimeline(metadata_id, name, points, changes)

    # --- 演员更正与改名 ---

    def actor_corrections(
        self, *, actor_id: int | None = None, kinds: Collection[str] | None = None
    ) -> list[CorrectionRecord]:
        """演员更正记录 (拆人 ``split``、并人撤销 ``unmerge``、别名移出等). 现库与备份合并 (演员删掉时记录跟着删, 只备份里还有),
        同一条取最新的一份."""
        found: dict[tuple[int, str], CorrectionRecord] = {}
        clauses, params = ["1 = 1"], list[object]()
        if actor_id is not None:
            clauses.append("actor_id = ?")
            params.append(actor_id)
        if kinds is not None:
            clauses.append(f"kind IN ({','.join('?' * len(kinds))})")
            params.extend(kinds)
        sql = f"SELECT * FROM actor_corrections WHERE {' AND '.join(clauses)}"
        for name, _taken, path, immutable in self._main_dbs():
            if not self._query_main(
                path, immutable, "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", ("actor_corrections",)
            ):
                continue
            for row in self._query_main(path, immutable, sql, tuple(params)):
                found.setdefault(
                    (row["id"], row["batch_id"]),
                    CorrectionRecord(
                        correction_id=row["id"],
                        batch_id=row["batch_id"],
                        actor_id=row["actor_id"],
                        kind=row["kind"],
                        target=row["target"],
                        old_value=_json(row["old_value"]),
                        new_value=_json(row["new_value"]),
                        reason=row["reason"],
                        evidence=_json(row["evidence"], {}),
                        applied_by=row["applied_by"],
                        created_at=parse_time(row["created_at"]),
                        reverted_at=parse_time(row["reverted_at"]),
                        found_in=name,
                    ),
                )
        return sorted(
            found.values(), key=lambda item: (item.created_at or datetime.min.replace(tzinfo=UTC), item.batch_id)
        )

    def actor_renames(self) -> list[ActorRename]:
        """按演员 id 比相邻时点 (备份从早到晚, 现库最后) 的展示名. 两个时点之间改过又改回的看不出来."""
        previous: dict[int, tuple[str, str, datetime | None]] = {}
        out: list[ActorRename] = []
        for name, taken, path, immutable in reversed(list(self._main_dbs())):
            for row in self._query_main(path, immutable, "SELECT id, name, created_at FROM actors", ()):
                actor_id, shown = int(row["id"]), str(row["name"])
                before = previous.get(actor_id)
                born = parse_time(row["created_at"])
                # 建得比上一个时点还晚的是重用了号的另一位, 不算改名
                reused = before is not None and before[2] is not None and born is not None and born > before[2]
                if before is not None and before[0] != shown and not reused:
                    out.append(
                        ActorRename(
                            actor_id=actor_id,
                            old_name=before[0],
                            new_name=shown,
                            earlier_in=before[1],
                            earlier_at=before[2],
                            later_in=name,
                            later_at=taken,
                        )
                    )
                previous[actor_id] = (shown, name, taken)
        return out

    # --- 重算结果 ---

    def recompute_results(
        self, *, metadata_id: int | None = None, number: str | None = None, run_id: str | None = None
    ) -> list[RecomputeRecord]:
        """``lineage.db`` 的重算结果 (含已被取代的历史行), 从早到晚; 条件至少给一个."""
        wanted = {"metadata_id": metadata_id, "number": number, "run_id": run_id}
        given = {key: value for key, value in wanted.items() if value is not None}
        if not given:
            raise ValueError("metadata_id / number / run_id 至少给一个")
        conn = self._optional(LINEAGE_DB_NAME)
        if conn is None or "detail" not in _columns(conn, "recompute_results"):
            return []
        where = " AND ".join(f"{key} = ?" for key in given)
        sql = f"SELECT * FROM recompute_results WHERE {where} ORDER BY id"
        out: list[RecomputeRecord] = []
        for row in conn.execute(sql, tuple(given.values())):
            try:
                detail = unpack_detail(row["detail"])
            except (zstd.ZstdError, ValueError) as exc:
                self._skip(self.data_dir / LINEAGE_DB_NAME, ValueError(f"重算结果 {row['id']} 解不开: {exc}"))
                detail = {}
            out.append(
                RecomputeRecord(
                    result_id=row["id"],
                    run_id=row["run_id"],
                    metadata_id=row["metadata_id"],
                    number=row["number"],
                    variant=row["variant"],
                    status=row["status"],
                    changed_fields=tuple(_json(row["changed_fields"], [])),
                    created_at=parse_time(row["created_at"]),
                    detail=detail,
                )
            )
        return out


def _task_record(row: sqlite3.Row, found_in: str) -> TaskRecord:
    keys = row.keys()
    result = _json(row["result"])
    return TaskRecord(
        task_id=row["id"],
        type=row["type"],
        status=row["status"],
        payload=_json(row["payload"], {}),
        result=result if isinstance(result, dict) else None,
        root_task_id=row["root_task_id"] if "root_task_id" in keys else None,
        group_id=row["group_id"] if "group_id" in keys else None,
        operator=row["operator"] if "operator" in keys else None,
        created_at=parse_time(row["created_at"]),
        finished_at=parse_time(row["finished_at"]),
        found_in=found_in,
    )


def _costar_state(row: sqlite3.Row) -> CostarState:
    return CostarState(
        record_id=row["id"],
        status=row["status"],
        reason=row["reason"],
        sources=tuple(_json(row["sources"], [])),
        written=_json(row["written"], {}),
        basis=row["basis"] if "basis" in row.keys() else None,  # noqa: SIM118  (sqlite3.Row 的 in 查的是值)
        updated_at=parse_time(row["updated_at"]),
    )
