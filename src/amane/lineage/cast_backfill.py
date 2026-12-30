"""(fork) 演员表改动依据的补记 (Q336): 把第二层里已有的演员行历史补成 ``cast_changes``; 只写 ``lineage.db``, 主库与备份只读.

步骤: ① 逐片把 ``field_values`` 的演员行历史分批, 相邻两批比名单 (``diff_cast``); ② 刮削路径按当时的记录 (任务结果、重算 detail、
共演记录历史) 与当时有效的快照重建 ``CastSignals``, 交解释器; 别的写入路径按 ``ORIGIN_REASONS`` 给原因; ③ 共演记录历史里状态变了的
补 ``costar_status`` 行, 依据为空的旧条目补一行依据摘要; ④ 导入线程审核清单. 每一页一个事务.

可信度: 原因出自当时的记录 → ``recorded``; 只靠快照推出来的 → ``reconstructed``; 什么都没找到 → ``unknown`` + ``evidence_lost``.

可中断、可重跑: 一批名单已有同锚的 ``cast_changes`` 行就整批跳过 (实时写过的也算), 另有 ``event_key`` 去重; 全部做完才在
``lineage_repairs`` 记 ``cast_changes_backfill_v1``.

读取器 (``lineage/cast_backfill_sources.py``) 的接口见 ``cast_backfill_types``; 解释器、触发、反证经 ``Hooks`` 注入.
"""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import json
import os
import sqlite3
from collections.abc import Awaitable, Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import aiosqlite
import structlog

from ..aggregate import cast_explain
from ..aggregate.actor_merge import costar_pieces, site_group
from ..aggregate.cast_explain import CastSignals
from ..build_info import code_version
from ..crawlers.actor.film_numbers import expand_listed_numbers
from ..crawlers.parsing import fold_number
from ..db.models import TaskType
from ..db.repos.costars import APPROVED, UNREVOKED, CostarsRepoMixin
from ..handlers.models import CastBackfillSummary, LineageBackfillPayload
from ..utils.name_key import match_key
from . import append_only as ao
from . import cast_changes as cc
from . import trigger as lineage_trigger
from .cast_backfill_types import BackfillReader, CorrectionLike, SnapshotLike, TaskLike
from .cast_review_import import read_review_dir

if TYPE_CHECKING:
    from ..db.repository import Repository

logger = structlog.get_logger()

REPAIR_NAME = "cast_changes_backfill_v1"
READER_MODULE = "amane.lineage.cast_backfill_sources"
REVIEW_DIR_ENV = "AMANE_CAST_REVIEW_DIR"
REVIEW_DIR_NAME = "cast_reviews"

_PAGE = 100
_SAME_SECOND = timedelta(seconds=2)
"""``field_values`` 的时间只到秒; 同一次写入的快照与任务可能晚零点几秒."""
_CORRECTION_WINDOW = timedelta(minutes=10)
_OLD_REASONS = frozenset({"single_source", "page_counter", "page_unmatched", "page_unverified"})
_MANUAL_NOTE = "手改或接口写, 当时未记操作人"
_CORRECTION_KINDS = {
    "actor_split": ("split",),
    "actor_split_revert": ("split",),
    "actor_relink": ("unmerge", "split"),
    "actor_alias_reassign": ("alias",),
}
_REPAIRS_DDL = (
    "CREATE TABLE IF NOT EXISTS lineage_repairs ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, applied_at TEXT NOT NULL, rows INTEGER NOT NULL, "
    "code_version TEXT NOT NULL, detail TEXT)"
)

Progress = Callable[[int, int], Awaitable[None]]


@dataclass(frozen=True, slots=True, kw_only=True)
class Hooks:
    """补记用到的别路实现; 测试换假的."""

    annotate: Callable[[Sequence[cc.CastChange], CastSignals], list[cc.CastChange]] = cast_explain.annotate_all
    resolve_trigger: Callable[..., cc.CastTrigger] = lineage_trigger.resolve_trigger
    origin_trigger: Callable[..., cc.CastTrigger] = lineage_trigger.trigger_for_origin
    coverage_gaps: Callable[..., list[cc.CoverageGap]] | None = field(
        default_factory=lambda: getattr(CostarsRepoMixin, "_coverage_gaps", None)
    )


def reader_available() -> bool:
    return importlib.util.find_spec(READER_MODULE) is not None


def open_reader(data_dir: Path) -> BackfillReader:
    return importlib.import_module(READER_MODULE).CastBackfillSources(data_dir)


def default_review_dir(data_dir: Path) -> Path:
    """审核清单目录: 环境变量 ``AMANE_CAST_REVIEW_DIR``, 没设就用数据目录下的 ``cast_reviews``."""
    configured = os.environ.get(REVIEW_DIR_ENV)
    return Path(configured) if configured else data_dir / REVIEW_DIR_NAME


def _query(path: Path, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=60)) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(sql, tuple(params)).fetchall()


def _loads(value: Any, default: Any) -> Any:
    if not isinstance(value, str | bytes) or not value:
        return default
    try:
        return json.loads(value)
    except ValueError:
        return default


