"""演员刮削里 sougouwiki 的采信门槛与最新艺名: 番号无交集丢弃, 切换展示名, 并入或待审同一人的其它艺名."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from amane.config import ActorScrapingConfig, FacetDedupConfig, HotSettings
from amane.crawlers.actor import ActorFetcher, ActorMetadata
from amane.db.models import Actor, FacetDedupSource, FacetDedupStatus, FacetKind, TaskType
from amane.enums import ActorField, ActorGender, SiteName
from amane.handlers import NfoFieldSyncPayload
from amane.handlers.actor_scrape import ActorScrapeHandler
from amane.handlers.actor_stage_name import films_overlap
from amane.handlers.models import ActorScrapePayload, ActorScrapeResult
from amane.handlers.protocol import TaskResult

if TYPE_CHECKING:
    from amane.db.repository import Repository


class _Crawler:
    def __init__(self, meta: ActorMetadata | None) -> None:
        self._meta = meta
        self.calls: list[str] = []

    async def fetch(self, name: str) -> ActorMetadata | None:
        self.calls.append(name)
        return self._meta


class _Factory:
    def __init__(self, crawlers: dict[str, ActorFetcher]) -> None:
        self._crawlers = crawlers

    async def get_actor_crawlers(self, names: Iterable[str]) -> dict[str, ActorFetcher]:
        return {n: self._crawlers[n] for n in names if n in self._crawlers}


def _hot(*, sync_nfo: bool = True, push: bool = False) -> HotSettings:
    hot = HotSettings(
        actor_scraping=ActorScrapingConfig(
            profile_sites=[SiteName.SOUGOUWIKI], image_sites=[], download_images=False, auto_push=push
        )
    )
    hot.facet_dedup = FacetDedupConfig(sync_nfo=sync_nfo)
    return hot


def _meta(*, names: list[str], current: str | None, films: list[str], page_name: str | None = None) -> ActorMetadata:
    return ActorMetadata(name=page_name or names[0], aliases=names, current_name=current, film_numbers=films)


async def _actor(repo: Repository, name: str, numbers: list[str]) -> int:
    """演员各出演 ``numbers`` 里的影片 (每部影片只有这一位演员); 返回演员 id."""
    for number in numbers:
        await repo.upsert_metadata(number, actors=[name])
    return await _female(repo, name)


async def _female(repo: Repository, name: str) -> int:
    [actor] = await repo.get_actors_by_names([name])
    assert actor.id is not None
    actor.gender = ActorGender.FEMALE
    await repo.save_actor(actor)
    return actor.id


async def _scrape(
    repo: Repository, hot: HotSettings, actor_id: int, meta: ActorMetadata | None
) -> TaskResult[ActorScrapeResult]:
    handler = ActorScrapeHandler(repo, _Factory({"sougouwiki": _Crawler(meta)}), AsyncMock(), hot, web_client=None)
    result = await handler.handle(ActorScrapePayload(actor_id=actor_id))
    assert result.success, result.error
    return result


async def _name(repo: Repository, actor_id: int) -> str | None:
    actor = await repo.get_actor(actor_id)
    return None if actor is None else actor.name


@pytest.mark.parametrize(
    ("library", "listed", "expected"),
    [
        (["SSIS-834"], ["SSIS-834"], True),
        (["ssis834"], ["SSIS-834"], True),
        (["SSIS-834", "ABP-1"], ["IPX-1", "ABP-001", "abp-1"], True),
        (["SSIS-834"], ["SSIS-835"], False),
        (["SSIS-834"], [], False),
        ([], ["SSIS-834"], False),
    ],
)
def test_films_overlap(library: list[str], listed: list[str], expected: bool) -> None:
    assert films_overlap(library, listed) is expected


@pytest.mark.asyncio
async def test_gate_drops_result_without_common_films(repo: Repository) -> None:
    actor_id = await _actor(repo, "同名人", ["MY-1"])
    meta = _meta(names=["同名人", "别的艺名"], current="别的艺名", films=["OTHER-1", "OTHER-2"])

    await _scrape(repo, _hot(), actor_id, meta)

    assert await _name(repo, actor_id) == "同名人"
    assert await repo.get_actor_aliases(actor_id) == []
    actor = await repo.get_actor(actor_id)
    assert actor is not None and "sougouwiki" not in actor.raw
    assert (await repo.list_facet_dedup_reviews())[1] == 0


@pytest.mark.parametrize(
    ("case", "films"),
    [("番号写法不同仍算交集", ["my1", "X-9"]), ("来源没有番号不设门槛", [])],
)
@pytest.mark.asyncio
async def test_gate_accepts_matching_or_unlisted(repo: Repository, case: str, films: list[str]) -> None:
    actor_id = await _actor(repo, "甲", ["MY-1"])
    meta = _meta(names=["甲", "乙"], current=None, films=films)

    await _scrape(repo, _hot(), actor_id, meta)

    assert await repo.get_actor_aliases(actor_id) == ["乙"], case
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.raw["sougouwiki"]["film_numbers"] == films


@pytest.mark.asyncio
async def test_gate_skipped_when_actor_has_no_films(repo: Repository) -> None:
    # 没有影片的演员无从核对.
    async with repo._write_session() as session:
        session.add(Actor(name="甲", gender=ActorGender.FEMALE))
        await session.commit()
    actor_id = await _female(repo, "甲")
    meta = _meta(names=["甲", "乙"], current=None, films=["OTHER-1"])

    await _scrape(repo, _hot(), actor_id, meta)

    assert await repo.get_actor_aliases(actor_id) == ["乙"]


@pytest.mark.asyncio
async def test_latest_name_switches_display_name_and_syncs_nfo(repo: Repository) -> None:
    actor_id = await _actor(repo, "河北彩伽", ["SNOS-1", "SNOS-2"])
    await repo.upsert_metadata("SNOS-3", actors=["河北彩伽", "共演者"])
    meta = _meta(
        names=["河北彩伽", "河北彩花"], current="河北彩花", films=["SNOS-1", "SNOS-2", "SNOS-3"], page_name="河北彩花"
    )

    result = await _scrape(repo, _hot(), actor_id, meta)

    assert await _name(repo, actor_id) == "河北彩花"
    assert await repo.get_actor_aliases(actor_id) == ["河北彩伽"]
    film = await repo.get_metadata_by_number("SNOS-3")
    assert film is not None and film.actors == ["河北彩花", "共演者"]
    rows, total = await repo.list_facet_dedup_reviews()
    assert total == 1
    review = rows[0]
    assert (review.kind, review.source, review.status, review.names) == (
        FacetKind.ACTOR,
        FacetDedupSource.SOUGOUWIKI,
        FacetDedupStatus.AUTO_MERGED,
        ["河北彩伽", "河北彩花"],
    )
    tasks = await repo.list_tasks(task_types=[TaskType.NFO_FIELD_SYNC])
    [sync] = [NfoFieldSyncPayload.model_validate(t.payload) for t in tasks]
    assert [(r.kind, r.old, r.new) for r in sync.renames] == [(FacetKind.ACTOR, "河北彩伽", "河北彩花")]
    assert len(sync.metadata_ids) == 3
    assert result.result is not None and result.result.actor_id == actor_id

    # 撤销把展示名换回去.
    assert review.id is not None
    await repo.undo_facet_group(review.id)
    assert await _name(repo, actor_id) == "河北彩伽"


@pytest.mark.parametrize(
    ("case", "hot", "current", "locked", "expected_name", "sync_tasks"),
    [
        ("最新艺名与现名相同", _hot(), "甲", False, "甲", 0),
        ("最新艺名只差全半角", _hot(), "ＡＢＣ", False, "ABC", 0),
        ("没有最新艺名", _hot(), None, False, "甲", 0),
        ("别名被锁不改名", _hot(), "乙", True, "甲", 0),
        ("关了 NFO 同步只改库", _hot(sync_nfo=False), "乙", False, "乙", 0),
    ],
)
@pytest.mark.asyncio
async def test_stage_name_not_applied_or_unsynced(
    repo: Repository,
    case: str,
    hot: HotSettings,
    current: str | None,
    locked: bool,
    expected_name: str,
    sync_tasks: int,
) -> None:
    start = "ABC" if current == "ＡＢＣ" else "甲"
    actor_id = await _actor(repo, start, ["MY-1"])
    if locked:
        await repo.set_actor_locks(actor_id, [ActorField.ALIASES])
    meta = _meta(names=[start, "乙"], current=current, films=["MY-1"])

    await _scrape(repo, hot, actor_id, meta)

    assert await _name(repo, actor_id) == expected_name, case
    assert len(await repo.list_tasks(task_types=[TaskType.NFO_FIELD_SYNC])) == sync_tasks, case


@pytest.mark.asyncio
async def test_other_title_name_with_common_films_is_merged(repo: Repository) -> None:
    await repo.upsert_metadata("SNOS-1", actors=["河北彩伽", "彩花"])
    await repo.upsert_metadata("SNOS-2", actors=["彩花"])
    actor_id = await _female(repo, "河北彩伽")
    other_id = await _female(repo, "彩花")
    meta = _meta(names=["河北彩伽", "河北彩花", "彩花"], current="河北彩花", films=["SNOS-1", "SNOS-2"])

    await _scrape(repo, _hot(), actor_id, meta)

    assert await _name(repo, actor_id) == "河北彩花"
    assert await repo.get_actor(other_id) is None
    film = await repo.get_metadata_by_number("SNOS-2")
    assert film is not None and film.actors == ["河北彩花"]
    rows, _ = await repo.list_facet_dedup_reviews()
    assert sorted((r.names[1], r.status) for r in rows) == sorted(
        [("河北彩花", FacetDedupStatus.AUTO_MERGED), ("彩花", FacetDedupStatus.AUTO_MERGED)]
    )
    assert {r.source for r in rows} == {FacetDedupSource.SOUGOUWIKI}


@pytest.mark.asyncio
async def test_other_title_name_without_common_films_goes_pending(repo: Repository) -> None:
    actor_id = await _actor(repo, "甲", ["MY-1"])
    other_id = await _actor(repo, "乙", ["ELSE-1"])
    meta = _meta(names=["甲", "乙"], current=None, films=["MY-1"])

    await _scrape(repo, _hot(), actor_id, meta)
    await _scrape(repo, _hot(), actor_id, meta)

    assert await _name(repo, other_id) == "乙"
    rows, total = await repo.list_facet_dedup_reviews()
    assert total == 1
    assert (rows[0].status, rows[0].source, rows[0].names) == (
        FacetDedupStatus.PENDING,
        FacetDedupSource.SOUGOUWIKI,
        ["甲", "乙"],
    )
    assert await repo.list_tasks(task_types=[TaskType.NFO_FIELD_SYNC]) == []


@pytest.mark.asyncio
async def test_latest_name_held_by_other_actor_merges_into_it(repo: Repository) -> None:
    await repo.upsert_metadata("SNOS-1", actors=["河北彩伽", "河北彩花"])
    await repo.upsert_metadata("SNOS-9", actors=["河北彩花"])
    actor_id = await _female(repo, "河北彩伽")
    holder_id = await _female(repo, "河北彩花")
    meta = _meta(names=["河北彩伽", "河北彩花"], current="河北彩花", films=["SNOS-1", "SNOS-9"], page_name="河北彩花")

    result = await _scrape(repo, _hot(push=False), actor_id, meta)

    assert await repo.get_actor(actor_id) is None
    assert await _name(repo, holder_id) == "河北彩花"
    assert result.followups == []
    film = await repo.get_metadata_by_number("SNOS-1")
    assert film is not None and film.actors == ["河北彩花"]


@pytest.mark.asyncio
async def test_latest_name_held_by_unrelated_actor_goes_pending(repo: Repository) -> None:
    actor_id = await _actor(repo, "旧名", ["MY-1"])
    await _actor(repo, "新名", ["ELSE-1"])
    meta = _meta(names=["旧名", "新名"], current="新名", films=["MY-1"], page_name="旧名")

    await _scrape(repo, _hot(), actor_id, meta)

    assert await _name(repo, actor_id) == "旧名"
    rows, _ = await repo.list_facet_dedup_reviews()
    assert [(r.status, r.names) for r in rows] == [(FacetDedupStatus.PENDING, ["旧名", "新名"])]


@pytest.mark.asyncio
async def test_name_conflict_does_not_fail_the_scrape(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    actor_id = await _actor(repo, "旧名", ["MY-1"])
    meta = _meta(names=["旧名", "新名"], current="新名", films=["MY-1"], page_name="旧名")

    async def conflict(*_: object, **__: object) -> None:
        raise ValueError("名称已存在, 请使用合并")

    monkeypatch.setattr(repo, "rename_actor_with_review", conflict)

    await _scrape(repo, _hot(), actor_id, meta)

    assert await _name(repo, actor_id) == "旧名"
