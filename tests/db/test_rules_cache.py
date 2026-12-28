"""(fork) 治理规则表缓存 (``db/rules_cache.py``, 台账 Q44): 漏失效会让影片按旧规则写库."""

import sqlite3
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from sqlalchemy import event
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from amane.db import rules_cache
from amane.db.facet_rules import RuleEntry, RuleRow, empty_rules_by_kind, rules_from_rows
from amane.db.models import SCRAPE_FACET_KINDS, FacetKind, FacetRule, FacetRuleAction, FacetRuleOrigin
from amane.db.repos.base import acquire_write_lock
from amane.db.repos.facet_helpers import load_all_rules
from amane.db.repos.manual_rules import manual_rules_by_key
from amane.db.repository import Repository
from tests.conftest import _file_engine
from tests.schema_template import copy_schema

pytestmark = pytest.mark.asyncio(loop_scope="function")

_KIND = FacetKind.STUDIO
_STAMP = datetime(2026, 1, 1, tzinfo=UTC)


class _Reads:
    """数全表读规则的次数 (只有它取 ``evidence`` 列且不带 WHERE)."""

    def __init__(self, repo: Repository) -> None:
        self.count = 0
        event.listen(repo._engine.sync_engine, "before_cursor_execute", self._on)

    def _on(self, conn: Any, cursor: Any, statement: str, *_: Any) -> None:
        text = statement.lower()
        if text.startswith("select") and "facet_rules.evidence" in text and "where" not in text:
            self.count += 1


@pytest.fixture
def reads(repo: Repository) -> _Reads:
    return _Reads(repo)


@asynccontextmanager
async def _writing(repo: Repository) -> AsyncGenerator[AsyncSession]:
    async with repo._write_session() as session:
        await acquire_write_lock(session)
        yield session


async def _load(repo: Repository) -> Any:
    async with _writing(repo) as session:
        return await load_all_rules(session)


async def _reference(repo: Repository) -> Any:
    """改缓存之前的读法 (整行 ORM 对象)."""
    async with repo._session() as session:
        stored = list((await session.exec(select(FacetRule))).all())
    action_of = {(r.kind, r.source_name): r.action for r in stored}
    rows: list[RuleRow] = [
        (
            r.kind,
            r.source_name,
            r.action,
            r.target_name,
            action_of.get((r.kind, r.target_name)) if r.target_name else None,
        )
        for r in stored
    ]
    out = empty_rules_by_kind()
    for kind, rules in rules_from_rows(rows).items():
        out[kind].update(rules)
    for r in stored:
        if r.origin != FacetRuleOrigin.R18DEV or r.kind not in (FacetKind.STUDIO, FacetKind.PUBLISHER):
            continue
        raw = (r.evidence or {}).get("ids")
        ids = tuple(i for i in raw if isinstance(i, int)) if isinstance(raw, list) else ()
        entry = out.get(r.kind, {}).get(r.source_name)
        if entry is not None and entry.action == FacetRuleAction.ALIAS and ids:
            out[r.kind][r.source_name] = RuleEntry(
                entry.action, entry.target_name, ids, bool((r.evidence or {}).get("ids_only"))
            )
    return out


def _plain(rules: Any) -> dict[FacetKind, dict[str, RuleEntry]]:
    return {kind: dict(by_name) for kind, by_name in rules.items()}


def _rule(name: str, target: str | None = "T", **extra: Any) -> FacetRule:
    action = FacetRuleAction.ALIAS if target is not None else FacetRuleAction.BLOCK
    values: dict[str, Any] = {"kind": _KIND, "created_at": _STAMP, "updated_at": _STAMP} | extra
    return FacetRule(source_name=name, action=action, target_name=target, **values)


async def _seed(repo: Repository) -> None:
    async with _writing(repo) as session:
        session.add(_rule("a", origin=FacetRuleOrigin.R18DEV, evidence={"ids": [1]}, source_key="a"))
        session.add(_rule("b"))
        await session.commit()


