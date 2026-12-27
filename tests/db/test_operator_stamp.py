"""落库时记操作者: 每种记录各一条; 旧行与程序写入的值不变; 批量插入的写入点由静态检查守着."""

import ast
from pathlib import Path

import pytest
from sqlmodel import col, select, update

from amane.db import operator_stamp
from amane.db.holds import HoldReason
from amane.db.models import FacetKind, FacetRule, FacetRuleAction, TaskType
from amane.db.repos import HoldEntry
from amane.db.repository import Repository
from amane.db.undo_models import UndoRecord
from amane.handlers.models import ScrapePayload
from amane.operator_context import as_operator

_SRC = Path(__file__).resolve().parents[2] / "src" / "amane"


async def _rows(repo: Repository, model: type) -> list:
    async with repo._session() as session:
        return list((await session.exec(select(model).order_by(col(model.id)))).all())  # pyright: ignore[reportAttributeAccessIssue]


async def _add_rule(repo: Repository, name: str) -> None:
    async with repo._write_session() as session:
        session.add(FacetRule(kind=FacetKind.TAG, source_name=name, action=FacetRuleAction.BLOCK))
        await session.commit()


@pytest.mark.asyncio(loop_scope="function")
async def test_operator_column_on_insert_update_and_bulk_update(repo: Repository) -> None:
    await _add_rule(repo, "program")
    for operator in ("ui", "api", "api:script"):
        with as_operator(operator):
            await _add_rule(repo, operator)
    assert [r.operator for r in await _rows(repo, FacetRule)] == [None, "ui", "api", "api:script"]

    # 程序改了结论列: 清掉, 免得算到上一个人头上
    async with repo._write_session() as session:
        rule = (await session.exec(select(FacetRule).where(col(FacetRule.source_name) == "ui"))).one()
        rule.action, rule.target_name = FacetRuleAction.ALIAS, "x"
        session.add(rule)
        await session.commit()
    assert [r.operator for r in await _rows(repo, FacetRule)] == [None, None, "api", "api:script"]

    with as_operator("api:bulk"):
        async with repo._write_session() as session:
            await session.exec(update(FacetRule).where(col(FacetRule.source_name) == "api").values(target_name="y"))
            await session.commit()
    async with repo._write_session() as session:
        await session.exec(update(FacetRule).where(col(FacetRule.source_name) == "api:script").values(target_name="z"))
        await session.commit()
    assert [r.operator for r in await _rows(repo, FacetRule)] == [None, None, "api:bulk", None]


@pytest.mark.asyncio(loop_scope="function")
async def test_processing_hold_keeps_who_added_and_who_released(repo: Repository) -> None:
    with as_operator("ui"):
        await repo.add_processing_holds([HoldEntry("AAA-001", HoldReason.OTHER, None)])
    [hold] = await repo.list_processing_holds()
    assert hold.id is not None
    with as_operator("api:script"):
        await repo.release_processing_hold(hold.id, "checked")
    [hold] = await repo.list_processing_holds(include_released=True)
    assert (hold.operator, hold.release_operator) == ("ui", "api:script")


@pytest.mark.asyncio(loop_scope="function")
async def test_tasks_record_who_created_them(repo: Repository) -> None:
    program = await repo.create_task(TaskType.SCRAPE, ScrapePayload(number="AAA-001"))
    with as_operator("api"):
        asked = await repo.create_task(TaskType.SCRAPE, ScrapePayload(number="AAA-002"))
    assert program.id is not None
    assert asked.id is not None
    stored = [await repo.get_task(program.id), await repo.get_task(asked.id)]
    assert [t.operator for t in stored if t is not None] == [None, "api"]


@pytest.mark.asyncio(loop_scope="function")
async def test_unnamed_user_values_take_the_operator(repo: Repository) -> None:
    async def add(origin: str) -> None:
        async with repo._write_session() as session:
            session.add(UndoRecord(kind="k", title=origin, action="a", origin=origin))
            await session.commit()

    await add("user")
    with as_operator("ui"):
        await add("user")
        await add("auto")
        await add("task:7")
    assert [r.origin for r in await _rows(repo, UndoRecord)] == ["unknown", "ui", "auto", "task:7"]


def test_bulk_inserts_of_stamped_tables_are_known() -> None:
    """批量 ``insert`` 监听不到行: 新写入点要自己带 ``operator``, 带上后登记在这里."""
    models = {
        "ActorFieldReview", "FacetDedupReview", "FacetRule", "GenreMapping", "IdentityReview", "ImageReview",
        "NfoFieldReview", "ProcessingHold", "TagTranslation", "Task", "UndoRecord", "ActorCorrection",
        "UnmaskDecision", "UnmaskWordDecision",
    }  # fmt: skip
    assert len(models) == len(operator_stamp._DECIDING) + len(operator_stamp._NAMED)
    found = set()
    for path in _SRC.rglob("*.py"):
        if "migrations" in path.parts:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            name = getattr(node.func, "id", getattr(node.func, "attr", ""))
            target = ast.unparse(node.args[0])
            if name in {"insert", "sqlite_insert", "bulk_insert_mappings"} and target in models:
                found.add((path.name, target))
    assert found == {("tasks.py", "Task")}