def _moment(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        return datetime.fromisoformat(f"{value}+00:00")
    return parsed


def _iso(value: datetime) -> str:
    return value.isoformat(timespec="seconds")


def _status(state: Any) -> str | None:
    """主库按枚举名存状态 (``ADOPTED``); 这里一律用取值 (``adopted``)."""
    return str(state.status).lower() if state is not None else None


def _name_keys(name: str) -> frozenset[str]:
    return frozenset(k for k in (match_key(piece) for piece in costar_pieces(name)) if k)


class ActorBook:
    """当时名单写法 → 演员 id: 展示名、别名表、改名记录; 定不出唯一一位返回空. 只读现库 (连着哪部片只用来在同名里挑)."""

    def __init__(self, data_dir: Path, renames: Sequence[tuple[int, str, str]]) -> None:
        main = data_dir / "amane.db"
        self._display: dict[str, set[int]] = {}
        self._keys: dict[str, set[int]] = {}
        self.provider_ids: dict[int, dict[str, str]] = {}
        for row in _query(main, "SELECT id, name, provider_ids FROM actors"):
            self._display.setdefault(row["name"], set()).add(row["id"])
            self._add(row["name"], row["id"])
            self.provider_ids[row["id"]] = _loads(row["provider_ids"], {})
        for row in _query(main, "SELECT actor_id, name FROM actor_aliases"):
            self._add(row["name"], row["actor_id"])
        self.renames: dict[str, str] = {}
        for actor_id, old, new in renames:
            self.renames[old] = new
            self._add(old, actor_id)
        self._films: dict[int, set[int]] = {}
        for row in _query(main, "SELECT metadata_id, actor_id FROM metadata_actors"):
            self._films.setdefault(row["metadata_id"], set()).add(row["actor_id"])
        self.films: dict[int, tuple[str, str, str | None]] = {}
        self.releases: dict[str, str] = {}
        for row in _query(main, "SELECT id, number, variant, release FROM metadata"):
            release = str(row["release"])[:10] if row["release"] else None
            self.films[row["id"]] = (row["number"], row["variant"] or "", release)
            if release:
                self.releases[fold_number(row["number"])] = release

    def _add(self, name: str, actor_id: int) -> None:
        for key in _name_keys(name):
            self._keys.setdefault(key, set()).add(actor_id)

    def resolve(self, name: str, metadata_id: int | None) -> int | None:
        found = self._display.get(name) or set().union(*(self._keys.get(k, set()) for k in _name_keys(name)), set())
        if len(found) > 1 and metadata_id is not None:
            found = found & self._films.get(metadata_id, set())
        return next(iter(found)) if len(found) == 1 else None

    def same_person(self, a: str, b: str) -> bool:
        if _name_keys(a) & _name_keys(b):
            return True
        first = self.resolve(a, None)
        return first is not None and first == self.resolve(b, None)


@dataclass(frozen=True, slots=True)
class _Batch:
    first_id: int
    judgment_id: int
    metadata_id: int | None
    task_id: int | None
    source: str
    decided_by: str | None
    at: str
    names: tuple[str, ...]
    before: tuple[str, ...] | None
    emptied_at: str | None


def _batches(rows: Sequence[sqlite3.Row]) -> list[_Batch]:
    """按写入次序分批: 判定、任务、写入路径变了, 或 ``item_index`` 不再递增, 就是新一批."""
    groups: list[list[sqlite3.Row]] = []
    for row in rows:
        last = groups[-1][-1] if groups else None
        if (
            last is None
            or row["item_index"] <= last["item_index"]
            or any(row[k] != last[k] for k in ("judgment_id", "task_id", "source"))
        ):
            groups.append([row])
        else:
            groups[-1].append(row)
    out: list[_Batch] = []
    for group in groups:
        head = group[0]
        before = _loads(head["before_value"], None)
        emptied = all(r["superseded_by"] == 0 for r in group)
        out.append(
            _Batch(
                head["id"],
                head["judgment_id"],
                head["metadata_id"],
                head["task_id"],
                head["source"],
                head["decided_by"],
                head["created_at"],
                tuple(str(_loads(r["value"], r["value"])) for r in group),
                tuple(str(n) for n in before) if isinstance(before, list) else None,
                head["superseded_at"] if emptied else None,
            )
        )
    return out


@dataclass(frozen=True, slots=True)
class _Event:
    """名单的一次改动: 改前 → 改后."""

    batch: _Batch
    before: tuple[str, ...]
    anchor: str
    judgment_id: int
    task_id: int | None
    source: str
    decided_by: str | None
    at: str
    after: tuple[str, ...]


@dataclass(slots=True)
class _PersonFacts:
    record_refs: list[str] = field(default_factory=list)
    """当时的记录里提到她的出处."""
    listings: list[cc.SiteListing] = field(default_factory=list)
    pages: list[cc.PageListing] = field(default_factory=list)
    refs: list[str] = field(default_factory=list)
    counter: list[cc.CoverageGap] = field(default_factory=list)


class _Worker:
    """全部读取与计算; 固定在一个线程里跑 (读取器的连接只能在建它的线程里用)."""

    def __init__(self, data_dir: Path, lineage_path: Path, reader: BackfillReader, hooks: Hooks) -> None:
        self.data_dir = data_dir
        self.lineage_path = lineage_path
        self.reader = reader
        self.hooks = hooks
        self.book = ActorBook(data_dir, [(r.actor_id, r.old_name, r.new_name) for r in reader.actor_renames()])
        self.corrections: Sequence[CorrectionLike] = reader.actor_corrections()
        self.runs: dict[str, dict[str, Any]] = {
            r["run_id"]: _loads(r["params"], {}) for r in self._optional("recompute_runs", "run_id, params")
        }
        self.reruns: dict[str, list[str]] = {}
        for row in self._optional("rule_change_reruns", "run_id, rule_change_id"):
            if row["run_id"]:
                self.reruns.setdefault(row["run_id"], []).append(row["rule_change_id"])
        self.identity: dict[int, list[sqlite3.Row]] = {}
        for row in _query(
            data_dir / "amane.db",
            "SELECT actor_id, site, status, snapshot_fetched_at, assessed_at FROM actor_identity_records",
        ):
            self.identity.setdefault(row["actor_id"], []).append(row)
        self._listed: dict[int, frozenset[str]] = {}

    def _optional(self, table: str, columns: str) -> list[sqlite3.Row]:
        if not _query(self.lineage_path, "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)):
            return []
        return _query(self.lineage_path, f"SELECT {columns} FROM {table} WHERE superseded_by IS NULL")

    def films(self) -> list[tuple[int, str, str]]:
        rows = _query(
            self.lineage_path,
            "SELECT number, variant, MAX(metadata_id) AS mid FROM field_values WHERE field = 'actors' "
            "AND number <> '*' GROUP BY number, variant ORDER BY mid, number, variant",
        )
        return [(int(r["mid"] or 0), r["number"], r["variant"]) for r in rows]

    def close(self) -> None:
        self.reader.close()

    # --- 名单改动 ---

    def _events(self, number: str, variant: str, batches: Sequence[_Batch]) -> list[_Event]:
        events: list[_Event] = []
        previous: _Batch | None = None
        for batch in batches:
            before = batch.before
            if previous is not None:
                if previous.emptied_at is not None:
                    events.append(self._emptied(number, variant, previous))
                    before = ()
                else:
                    before = previous.names
            elif before is None and self._had_no_actors(number, variant, batch.judgment_id):
                before = ()
            if before is not None:
                events.append(
                    _Event(
                        batch,
                        before,
                        cc.values_anchor(batch.first_id),
                        batch.judgment_id,
                        batch.task_id,
                        batch.source,
                        batch.decided_by,
                        batch.at,
                        batch.names,
                    )
                )
            previous = batch
        if previous is not None and previous.emptied_at is not None:
            events.append(self._emptied(number, variant, previous))
        return events

    def _had_no_actors(self, number: str, variant: str, judgment_id: int) -> bool:
        """这批之前已有判定记过别的字段却没有演员行: 当时名单是空的."""
        return bool(
            _query(
                self.lineage_path,
                "SELECT 1 FROM field_values WHERE number = ? AND variant = ? AND judgment_id > 0 AND judgment_id < ? "
                "LIMIT 1",
                (number, variant, judgment_id),
            )
        )

    def _emptied(self, number: str, variant: str, batch: _Batch) -> _Event:
        assert batch.emptied_at is not None
        rows = _query(
            self.lineage_path,
            "SELECT id, task_id, source, decided_by FROM identity_judgments WHERE number = ? AND variant = ? "
            "AND created_at <= ? ORDER BY id DESC LIMIT 1",
            (number, variant, batch.emptied_at),
        )
        judgment = rows[0] if rows else None
        newer = judgment is not None and judgment["id"] != batch.judgment_id
        return _Event(
            batch,
            batch.names,
            cc.emptied_anchor(batch.first_id),
            judgment["id"] if judgment is not None else batch.judgment_id,
            judgment["task_id"] if newer else None,
            judgment["source"] if newer else "field_empty",
            judgment["decided_by"] if newer else None,
            batch.emptied_at,
            (),
        )

    def film_changes(self, mid: int, number: str, variant: str, seen: set[str]) -> tuple[list[cc.CastChange], int]:
        """一部片要补的行与比过的名单批数; ``seen`` 是已经有行的事件锚."""
        rows = _query(
            self.lineage_path,
            "SELECT id, judgment_id, metadata_id, task_id, item_index, value, created_at, superseded_at, "
            "superseded_by, source, decided_by, before_value FROM field_values "
            "WHERE number = ? AND variant = ? AND field = 'actors' ORDER BY id",
            (number, variant),
        )
        out: list[cc.CastChange] = []
        events = self._events(number, variant, _batches(rows))
        for event in events:
            if event.anchor in seen:
                continue
            metadata_id = event.batch.metadata_id or mid or None
            members_before = [cc.CastMember(n, self.book.resolve(n, metadata_id)) for n in event.before]
            members_after = [cc.CastMember(n, self.book.resolve(n, metadata_id)) for n in event.after]
            changes = cc.diff_cast(
                members_before,
                members_after,
                metadata_id=metadata_id,
                number=number,
                variant=variant,
                renames=self.book.renames,
            )
            if not changes:
                continue
            changes = [
                replace(
                    c,
                    judgment_id=event.judgment_id,
                    task_id=event.task_id,
                    anchor=event.anchor,
                    occurred_at=event.at,
                    source=event.source,
                    decided_by=event.decided_by,
                )
                for c in changes
            ]
            if event.source in cc.ORIGIN_REASONS or event.source == "field_empty":
                out.extend(self._from_origin(event, changes))
            else:
                out.extend(self._from_scrape(event, changes))
        return out, len(events)

    def _from_origin(self, event: _Event, changes: list[cc.CastChange]) -> list[cc.CastChange]:
        """手改、改名、拆分等写入路径: 原因由路径本身定 (当时记下的)."""
        default = cc.ORIGIN_REASONS.get(event.source)
        at = _moment(event.at)
        out: list[cc.CastChange] = []
        for change in changes:
            refs: dict[str, Any] = {}
            for item in self.corrections:
                if (
                    item.kind in _CORRECTION_KINDS.get(event.source, ())
                    and item.actor_id in (change.actor_id, change.actor_id_before)
                    and item.created_at is not None
                    and abs(item.created_at - at) <= _CORRECTION_WINDOW
                ):
                    refs = {"actor_correction_id": item.correction_id, "batch_id": item.batch_id}
            reason = default[0] if default else cc.Reason.UNEXPLAINED
            detail = f"更正记录 {refs['actor_correction_id']}" if refs else ""
            out.append(
                replace(
                    change,
                    reason=reason,
                    reason_text=cc.render_reason_text(
                        reason,
                        person=change.person,
                        person_before=change.person_before,
                        decided_by=event.decided_by,
                        detail=detail,
                    ),
                    signal=f"origin:{event.source}",
                    triggered_by=self.hooks.origin_trigger(event.source, task_id=event.task_id, refs=refs),
                    certainty=cc.Certainty.RECORDED,
                    evidence_from=(f"field_values:{event.batch.first_id}",),
                    note=_MANUAL_NOTE if event.source == "write_fields" else None,
                )
            )
        return out

    def _trigger(self, event: _Event, task: TaskLike | None) -> cc.CastTrigger:
        tasks: dict[int, lineage_trigger.TaskInfo] = {}
        for item in (task, task.root if task is not None else None):
            if item is not None:
                tasks[item.task_id] = lineage_trigger.TaskInfo(
                    id=item.task_id,
                    type=item.type,
                    payload=item.payload,
                    result=item.result,
                    root_task_id=item.root_task_id,
                    group_id=item.group_id,
                    operator=item.operator,
                    created_at=_iso(item.created_at) if item.created_at else None,
                    found_in=item.found_in,
                )
        return self.hooks.resolve_trigger(
            event.task_id, tasks=tasks, runs=self.runs, reruns=self.reruns, source=event.source
        )

    def _from_scrape(self, event: _Event, changes: list[cc.CastChange]) -> list[cc.CastChange]:
        metadata_id = changes[0].metadata_id
        number = changes[0].number
        at = _moment(event.at) + _SAME_SECOND
        task = self.reader.task_result(event.task_id, at) if event.task_id is not None else None
        result: Mapping[str, Any] = (task.result or {}) if task is not None else {}
        recompute = None
        if task is not None and task.run_id and metadata_id is not None:
            found = self.reader.recompute_results(metadata_id=metadata_id, run_id=task.run_id)
            recompute = found[-1] if found else None
        detail: Mapping[str, Any] = recompute.detail if recompute is not None else {}
        snapshots = self.reader.movie_snapshots(number, at, metadata_id=metadata_id)

        costars: list[dict[str, Any]] = [dict(e) for e in result.get("costars") or []]
        task_ref = f"task_result:{task.task_id}@{task.found_in}" if task is not None else ""
        record_names: list[tuple[str, str]] = [(str(e.get("name")), task_ref) for e in costars]
        actor_sources: Mapping[str, Sequence[str]] = result.get("actor_sources") or {}
        record_names += [(name, task_ref) for name in actor_sources]
        warnings = [w for w in result.get("warnings") or [] if isinstance(w, str) and ":" in w]
        record_names += [(w.split(":", 1)[1].strip(), task_ref) for w in warnings]
        for entry in detail.get("costar_changes") or []:
            if str(entry).startswith("+") and "|" in str(entry):
                name, reason = str(entry)[1:].rsplit("|", 1)
                costars.append({"name": name, "status": "pending", "reason": reason})
                record_names.append((name, recompute.ref if recompute is not None else ""))
        agreed = result.get("agreed_cast") or detail.get("agreed_cast") or []
        record_names += [(str(n), task_ref or (recompute.ref if recompute else "")) for g in agreed for n in g]

        facts: dict[str, _PersonFacts] = {}
        adopted: list[str] = []
        revoked: list[str] = []
        evidence: dict[str, cc.CastEvidence] = {}
        counter: dict[str, list[cc.CoverageGap]] = {}
        for change in changes:
            person = change.person
            fact = facts[person] = _PersonFacts()
            for name, ref in record_names:
                if ref and self.book.same_person(name, person):
                    fact.record_refs.append(ref)
            self._record_state(change, at, costars, fact, adopted, revoked)
            self._listings(person, change.actor_id, snapshots, fact)
            for name, sites in actor_sources.items():
                if self.book.same_person(name, person):
                    have = {item.site for item in fact.listings}
                    fact.listings += [
                        cc.SiteListing(site=s, group=site_group(s), written=name) for s in sites if s not in have
                    ]
            if change.actor_id is not None:
                self._pages(number, change.actor_id, at, fact)
                if change.change is cc.ChangeKind.REMOVED:
                    fact.counter = self._gaps(change.actor_id, metadata_id, number, at)
            if fact.counter:
                counter[person] = fact.counter
            evidence[person] = cc.CastEvidence(
                person=person,
                actor_id=change.actor_id,
                in_cast=change.change is not cc.ChangeKind.REMOVED,
                listings=tuple(fact.listings),
                pages=tuple(fact.pages),
            )

        signals = CastSignals(
            evidence=evidence,
            costars=costars,
            merge_warnings=warnings,
            field_notes=list((result.get("field_notes") or {}).get("actors") or []),
            rescue_notes=list(result.get("rescue_notes") or []),
            agreed_cast=agreed,
            counter=counter,
            excluded_sources=[str(e.get("site")) for e in result.get("excluded_sources") or []],
            adopted=adopted,
            revoked=revoked,
            same_person=self.book.same_person,
        )
        trigger = self._trigger(event, task)
        annotated = self.hooks.annotate(changes, signals)
        searched = [
            f"task_result:{event.task_id}" if event.task_id is not None else "task_result",
            "recompute_results",
            "costar_records",
            "snapshot:movie",
            "snapshot:actor",
        ]
        return [self._graded(c, facts[c.person], snapshots, searched, trigger) for c in annotated]

    def _graded(
        self,
        change: cc.CastChange,
        fact: _PersonFacts,
        snapshots: Sequence[SnapshotLike],
        searched: Sequence[str],
        trigger: cc.CastTrigger,
    ) -> cc.CastChange:
        refs = list(fact.record_refs) + fact.refs
        removed = change.change is cc.ChangeKind.REMOVED
        if removed and not fact.listings:
            refs += [s.ref for s in snapshots]
        refs_found = tuple(dict.fromkeys(refs))
        if fact.record_refs:
            certainty = cc.Certainty.RECORDED
        elif fact.listings or fact.pages or fact.counter or (removed and snapshots):
            certainty = cc.Certainty.RECONSTRUCTED
        else:
            return replace(
                change,
                reason=cc.Reason.EVIDENCE_LOST,
                reason_text=cc.render_reason_text(cc.Reason.EVIDENCE_LOST, searched="、".join(searched)),
                signal=None,
                certainty=cc.Certainty.UNKNOWN,
                searched=tuple(searched),
                evidence_from=(),
                triggered_by=trigger,
            )
        return replace(change, certainty=certainty, evidence_from=refs_found, triggered_by=trigger)

    def _record_state(
        self,
        change: cc.CastChange,
        at: datetime,
        costars: list[dict[str, Any]],
        fact: _PersonFacts,
        adopted: list[str],
        revoked: list[str],
    ) -> None:
        """当时的共演记录: 取改动时刻之后第一个时点 (没有就取最后一个) 里、更新时间不晚于改动时刻的那一条."""
        if change.metadata_id is None:
            return
        timeline = self.reader.costar_timeline(change.metadata_id, change.person)
        usable = [
            p
            for p in timeline.points
            if p.state is not None and (p.state.updated_at is None or p.state.updated_at <= at)
        ]
        if not usable:
            return
        point = next((p for p in usable if p.at is None or p.at >= at), usable[-1])
        state = point.state
        assert state is not None
        fact.record_refs.append(f"backup:{point.found_in}")
        if _status(state) == "revoked":
            revoked.append(change.person)
        elif state.reason == APPROVED:
            adopted.append(change.person)
        if not any(self.book.same_person(str(e.get("name")), change.person) for e in costars):
            costars.append(
                {
                    "name": change.person,
                    "status": _status(state),
                    "reason": state.reason,
                    "sources": list(state.sources),
                    "written": dict(state.written),
                    "basis": state.basis,
                }
            )

    def _listings(
        self, person: str, actor_id: int | None, snapshots: Sequence[SnapshotLike], fact: _PersonFacts
    ) -> None:
        own_ids = self.book.provider_ids.get(actor_id, {}) if actor_id is not None else {}
        for snap in snapshots:
            site = snap.site_key
            for item in snap.payload.get("actors") or []:
                written = str(item.get("name") or "")
                person_id = item.get("source_person_id")
                if not written or not (
                    self.book.same_person(written, person)
                    or (person_id is not None and own_ids.get(site.split(":", 1)[0]) == person_id)
                ):
                    continue
                fact.listings.append(
                    cc.SiteListing(
                        site=site,
                        group=site_group(site),
                        written=written,
                        person_id=person_id,
                        url=snap.detail_url,
                        fetched_at=_iso(snap.fetched_at) if snap.fetched_at else None,
                    )
                )
                fact.refs.append(snap.ref)
                break

    def _films_of(self, snap: SnapshotLike) -> frozenset[str]:
        cached = self._listed.get(snap.snapshot_id)
        if cached is None:
            numbers = snap.payload.get("film_numbers") or []
            cached = self._listed[snap.snapshot_id] = frozenset(
                fold_number(n) for n in expand_listed_numbers(n for n in numbers if isinstance(n, str))
            )
        return cached

    def _pages(self, number: str, actor_id: int, at: datetime, fact: _PersonFacts) -> None:
        verdicts = {r["site"]: r["status"] for r in self.identity.get(actor_id, ())}
        folded = fold_number(number)
        for snap in self.reader.actor_snapshots(actor_id, at):
            if folded not in self._films_of(snap):
                continue
            fact.pages.append(
                cc.PageListing(
                    site=snap.site_key,
                    actor_id=actor_id,
                    url=snap.detail_url,
                    fetched_at=_iso(snap.fetched_at) if snap.fetched_at else None,
                    verdict=verdicts.get(snap.site_key),
                )
            )
            fact.refs.append(snap.ref)

    def _gaps(self, actor_id: int, metadata_id: int | None, number: str, at: datetime) -> list[cc.CoverageGap]:
        """当时的反证: 同一套覆盖期判断, 喂当时有效的资料页快照; 身份核对结论取现库的."""
        if self.hooks.coverage_gaps is None:
            return []
        film = self.book.films.get(metadata_id) if metadata_id is not None else None
        release = film[2] if film else None
        if release is None:
            return []
        snaps = {s.site_key: s for s in self.reader.actor_snapshots(actor_id, at)}
        accepted: list[Any] = []
        dates: dict[tuple[int, str], list[str]] = {}
        raws: dict[int, dict[str, Any]] = {actor_id: {site: dict(s.payload) for site, s in snaps.items()}}
        for row in self.identity.get(actor_id, ()):
            snap = snaps.get(row["site"])
            if row["status"] != "accepted" or snap is None:
                continue
            accepted.append(
                SimpleNamespace(
                    actor_id=actor_id,
                    site=row["site"],
                    snapshot_fetched_at=_iso(snap.fetched_at) if snap.fetched_at else row["snapshot_fetched_at"],
                    assessed_at=_moment(str(row["assessed_at"])),
                )
            )
            dates[(actor_id, row["site"])] = [
                self.book.releases[n] for n in self._films_of(snap) if n in self.book.releases
            ]
        if not accepted:
            return []
        return self.hooks.coverage_gaps(accepted, raws, release, dates, number=number)

    # --- 共演记录 ---

    def costar_changes(self, mid: int, name: str, recorded: Sequence[tuple[str | None, str]]) -> list[cc.CastChange]:
        """这条共演记录在各时点间状态 / 原因变了的, 加上依据为空的旧条目的一行摘要. ``recorded`` 是已有行的 (改后状态, 发生时间)."""
        film = self.book.films.get(mid)
        if film is None:
            return []
        number, variant, _release = film
        actor_id = self.book.resolve(name, mid)
        timeline = self.reader.costar_timeline(mid, name)
        base: dict[str, Any] = {
            "metadata_id": mid,
            "number": number,
            "variant": variant,
            "change": cc.ChangeKind.COSTAR_STATUS,
            "person": name,
            "person_key": cc.person_key(name, actor_id),
            "actor_id": actor_id,
            "source": "costar",
        }
        out: list[cc.CastChange] = []
        for item in timeline.changes:
            old, new = item.earlier.state, item.later.state
            status_before = _status(old)
            status_after = _status(new)
            reason_before = old.reason if old else None
            reason_after = new.reason if new else None
            if (status_before, reason_before) == (status_after, reason_after):
                continue
            after_at = item.earlier.at
            moment = item.later.at or (new.updated_at if new else None) or after_at
            if moment is None:
                continue
            occurred = _iso(moment)
            floor = _iso(after_at) if after_at else ""
            if any(state == status_after and when >= floor for state, when in recorded):
                continue
            by_person = status_after == "revoked" or reason_after in (APPROVED, UNREVOKED)
            reason = cc.Reason.COSTAR_DECIDED if by_person else cc.Reason.COSTAR_RECOMPUTED
            refs = tuple(
                f"backup:{p.found_in}" if p.at is not None else f"live:{p.found_in}" for p in (item.earlier, item.later)
            )
            out.append(
                cc.CastChange(
                    **base,
                    reason=reason,
                    reason_text=cc.render_reason_text(
                        reason,
                        status_before=status_before or "无记录",
                        status_after=status_after or "无记录",
                        detail=reason_after or "",
                    )
                    + f"（在 {floor or '?'} 到 {occurred} 之间）",
                    costar=cc.CostarTransition(
                        record_id=new.record_id if new else None,
                        status_before=status_before,
                        status_after=status_after,
                        reason_before=reason_before,
                        reason_after=reason_after,
                        basis=new.basis if new else None,
                    ),
                    certainty=cc.Certainty.RECONSTRUCTED,
                    evidence_from=refs,
                    occurred_at=occurred,
                    occurred_after=floor or None,
                    anchor=cc.costar_anchor(status_before, status_after, occurred),
                )
            )
        if not out and not recorded:
            summary = self._old_costar(base, actor_id, timeline.points[-1].state if timeline.points else None)
            if summary is not None:
                out.append(summary)
        return out

    def _old_costar(self, base: dict[str, Any], actor_id: int | None, state: Any) -> cc.CastChange | None:
        """现库里依据为空的旧共演记录: 按它更新时刻有效的快照写一行依据摘要 (接口在 ``basis`` 为空时读它)."""
        status = _status(state)
        if status is None or state.basis or state.updated_at is None:
            return None
        if not (state.reason in _OLD_REASONS or (status == "adopted" and state.reason == "profile_backed")):
            return None
        at = state.updated_at + _SAME_SECOND
        fact = _PersonFacts()
        snapshots = self.reader.movie_snapshots(base["number"], at, metadata_id=base["metadata_id"])
        self._listings(base["person"], actor_id, snapshots, fact)
        if actor_id is not None:
            self._pages(base["number"], actor_id, at, fact)
            fact.counter = self._gaps(actor_id, base["metadata_id"], base["number"], at)
        parts: list[str] = []
        if fact.listings:
            parts.append("列了她的来源：" + "、".join(dict.fromkeys(i.site for i in fact.listings)))
        if fact.pages:
            parts.append("本人资料页列了本片：" + "、".join(dict.fromkeys(i.site for i in fact.pages)))
        for gap in fact.counter:
            near = f"；相邻 {'、'.join(gap.neighbors)} 在表里" if gap.neighbors else ""
            parts.append(f"反证：{gap.site} 资料页覆盖 {gap.low} 至 {gap.high} 却没有本片{near}")
        occurred = _iso(state.updated_at)
        if parts:
            reason, certainty = cc.Reason.COSTAR_RECOMPUTED, cc.Certainty.RECONSTRUCTED
            text = "；".join(parts)
            searched: tuple[str, ...] = ()
        else:
            reason, certainty = cc.Reason.EVIDENCE_LOST, cc.Certainty.UNKNOWN
            searched = ("snapshot:movie", "snapshot:actor")
            text = cc.render_reason_text(reason, searched="、".join(searched))
        return cc.CastChange(
            **base,
            reason=reason,
            reason_text=text,
            listings=tuple(fact.listings),
            pages=tuple(fact.pages),
            counter=tuple(fact.counter),
            costar=cc.CostarTransition(
                record_id=state.record_id,
                status_before=status,
                status_after=status,
                reason_before=state.reason,
                reason_after=state.reason,
                basis=text,
            ),
            certainty=certainty,
            evidence_from=tuple(dict.fromkeys(fact.refs)),
            searched=searched,
            occurred_at=occurred,
            anchor=cc.costar_anchor(status, status, occurred),
        )


async def backfill_done(lineage_path: Path) -> bool:
    async with aiosqlite.connect(lineage_path, timeout=60) as conn:
        await conn.execute(_REPAIRS_DDL)
        async with conn.execute("SELECT 1 FROM lineage_repairs WHERE name = ? LIMIT 1", (REPAIR_NAME,)) as cur:
            return await cur.fetchone() is not None


async def backfill_needed(lineage_path: Path) -> bool:
    """还没补过、第二层里有演员行、读取器在: 启动时该排一次."""
    if not reader_available() or not lineage_path.is_file() or await backfill_done(lineage_path):
        return False
    async with aiosqlite.connect(lineage_path, timeout=60) as conn:
        async with conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='field_values'") as cur:
            if await cur.fetchone() is None:
                return False
        async with conn.execute("SELECT 1 FROM field_values WHERE field = 'actors' LIMIT 1") as cur:
            return await cur.fetchone() is not None


async def queue_cast_backfill(repo: Repository, lineage_path: Path) -> None:
    """启动时调: 需要补记就排一个只跑 ``cast`` 步的 ``LINEAGE_BACKFILL`` (同类任务在排队或运行时不重复排)."""
    if await backfill_needed(lineage_path):
        await repo.create_task_if_none_active(TaskType.LINEAGE_BACKFILL, LineageBackfillPayload(steps=["cast"]))


class CastBackfill:
    def __init__(
        self,
        data_dir: Path,
        *,
        review_dir: Path | None = None,
        reader_factory: Callable[[Path], BackfillReader] = open_reader,
        hooks: Hooks | None = None,
        page_size: int = _PAGE,
    ) -> None:
        self._data_dir = data_dir
        self._review_dir = review_dir or default_review_dir(data_dir)
        self._reader_factory = reader_factory
        self._hooks = hooks or Hooks()
        self._page = page_size

    async def run(self, lineage_path: Path, progress: Progress | None = None) -> CastBackfillSummary:
        loop = asyncio.get_running_loop()
        pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cast-backfill")
        worker: _Worker | None = None

        def build() -> _Worker:
            return _Worker(self._data_dir, lineage_path, self._reader_factory(self._data_dir), self._hooks)

        try:
            async with aiosqlite.connect(lineage_path, timeout=60) as conn:
                await cc.ensure_cast_tables(conn)
                await conn.execute(_REPAIRS_DDL)
                await conn.commit()
                worker = await loop.run_in_executor(pool, build)
                summary = CastBackfillSummary()
                await self._films(loop, pool, worker, conn, summary, progress)
                await self._costars(loop, pool, worker, conn, summary)
                reviews = await self._reviews(loop, pool, worker, conn)
                summary.backups_read = [b.name for b in worker.reader.backups]
                summary.backups_skipped = [f"{s.path.name}: {s.reason}" for s in worker.reader.skipped]
                summary.done = True
                await conn.execute(
                    "INSERT INTO lineage_repairs (name, applied_at, rows, code_version, detail) VALUES (?, ?, ?, ?, ?)",
                    (
                        REPAIR_NAME,
                        ao.now_iso(),
                        summary.rows_written,
                        code_version(),
                        json.dumps({**summary.model_dump(mode="json"), "reviews": reviews}, ensure_ascii=False),
                    ),
                )
                await conn.commit()
                logger.info("cast backfill completed", rows=summary.rows_written, reviews=reviews["imported"])
                return summary
        finally:
            if worker is not None:
                pool.submit(worker.close)
            pool.shutdown(wait=False)

    async def _write(
        self, conn: aiosqlite.Connection, changes: Sequence[cc.CastChange], summary: CastBackfillSummary
    ) -> None:
        for change in changes:
            outcome = await cc.record_cast_changes(conn, [change], commit=False)
            summary.rows_skipped += outcome.skipped
            if outcome.ids:
                summary.rows_written += 1
                summary.by_certainty[str(change.certainty)] = summary.by_certainty.get(str(change.certainty), 0) + 1
                summary.by_reason[str(change.reason)] = summary.by_reason.get(str(change.reason), 0) + 1
        await conn.commit()

    async def _films(
        self,
        loop: asyncio.AbstractEventLoop,
        pool: ThreadPoolExecutor,
        worker: _Worker,
        conn: aiosqlite.Connection,
        summary: CastBackfillSummary,
        progress: Progress | None,
    ) -> None:
        films = await loop.run_in_executor(pool, worker.films)
        for start in range(0, len(films), self._page):
            page = films[start : start + self._page]
            seen: dict[tuple[str, str], set[str]] = {}
            for _mid, number, variant in page:
                async with conn.execute(
                    f"SELECT DISTINCT anchor FROM {cc.CAST_CHANGES} WHERE number = ? AND variant = ? AND track = ?",
                    (number, variant, str(cc.Track.CAST)),
                ) as cur:
                    seen[(number, variant)] = {str(r[0]) for r in await cur.fetchall()}

            def compute(
                page: list[tuple[int, str, str]] = page, seen: dict[tuple[str, str], set[str]] = seen
            ) -> tuple[list[cc.CastChange], int]:
                changes: list[cc.CastChange] = []
                batches = 0
                for mid, number, variant in page:
                    found, count = worker.film_changes(mid, number, variant, seen[(number, variant)])
                    changes += found
                    batches += count
                return changes, batches

            changes, batches = await loop.run_in_executor(pool, compute)
            await self._write(conn, changes, summary)
            summary.batches += batches
            summary.films_scanned += len(page)
            summary.last_metadata_id = page[-1][0]
            if progress is not None:
                await progress(summary.films_scanned, len(films))

    async def _costars(
        self,
        loop: asyncio.AbstractEventLoop,
        pool: ThreadPoolExecutor,
        worker: _Worker,
        conn: aiosqlite.Connection,
        summary: CastBackfillSummary,
    ) -> None:
        keys = await loop.run_in_executor(pool, worker.reader.costar_keys)
        for start in range(0, len(keys), self._page):
            page = list(keys[start : start + self._page])
            recorded: dict[tuple[int, str], list[tuple[str | None, str]]] = {}
            for mid, name in page:
                async with conn.execute(
                    f"SELECT costar, occurred_at FROM {cc.CAST_CHANGES} "
                    "WHERE metadata_id = ? AND person = ? AND track = ?",
                    (mid, name, str(cc.Track.COSTAR)),
                ) as cur:
                    recorded[(mid, name)] = [
                        (_loads(r[0], {}).get("status_after"), str(r[1])) for r in await cur.fetchall()
                    ]

            def compute(
                page: list[tuple[int, str]] = page,
                recorded: dict[tuple[int, str], list[tuple[str | None, str]]] = recorded,
            ) -> list[cc.CastChange]:
                return [c for mid, name in page for c in worker.costar_changes(mid, name, recorded[(mid, name)])]

            await self._write(conn, await loop.run_in_executor(pool, compute), summary)

    async def _reviews(
        self,
        loop: asyncio.AbstractEventLoop,
        pool: ThreadPoolExecutor,
        worker: _Worker,
        conn: aiosqlite.Connection,
    ) -> dict[str, Any]:
        def read() -> tuple[list[cc.ChangeReview], list[str], list[str]]:
            files = read_review_dir(self._review_dir)
            ids = {(number, variant): mid for mid, (number, variant, _r) in worker.book.films.items()}
            reviews = [
                r if r.metadata_id is not None else replace(r, metadata_id=ids.get((r.number, r.variant)))
                for r in files.reviews
            ]
            return reviews, files.read, files.skipped

        reviews, read_files, skipped = await loop.run_in_executor(pool, read)
        outcome = await cc.record_change_reviews(conn, reviews)
        return {"imported": len(outcome.ids), "already": outcome.skipped, "files": read_files, "skipped": skipped}