async def test_matches_full_read_for_many_rules(repo: Repository, reads: _Reads) -> None:
    async with _writing(repo) as session:
        for kind in SCRAPE_FACET_KINDS:
            for i in range(60):
                target = None if i % 7 == 0 else f"n{(i + 1) % 60}" if i % 5 == 0 else f"t{i % 9}"
                origin = FacetRuleOrigin.R18DEV if i % 2 else FacetRuleOrigin.MANUAL
                evidence = [None, {}, {"ids": [i, "x"]}, {"ids": [i], "ids_only": True}, {"ids": 3}][i % 5]
                session.add(_rule(f"n{i}", target, kind=kind, origin=origin, evidence=evidence))
        await session.commit()
    first = await _load(repo)
    second = await _load(repo)
    assert reads.count == 1
    assert second is first
    assert _plain(second) == await _reference(repo)
    assert any(e.brand_ids and e.ids_only for e in first[FacetKind.STUDIO].values())


async def test_result_is_read_only(repo: Repository) -> None:
    await _seed(repo)
    rules = await _load(repo)
    with pytest.raises(TypeError):
        cast("dict[str, RuleEntry]", rules[_KIND])["x"] = RuleEntry(FacetRuleAction.BLOCK)
    with pytest.raises(TypeError):
        cast("dict[FacetKind, object]", rules)[_KIND] = {}


async def _one(session: AsyncSession, name: str) -> FacetRule:
    return (await session.exec(select(FacetRule).where(col(FacetRule.source_name) == name))).one()


async def _add(s: AsyncSession) -> None:
    s.add(_rule("c"))


async def _retarget(s: AsyncSession) -> None:
    (await _one(s, "a")).target_name = "U"


async def _evidence_only(s: AsyncSession) -> None:
    (await _one(s, "a")).evidence = {"ids": [2]}


async def _source_key_only(s: AsyncSession) -> None:
    (await _one(s, "a")).source_key = "zz"


async def _delete(s: AsyncSession) -> None:
    await s.delete(await _one(s, "b"))


def _raw(*statements: str) -> Callable[[AsyncSession], Awaitable[None]]:
    async def run(s: AsyncSession) -> None:
        connection = await s.connection()
        for statement in statements:
            await connection.exec_driver_sql(statement)

    return run


async def _executemany(s: AsyncSession) -> None:
    connection = await s.connection()
    await connection.exec_driver_sql("UPDATE facet_rules SET evidence = ? WHERE source_name = ?", [("{}", "a")] * 2)


_CHANGES = {
    "add": _add,
    "retarget": _retarget,
    "evidence-only": _evidence_only,
    "source-key-only": _source_key_only,
    "delete": _delete,
    "raw-update": _raw("UPDATE facet_rules SET target_name = 'R' WHERE source_name = 'a'"),
    "quoted": _raw("""update "facet_rules" set target_name = 'Q' where source_name = 'a'"""),
    "schema-qualified": _raw("UPDATE main.[facet_rules] SET target_name = 'S' WHERE source_name = 'a'"),
    "replace": _raw("REPLACE INTO facet_rules SELECT * FROM facet_rules WHERE source_name = 'a'"),
    "upsert": _raw(
        "INSERT INTO facet_rules SELECT * FROM facet_rules WHERE source_name = 'a' "
        "ON CONFLICT DO UPDATE SET target_name = 'P'"
    ),
    "cte": _raw(
        "BEGIN IMMEDIATE",
        "WITH x AS (SELECT 1) UPDATE facet_rules SET target_name = 'W' WHERE source_name = 'a'",
    ),
    "executemany": _executemany,
}


