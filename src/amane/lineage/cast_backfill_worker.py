"""(fork) 演员表改动补记 (Q336) 的读取与计算: 把 ``field_values`` 的演员行历史分批、重建依据、给可信度. 只读, 不写任何库.

``Worker`` 固定在一个线程里跑 (读取器的连接只能在建它的线程里用); 写库与任务入口在 ``cast_backfill``.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from ..aggregate import cast_explain
from ..aggregate.actor_merge import costar_pieces, site_group
from ..aggregate.cast_explain import CastSignals
from ..crawlers.actor.film_numbers import expand_listed_numbers
from ..crawlers.parsing import fold_number
from ..db.repos.costars import APPROVED, UNREVOKED, CostarsRepoMixin
from ..sources.safeopen import sqlite_uri
from ..utils.name_key import match_key
from . import cast_changes as cc
from . import trigger as lineage_trigger
from .cast_backfill_types import BackfillReader, CorrectionLike, SnapshotLike, TaskLike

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


@dataclass(frozen=True, slots=True, kw_only=True)
class Hooks:
    """补记用到的别路实现; 测试换假的."""

    annotate: Callable[[Sequence[cc.CastChange], CastSignals], list[cc.CastChange]] = cast_explain.annotate_all
    resolve_trigger: Callable[..., cc.CastTrigger] = lineage_trigger.resolve_trigger
    origin_trigger: Callable[..., cc.CastTrigger] = lineage_trigger.trigger_for_origin
    coverage_gaps: Callable[..., list[cc.CoverageGap]] | None = field(
        default_factory=lambda: getattr(CostarsRepoMixin, "_coverage_gaps", None)
    )


def _query(path: Path, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
    with closing(sqlite3.connect(sqlite_uri(path, "ro"), uri=True, timeout=60)) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(sql, tuple(params)).fetchall()


def loads(value: Any, default: Any) -> Any:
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
            self.provider_ids[row["id"]] = loads(row["provider_ids"], {})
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
        before = loads(head["before_value"], None)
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
                tuple(str(loads(r["value"], r["value"])) for r in group),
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


class Worker:
    """全部读取与计算; 固定在一个线程里跑 (读取器的连接只能在建它的线程里用)."""

    def __init__(self, data_dir: Path, lineage_path: Path, reader: BackfillReader, hooks: Hooks) -> None:
        self.data_dir = data_dir
        self.lineage_path = lineage_path
        self.reader = reader
        self.hooks = hooks
        self.book = ActorBook(data_dir, [(r.actor_id, r.old_name, r.new_name) for r in reader.actor_renames()])
        self.corrections: Sequence[CorrectionLike] = reader.actor_corrections()
        self.runs: dict[str, dict[str, Any]] = {
            r["run_id"]: loads(r["params"], {}) for r in self._optional("recompute_runs", "run_id, params")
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
        judgment_id, task_id, source, decided_by = batch.judgment_id, None, "field_empty", None
        if rows and rows[0]["id"] != batch.judgment_id:  # 清空名单的是一次新判定: 任务与路径照它的
            judgment_id, task_id, source, decided_by = rows[0]
        return _Event(
            batch,
            batch.names,
            cc.emptied_anchor(batch.first_id),
            judgment_id,
            task_id,
            source,
            decided_by,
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
