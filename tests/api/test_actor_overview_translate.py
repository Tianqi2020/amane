"""演员简介翻译 API: 详情 / 列表同口径, 重新翻译幂等与前置检查, 任务标题与载荷上限."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings
from amane.db.actor_overview import source_hash
from amane.db.models import ActorOverviewTranslation, FacetKind, OverviewTranslationStatus, TaskType
from amane.enums import ActorField
from amane.handlers import ActorOverviewTranslatePayload
from tests.api.conftest import make_app

if TYPE_CHECKING:
    from pathlib import Path

    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

JA = "さつき恵奈は日本のAV女優。千葉県出身。"
ZH = "皋月惠奈是日本AV女优。千叶县出身。"


def _llm_hot() -> HotSettings:
    return HotSettings.model_validate(
        {
            "llm": {"enabled": True, "api_key": "k", "model": "m", "translate_fields": ["plot"]},
            "scraping": {"field_language": {"plot": "zh_cn"}},
        }
    )


@pytest.fixture
def app(tmp_path: Path) -> FastAPI:
    return make_app(_llm_hot(), tmp_path / "data", tmp_path / "logs", tmp_path / "files")


async def _actor(repo: Repository, name: str, overview: str | None, *, translated: str | None = None) -> int:
    await repo.upsert_metadata(number=f"AT-{name}", actors=[name])
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor_id = next(a.id for a in actors if a.name == name)
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.overview = overview
    actor.field_sources = {"overview": "wikipedia"}
    actor.raw = {
        "wikipedia": {
            "overview": overview,
            "source_url": "https://ja.wikipedia.org/wiki/x",
            "fetched_at": "2026-12-01T00:00:00+00:00",
        }
    }
    await repo.save_actor(actor)
    if translated and overview:
        await repo.save_overview_translation(
            actor_id,
            expected_overview=overview,
            record=ActorOverviewTranslation(
                actor_id=actor_id,
                source_hash=source_hash(overview),
                status=OverviewTranslationStatus.OK,
                source_lang="ja",
                translated_text=translated,
                model="m",
                prompt_digest="d",
                attempts=1,
            ),
        )
    return actor_id


@pytest.mark.asyncio(loop_scope="function")
async def test_detail_shows_translation_with_source(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    actor_id = await _actor(repo, "Det", JA, translated=ZH)

    body = (await client.get(f"actors/{actor_id}")).json()

    assert body["overview"] == ZH  # 显示值
    assert body["overview_source"]["text"] == JA and body["overview_source"]["kind"] == "site"
    assert body["overview_source"]["site"] == "wikipedia" and body["overview_source"]["lang"] == "ja"
    assert body["overview_source"]["fetched_at"].startswith("2026-12-01")
    assert body["overview_translation"]["status"] == "ok" and body["overview_translation"]["model"] == "m"
    assert body["overview_translation_status"] == "ok"


@pytest.mark.asyncio(loop_scope="function")
async def test_detail_without_fetched_at_has_none(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    actor_id = await _actor(repo, "NoTime", JA)
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.raw = {"wikipedia": {"overview": JA, "source_url": "https://ja.wikipedia.org/wiki/x"}}
    await repo.save_actor(actor)

    body = (await client.get(f"actors/{actor_id}")).json()

    assert body["overview"] == JA and body["overview_source"]["fetched_at"] is None
    assert body["overview_translation"] is None and body["overview_translation_status"] == "pending"


@pytest.mark.asyncio(loop_scope="function")
async def test_list_status_matches_detail_and_filter(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    done = await _actor(repo, "Done", JA, translated=ZH)
    fresh = await _actor(repo, "Fresh", "みずきは女優。大阪府出身。")
    locked = await _actor(repo, "Locked", "手写的简介")
    await repo.set_actor_locks(locked, [ActorField.OVERVIEW])
    # 简介被换掉后旧记录对不上: 列表与详情都不再算 ok
    stale = await _actor(repo, "Stale", JA + "旧", translated=ZH)
    actor = await repo.get_actor(stale)
    assert actor is not None
    actor.overview = JA + "新"
    await repo.save_actor(actor)

    items = {i["id"]: i for i in (await client.get("actors", params={"limit": 50})).json()["items"]}
    assert items[done]["overview_translation_status"] == "ok"
    assert items[fresh]["overview_translation_status"] == "pending"
    assert items[locked]["overview_translation_status"] == "pending"  # 锁不挡翻译, 口径与 SQL 筛选一致
    assert items[stale]["overview_translation_status"] == "pending"
    for actor_id in (done, fresh, locked, stale):
        detail = (await client.get(f"actors/{actor_id}")).json()
        assert detail["overview_translation_status"] == items[actor_id]["overview_translation_status"]

    pending = {
        i["id"] for i in (await client.get("actors", params={"overview_translation": "pending"})).json()["items"]
    }
    assert pending == {fresh, stale, locked}
    ok = {i["id"] for i in (await client.get("actors", params={"overview_translation": "ok"})).json()["items"]}
    assert ok == {done}


@pytest.mark.asyncio(loop_scope="function")
async def test_translate_endpoint_is_idempotent(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    actor_id = await _actor(repo, "Idem", JA)

    first = await client.post(f"actors/{actor_id}/translate-overview")
    second = await client.post(f"actors/{actor_id}/translate-overview")

    assert first.status_code == 202 and second.status_code == 202
    assert first.json()["id"] == second.json()["id"]
    other = await client.post(f"actors/{actor_id}/translate-overview", params={"force_lang": "en"})
    assert other.status_code == 202 and other.json()["id"] != first.json()["id"]


@pytest.mark.asyncio(loop_scope="function")
async def test_translate_endpoint_preconditions(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    empty = await _actor(repo, "Empty", None)
    manual = await _actor(repo, "Manual", JA)
    actor = await repo.get_actor(manual)
    assert actor is not None
    actor.overview = "手写的简介"  # 快照里没有: 用户手写
    await repo.save_actor(actor)
    await repo.set_actor_locks(manual, [ActorField.OVERVIEW])
    locked_site = await _actor(repo, "LockedSite", JA)
    await repo.set_actor_locks(locked_site, [ActorField.OVERVIEW])

    assert (await client.post("actors/999999/translate-overview")).status_code == 404
    assert (await client.post(f"actors/{empty}/translate-overview")).status_code == 409
    assert (await client.post(f"actors/{manual}/translate-overview")).status_code == 409
    assert (await client.post(f"actors/{locked_site}/translate-overview")).status_code == 202  # 站点来源的锁不挡翻译


@pytest.mark.asyncio(loop_scope="function")
async def test_translate_endpoint_does_not_reuse_non_force_or_running_task(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    actor_id = await _actor(repo, "Reuse", JA)
    plain = await repo.create_task(
        TaskType.ACTOR_OVERVIEW_TRANSLATE, ActorOverviewTranslatePayload(actor_ids=[actor_id], push_after=True)
    )

    resp = await client.post(f"actors/{actor_id}/translate-overview")

    assert resp.status_code == 202 and resp.json()["id"] != plain.id  # 不跳过缓存的排队任务不能顶替重新翻译


@pytest.mark.asyncio(loop_scope="function")
async def test_overview_translate_count_excludes_manual(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    await _actor(repo, "C1", JA)
    manual = await _actor(repo, "C2", JA)
    actor = await repo.get_actor(manual)
    assert actor is not None
    actor.overview = "手写"
    await repo.save_actor(actor)
    await repo.set_actor_locks(manual, [ActorField.OVERVIEW])
    await _actor(repo, "C3", None)

    assert (await client.get("actors/overview-translate-count")).json() == {"count": 1}


@pytest.mark.asyncio(loop_scope="function")
async def test_translate_endpoint_requires_llm(
    app: FastAPI, repo: Repository, client: AsyncClient, stop_worker: None
) -> None:
    actor_id = await _actor(repo, "NoLlm", JA)
    app.state.runtime.config.hot.llm.enabled = False

    resp = await client.post(f"actors/{actor_id}/translate-overview")

    assert resp.status_code == 409


@pytest.mark.asyncio(loop_scope="function")
async def test_submit_limits_and_confirmation(client: AsyncClient, stop_worker: None) -> None:
    too_many = await client.post("tasks", json={"type": "actor_overview_translate", "actor_ids": list(range(1, 1002))})
    assert too_many.status_code == 422
    unconfirmed = await client.post("tasks", json={"type": "actor_overview_translate", "force": True})
    assert unconfirmed.status_code == 422
    ok = await client.post("tasks", json={"type": "actor_overview_translate", "force": True, "confirm_all": True})
    assert ok.status_code in (200, 201, 202)


@pytest.mark.asyncio(loop_scope="function")
async def test_task_title_is_actor_name(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    actor_id = await _actor(repo, "Titled", JA)
    created = await client.post(f"actors/{actor_id}/translate-overview")
    task_id = created.json()["id"]

    listed = (await client.get("tasks")).json()
    items = listed["items"] if isinstance(listed, dict) else listed
    assert next(t for t in items if t["id"] == task_id)["title"] == "Titled"


@pytest.mark.asyncio(loop_scope="function")
async def test_detail_without_overview_has_a_compiled_summary(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    """(fork) 没有简介: ``overview`` 仍为空, 另给整理的说明; 有简介的不给."""
    await repo.upsert_metadata(number="CS-1", actors=["NoText"], studio="S1", release="2015-03-01")
    actor = (await repo.get_actors_by_names(["NoText"]))[0]

    body = (await client.get(f"actors/{actor.id}")).json()

    assert body["overview"] is None and body["overview_source"] is None
    assert body["overview_summary"] == "片库收录 1 部作品，发售于 2015 年 3 月，片商为 S1。"
    with_text = await _actor(repo, "HasText", JA)
    assert (await client.get(f"actors/{with_text}")).json()["overview_summary"] is None