@pytest.mark.parametrize("change", _CHANGES.values(), ids=_CHANGES)
async def test_committed_change_is_seen(
    repo: Repository, reads: _Reads, change: Callable[[AsyncSession], Awaitable[None]]
) -> None:
    await _seed(repo)
    await _load(repo)
    async with repo._write_session() as session:
        await change(session)
        await session.commit()
    before = reads.count
    rules = await _load(repo)
    assert reads.count == before + 1
    await _load(repo)
    assert reads.count == before + 1
    assert _plain(rules) == await _reference(repo)


@pytest.mark.parametrize("end", ["commit", "rollback"])
async def test_own_uncommitted_change_is_read_and_not_cached(repo: Repository, reads: _Reads, end: str) -> None:
    await _seed(repo)
    await _load(repo)
    async with _writing(repo) as session:
        (await _one(session, "a")).evidence = {"ids": [9]}
        # 未 flush: 读规则前要先自动 flush, 不能拿缓存顶替.
        assert (await load_all_rules(session))[_KIND]["a"].brand_ids == (9,)
        await (session.commit() if end == "commit" else session.rollback())
    expected = (9,) if end == "commit" else (1,)
    assert (await _load(repo))[_KIND]["a"].brand_ids == expected


async def test_savepoint_rollback(repo: Repository) -> None:
    await _seed(repo)
    await _load(repo)
    async with _writing(repo) as session:
        nested = await session.begin_nested()
        (await _one(session, "a")).target_name = "gone"
        assert (await load_all_rules(session))[_KIND]["a"].target_name == "gone"
        await nested.rollback()
        assert (await load_all_rules(session))[_KIND]["a"].target_name == "T"
        await session.commit()
    assert (await _load(repo))[_KIND]["a"].target_name == "T"


async def test_deferred_snapshot_is_never_cached(repo: Repository) -> None:
    """SAVEPOINT 开出的延迟事务里读到的可能是旧快照: 不能按新版本存进缓存 (只改依据时指纹也认不出)."""
    await _seed(repo)
    async with repo._write_session() as old:
        await old.begin_nested()
        await old.exec(select(FacetRule))  # 快照定在这里
        async with repo._session() as other:
            (await _one(other, "a")).evidence = {"ids": [5]}
            await other.commit()
        assert (await load_all_rules(old))[_KIND]["a"].brand_ids == (1,)
    assert (await _load(repo))[_KIND]["a"].brand_ids == (5,)


async def test_other_sessions_uncommitted_change_bypasses_cache(repo: Repository, reads: _Reads) -> None:
    await _seed(repo)
    await _load(repo)
    async with repo._session() as other:
        (await _one(other, "a")).evidence = {"ids": [7]}
        await other.flush()
        before = reads.count
        async with repo._write_session() as session:  # 写锁在别人手里: 只能普通读
            assert (await load_all_rules(session))[_KIND]["a"].brand_ids == (1,)
        assert reads.count == before + 1
        await other.commit()
    assert (await _load(repo))[_KIND]["a"].brand_ids == (7,)


async def test_plain_session_uses_cache(repo: Repository, reads: _Reads) -> None:
    """刮削取值期与规则预演走普通会话: 规则没变不重读, 提交了改动就重读, 别的连接改动没结束时不缓存."""
    await _seed(repo)
    first = await repo.load_facet_rules()
    assert await repo.load_facet_rules() is first
    assert await _load(repo) is first
    assert reads.count == 1
    async with repo._session() as other:
        (await _one(other, "a")).evidence = {"ids": [8]}
        await other.flush()
        assert (await repo.load_facet_rules())[_KIND]["a"].brand_ids == (1,)
        assert (await repo.load_facet_rules())[_KIND]["a"].brand_ids == (1,)
        assert reads.count == 3
        await other.commit()
    assert (await repo.load_facet_rules())[_KIND]["a"].brand_ids == (8,)
    assert (await repo.load_facet_rules())[_KIND]["a"].brand_ids == (8,)
    assert reads.count == 4


async def test_disabled_engine_always_reads(repo: Repository, reads: _Reads) -> None:
    await _seed(repo)
    rules_cache.disable(repo._engine)
    await repo.load_facet_rules()
    await repo.load_facet_rules()
    assert reads.count == 2


