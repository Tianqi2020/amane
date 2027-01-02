"""(fork) 演员审核一段已修条目的回归用例: Q290 / Q365 / Q380 / Q396 / Q398 / Q403 / Q405 / Q504."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.aggregate import birthday_slip
from amane.db.models import (
    ActorFieldReviewKind,
    CostarStatus,
    IdentityResolution,
    IdentityVerdict,
    TaskType,
)
from amane.db.repos.actor_field_reviews import ActorFieldReviewDraft
from tests.api.conftest import as_script

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


def _costar(name: str) -> dict:
    return {
        "name": name,
        "status": "pending",
        "reason": "single_source",
        "sources": ["javdb"],
        "groups": ["javdb"],
        "written": {"javdb": name},
    }


async def test_q290_actor_dropped_by_a_film_write_leaves_an_undo_record(repo: Repository) -> None:
    await repo.upsert_metadata("GR-290", actors=["架空旧名"])
    await repo.upsert_metadata("GR-290", actors=["架空新名"])
    assert await repo.get_actors_by_names(["架空旧名"]) == []
    records, _ = await repo.list_undo_records()
    assert any("架空旧名" in r.title for r in records), [r.title for r in records]


def test_q365_birthday_slip_doc_names_every_early_day_site() -> None:
    doc = birthday_slip.__doc__ or ""
    assert [site for site in sorted(birthday_slip.EARLY_DAY_SITES) if site not in doc] == []


async def test_q380_program_clear_keeps_the_choice_made_after_its_read(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    meta = await repo.upsert_metadata("GR-380")
    library = await repo.create_library(name="lib", path="/lib-380")
    assert meta.id is not None and library.id is not None
    media = await repo.create_media_file(library_id=library.id, path="/lib-380/GR-380.mp4")
    assert media.id is not None
    await repo.hold_identity(
        media.id,
        meta.id,
        verdict=IdentityVerdict.NO,
        confidence=0.9,
        reason="理由",
        file_duration=6000,
        difference_reasons=[],
        differences=[],
    )
    read = repo.get_identity_review_by_media

    async def read_then_user_clicks(media_file_id: int):
        review = await read(media_file_id)
        assert review is not None and review.id is not None
        await repo.resolve_identity(review.id, IdentityResolution.ONLINE)
        return review

    monkeypatch.setattr(repo, "get_identity_review_by_media", read_then_user_clicks)
    await repo.clear_pending_identity(media.id, IdentityResolution.RECHECKED)
    after = await read(media.id)
    assert after is not None and after.resolution is IdentityResolution.ONLINE


async def test_q396_frozen_rejudge_queues_the_actor_recompute(repo: Repository) -> None:
    from amane.config import HotSettings
    from amane.reviews.rejudge import service
    from amane.reviews.rejudge.frozen import run_frozen
    from amane.reviews.rejudge.protocol import RejudgeContext, RejudgeKind, RejudgeScope
    from amane.reviews.rejudge.registry import build_rejudger
    from tests.reviews.rejudge.test_actor_field import _actor

    actor_id = await _actor(repo, "丁冻", raw={"javdb": {"name": "别人", "film_numbers": ["RJ-丁冻"]}})
    await repo.replace_actor_field_reviews(
        actor_id, [ActorFieldReviewDraft("source:javdb", ActorFieldReviewKind.UNVERIFIED, {}, None, "未核实")]
    )
    hot = HotSettings()
    rejudger = build_rejudger(RejudgeKind.ACTOR_FIELD, repo, hot)
    assert rejudger is not None
    preview = await service.preview(rejudger, RejudgeScope())
    await run_frozen(rejudger, RejudgeContext(repo=repo, hot=hot, task_id=None), preview.frozen_rows)
    tasks = await repo.list_tasks(task_types=[TaskType.ACTOR_SCRAPE], limit=10)
    assert [t.payload["actor_id"] for t in tasks] == [actor_id]


async def test_q398_legacy_nfo_tags_do_not_protect_a_male_costar(repo: Repository) -> None:
    from amane.config import HotSettings
    from amane.reviews.rejudge.costar import CostarRejudger

    meta = await repo.upsert_metadata(
        "GR-398", actors=["架空女優"], raw={"local_nfo": {"tags": ["ニューハーフ"], "title": "題"}}
    )
    await repo.upsert_metadata(
        "GR-398M",
        raw={"javdb": {"actors": [{"name": "女優Z", "gender": "female"}, {"name": "架空男優", "gender": "male"}]}},
    )
    rejudger = CostarRejudger(repo, HotSettings())
    assert await rejudger._males(["架空男優"], meta) == {"架空男優"}


async def test_q403_group_decision_leaves_rows_the_user_did_not_see(repo: Repository, client: AsyncClient) -> None:
    films = []
    for number in ("GR-4031", "GR-4032"):
        meta = await repo.upsert_metadata(number=number)
        assert meta.id is not None
        films.append(meta.id)
    await repo.replace_costar_records(films[0], [_costar("甲")])
    [seen] = await repo.list_costar_records(films[0])
    await repo.replace_costar_records(films[1], [_costar("甲")])  # 列表打开之后才进来的

    body = {"name": "甲", "action": "revoke", "record_ids": [seen.id]}
    assert (await client.post("costars/groups/decide", json=body)).status_code == 200

    [late] = await repo.list_costar_records(films[1])
    assert late.status is CostarStatus.PENDING


async def test_q405_api_descriptions_match_what_the_endpoints_do(app: FastAPI) -> None:
    described = str(app.openapi())
    assert "不排任何任务" not in described
    assert "整理不看库的自动整理开关" not in described


async def test_q504_script_cannot_queue_cleanup_without_approval(client: AsyncClient, stop_worker: None) -> None:
    as_script(client)
    assert (await client.post("tasks", json={"type": "cleanup"})).status_code == 403


async def test_q382_overview_candidates_accept_more_ids_than_sqlite_variables(repo: Repository) -> None:
    assert await repo.list_overview_translate_candidates(actor_ids=list(range(1, 40_001))) == []


async def test_q455_page_index_reverse_lookup_does_not_walk_the_whole_index() -> None:
    from amane.db.actor_page_index import ActorPageIndex

    class Counting(dict):
        walked = 0

        def items(self):
            self.walked += 1
            return super().items()

    index = ActorPageIndex()
    for i in range(100):
        index._add(i, {("minnano", "fanza", str(i))})
    index._built = True
    index._owners = owners = Counting(index._owners)
    assert await index.owners_anywhere(None, "fanza", "7") == {7}  # type: ignore[arg-type]  # 已建好: 不读库
    assert owners.walked == 0


async def test_q362_costar_recheck_judges_rows_past_the_first_page(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    from amane.config import HotSettings
    from amane.handlers import actor_costar_recheck

    for number, name in (("GR-3621", "甲"), ("GR-3622", "乙")):
        meta = await repo.upsert_metadata(number, actors=["丙"])
        assert meta.id is not None
        await repo.upsert_metadata(f"{number}-X", actors=[name])
        await repo.replace_costar_records(meta.id, [_costar(name)])
    [actor] = await repo.get_actors_by_names(["乙"])
    assert actor.id is not None
    judged: list[str] = []

    async def judge(_self: object, rows: list) -> list:
        judged.extend(r.name for r in rows)
        return []

    monkeypatch.setattr(actor_costar_recheck, "_PAGE", 1)
    monkeypatch.setattr("amane.reviews.rejudge.costar.CostarRejudger.judge_rows", judge)
    await actor_costar_recheck.recheck_costars_for_actor(repo, HotSettings(), actor.id)
    assert judged == ["乙"]
