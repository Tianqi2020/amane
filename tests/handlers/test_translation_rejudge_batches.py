"""存量重判: 名字表只预处理一次、比对不在事件循环上、分批记进度、等规则重跑做完. 名字与番号都是编的."""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from amane.config import HotSettings
from amane.db.models import Metadata, TaskType
from amane.enums import MetadataField
from amane.handlers import ActorOverviewTranslatePayload, translate_terms, translation_rejudge
from amane.handlers.translate_terms import KnownNames, actor_terms, known_names_in
from amane.handlers.translation_rejudge import ENTITY_REPAIR_ID, REJUDGE_ID, rejudge_translations
from amane.lineage.guard import lineage_write
from amane.lineage.rule_reruns import rerun_rule_ids
from amane.lineage.store import LINEAGE_DB_NAME, LineageStore

from .test_actor_overview_translate import FakeTranslator, _actor, _hot
from .test_translation_quality_flow import _film, _run

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from amane.db.repository import Repository

BIO = "{}は佐藤春子と共演した女優。"


@pytest_asyncio.fixture
async def store(tmp_path: Path) -> AsyncIterator[LineageStore]:
    lineage = LineageStore(tmp_path / LINEAGE_DB_NAME)
    yield lineage
    await lineage.close()


def _counting(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []
    real = translate_terms.usable_term

    def usable(name: str, *, own: bool = False) -> bool:
        seen.append(name)
        return real(name, own=own)

    monkeypatch.setattr(translate_terms, "usable_term", usable)
    return seen


def test_library_names_are_prepared_once(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _counting(monkeypatch)
    known = KnownNames.of((["佐藤春子", "鈴木 夏美", "ひまり"], ["テスト映像"], []))
    for _ in range(3):
        required = actor_terms("山田花子", [], "佐藤春子と鈴木夏美。テスト映像の作品。", known)[0]
        assert {"佐藤春子", "鈴木 夏美"} <= set(required)
    assert seen.count("佐藤春子") == 1


def test_index_keeps_order_boundaries_and_spacing() -> None:
    names = ["鈴木 夏美", "佐藤春子", "はるか", "春子"]
    text = "佐藤春子と鈴木夏美ははるかに遠い。"
    assert known_names_in(text, names) == ["鈴木 夏美", "佐藤春子", "春子"]


async def _translated_actors(repo: Repository, names: tuple[str, ...]) -> list[int]:
    ids = [await _actor(repo, name, BIO.format(name)) for name in names]
    await _run(repo, FakeTranslator({BIO.format(n): "一位女演员。" for n in names}), actor_ids=ids)
    return ids


async def _queued(repo: Repository) -> list[int]:
    tasks = await repo.list_tasks(task_types=[TaskType.ACTOR_OVERVIEW_TRANSLATE])
    payloads = [ActorOverviewTranslatePayload.model_validate(t.payload) for t in tasks]
    return sorted(i for p in payloads for i in p.actor_ids or [])


@pytest.mark.asyncio
async def test_rejudge_resumes_without_queueing_twice(
    repo: Repository, store: LineageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = await _translated_actors(repo, ("山田花子", "鈴木夏美"))
    await repo.upsert_metadata(number="AAA-009", actors=["佐藤春子"])
    monkeypatch.setattr(translation_rejudge, "_BATCH", 1)
    real = translation_rejudge._mark

    async def stop_after_first_batch(lineage: LineageStore, step: str) -> None:
        await real(lineage, step)
        if step == f"{REJUDGE_ID}/actors/{ids[0]}":
            raise RuntimeError("restart")

    monkeypatch.setattr(translation_rejudge, "_mark", stop_after_first_batch)
    seen = _counting(monkeypatch)
    threads: list[int] = []
    compare = translation_rejudge._bad_actors

    def compared(*args):
        threads.append(threading.get_ident())
        return compare(*args)

    monkeypatch.setattr(translation_rejudge, "_bad_actors", compared)
    await rejudge_translations(repo, store, _hot())
    assert REJUDGE_ID not in await rerun_rule_ids(store)
    assert await _queued(repo) == ids[:1]
    monkeypatch.setattr(translation_rejudge, "_mark", real)
    seen.clear()
    await rejudge_translations(repo, store, _hot())
    assert await _queued(repo) == ids
    assert seen.count("佐藤春子") == 1
    assert threads and threading.get_ident() not in threads
    assert REJUDGE_ID in await rerun_rule_ids(store)


@pytest.mark.asyncio
async def test_rejudge_waits_for_rule_reruns(
    repo: Repository, store: LineageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _film(repo, "AAA-002", "65岁的新人职员。下班顺路去了前辈家。")
    monkeypatch.setattr(translation_rejudge, "_WAIT_SECONDS", 0)
    seen: list[int] = []

    async def ready() -> bool:
        seen.append(len(await repo.list_tasks(task_types=[TaskType.SCRAPE])))
        return len(seen) > 2

    await rejudge_translations(repo, store, _hot(), ready)
    assert seen == [0, 0, 0]
    assert len(await repo.list_tasks(task_types=[TaskType.SCRAPE])) == 1
    assert MetadataField.PLOT in _hot().llm.translate_fields


@pytest.mark.asyncio(loop_scope="function")
async def test_plot_entities_are_decoded_in_place_without_a_model(repo: Repository, tmp_path: Path) -> None:
    """现行简介里的实体残留直接解码, 翻译没启用也做; 锁定的简介不动; 只跑一次."""
    store = LineageStore(tmp_path / "lineage.db")
    try:
        plain = await repo.upsert_metadata(number="ABC-001", title="t")
        locked = await repo.upsert_metadata(number="ABC-002", title="t")
        # 绕过写库归一, 造出存量残留
        async with repo._write_session() as session:
            for meta_id, locks in ((plain.id, []), (locked.id, ["plot"])):
                row = await session.get(Metadata, meta_id)
                assert row is not None
                async with lineage_write("test"):
                    row.plot, row.locked_fields = "好天气＆#9825;", locks
                    session.add(row)
                    await session.commit()
        await rejudge_translations(repo, store, HotSettings())
        first = await repo.get_metadata_by_number("ABC-001")
        second = await repo.get_metadata_by_number("ABC-002")
        assert first is not None and first.plot == "好天气♡"
        assert second is not None and second.plot == "好天气＆#9825;"
        assert ENTITY_REPAIR_ID in await rerun_rule_ids(store)
    finally:
        await store.close()