async def test_change_bypassing_the_engine_is_caught_by_fingerprint(repo: Repository, tmp_path: Path) -> None:
    await _seed(repo)
    await _load(repo)
    with sqlite3.connect(tmp_path / "amane.db") as conn:
        conn.execute("DELETE FROM facet_rules WHERE source_name = 'b'")
    assert "b" not in (await _load(repo))[_KIND]


async def test_engines_are_independent(repo: Repository, tmp_path: Path) -> None:
    other_path = tmp_path / "other.db"
    copy_schema(other_path)
    engine = _file_engine(other_path)
    other = Repository(engine)
    try:
        await _seed(repo)
        async with _writing(other) as session:
            session.add(_rule("a", "OTHER"))
            session.add(_rule("b"))
            await session.commit()
        assert (await _load(repo))[_KIND]["a"].target_name == "T"
        assert (await _load(other))[_KIND]["a"].target_name == "OTHER"
        assert (await _load(repo))[_KIND]["a"].target_name == "T"
    finally:
        await engine.dispose()


async def _studio(repo: Repository, number: str, studio: str) -> str | None:
    return (await repo.upsert_metadata(number, studio=studio)).studio


async def test_rename_and_merge_apply_to_next_film(repo: Repository) -> None:
    assert await _studio(repo, "AAA-001", "Old") == "Old"
    assert await _studio(repo, "AAA-002", "Other") == "Other"
    assert await _studio(repo, "AAA-003", "Third") == "Third"
    items = {i.name: i.id for i in (await repo.list_facets(_KIND))[0]}
    await repo.rename_facet(_KIND, items["Old"], "New")
    assert await _studio(repo, "AAA-004", "Old") == "New"
    await repo.merge_facets(_KIND, items["Third"], [items["Other"]])
    assert await _studio(repo, "AAA-005", "Other") == "Third"


async def test_rule_delete_and_undo_apply_to_next_film(repo: Repository) -> None:
    assert await _studio(repo, "BBB-001", "Old") == "Old"
    items = {i.name: i.id for i in (await repo.list_facets(_KIND))[0]}
    await repo.rename_facet(_KIND, items["Old"], "New")
    assert await _studio(repo, "BBB-002", "Old") == "New"
    [rule] = await repo.list_facet_rules(_KIND)
    await repo.batch_delete_facet_rules(_KIND, [rule.id or 0])
    assert await _studio(repo, "BBB-003", "Old") == "Old"
    [record] = [r for r in (await repo.list_undo_records())[0] if r.kind == "rule_delete"]
    await repo.restore_undo(record.id or 0)
    assert await _studio(repo, "BBB-004", "Old") == "New"


async def test_manual_rules_are_cached_and_dropped_on_change(repo: Repository) -> None:
    """按比对键的手动规则走同一套缓存: 规则没变不重读, 改了就重读."""
    reads: list[str] = []

    def on(conn: Any, cursor: Any, statement: str, *_: Any) -> None:
        if statement.lower().startswith("select") and "facet_rules.origin =" in statement.lower():
            reads.append(statement)

    event.listen(repo._engine.sync_engine, "before_cursor_execute", on)

    async def load() -> dict[str, RuleEntry]:
        async with _writing(repo) as session:
            return dict((await manual_rules_by_key(session, [_KIND])).get(_KIND, {}))

    async def add(source: str) -> None:
        async with _writing(repo) as session:
            session.add(
                FacetRule(
                    kind=_KIND,
                    source_name=source,
                    action=FacetRuleAction.ALIAS,
                    target_name="目标",
                    origin=FacetRuleOrigin.MANUAL,
                )
            )
            await session.commit()

    await add("Alpha")
    assert set(await load()) == set(await load()) == {"alpha"}
    assert len(reads) == 1
    await add("Beta")
    assert set(await load()) == {"alpha", "beta"}
    assert len(reads) == 2
