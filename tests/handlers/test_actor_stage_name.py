"""演员刮削里 sougouwiki 的采信门槛与最新艺名: 番号无交集丢弃, 切换展示名, 并入或待审同一人的其它艺名."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event

from amane.aggregate.latest_stage_name import CurrentName
from amane.config import ActorScrapingConfig, FacetDedupConfig, HotSettings
from amane.crawlers.actor import ActorFetcher, ActorMetadata
from amane.crawlers.block import FailureReason
from amane.db.models import Actor, FacetDedupSource, FacetDedupStatus, FacetKind, MetadataActor, TaskType
from amane.db.repo_types import FacetGroupDraft
from amane.db.repos.actor_field_reviews import ActorIdentityDraft
from amane.enums import ActorField, ActorGender, SiteName
from amane.handlers import FacetDedupHandler, FacetDedupPayload, NfoFieldSyncPayload
from amane.handlers.actor_scrape import ActorScrapeHandler
from amane.handlers.actor_stage_name import StageNameUpdater, common_film_count
from amane.handlers.models import ActorScrapePayload, ActorScrapeResult, FacetDedupResult
from amane.handlers.protocol import TaskResult
from amane.net.errors import SourceError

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


def _hot(*, sync_nfo: bool = True, push: bool = False, single_min: int | None = None) -> HotSettings:
    hot = HotSettings(
        actor_scraping=ActorScrapingConfig(
            profile_sites=[SiteName.SOUGOUWIKI], image_sites=[], download_images=False, auto_push=push
        )
    )
    hot.facet_dedup = (
        FacetDedupConfig(sync_nfo=sync_nfo)
        if single_min is None
        else FacetDedupConfig(sync_nfo=sync_nfo, actor_single_source_min=single_min)
    )
    return hot


def _meta(
    *, names: list[str], current: str | None, films: list[str], page_name: str | None = None, complete: bool = False
) -> ActorMetadata:
    return ActorMetadata(
        name=page_name or names[0], aliases=names, current_name=current, film_numbers=films, films_complete=complete
    )


async def _actor(repo: Repository, name: str, numbers: list[str]) -> int:
    """演员各出演 ``numbers`` 里的影片 (每部影片只有这一位演员); 返回演员 id."""
    for number in numbers:
        await repo.upsert_metadata(number, actors=[name], release="2020-01-01")
    return await _female(repo, name)


async def _female(repo: Repository, name: str) -> int:
    [actor] = await repo.get_actors_by_names([name])
    assert actor.id is not None
    actor.gender = ActorGender.FEMALE
    await repo.save_actor(actor)
    return actor.id


async def _scrape(
    repo: Repository, hot: HotSettings, actor_id: int, meta: ActorMetadata | None, *, user: bool = True
) -> TaskResult[ActorScrapeResult]:
    """``user``: 用户在页面上发起的重刮 (带 ``sync_nfo``); 假 = 自动排的."""
    handler = ActorScrapeHandler(repo, _Factory({"sougouwiki": _Crawler(meta)}), AsyncMock(), hot, web_client=None)
    result = await handler.handle(ActorScrapePayload(actor_id=actor_id, sync_nfo=user))
    assert result.success, result.error
    return result


async def _name(repo: Repository, actor_id: int) -> str | None:
    actor = await repo.get_actor(actor_id)
    return None if actor is None else actor.name


@pytest.mark.parametrize(
    ("library", "listed", "expected"),
    [
        (["SSIS-834"], ["SSIS-834"], 1),
        (["ssis834"], ["SSIS-834"], 1),
        (["SSIS-834", "ABP-1"], ["IPX-1", "ABP-001", "abp-1", "SSIS-834"], 2),
        (["SSIS-834", "ssis834"], ["SSIS-834"], 1),
        (["SSIS-834"], ["SSIS-835"], 0),
        (["SSIS-834"], [], 0),
        ([], ["SSIS-834"], 0),
    ],
)
def test_common_film_count(library: list[str], listed: list[str], expected: int) -> None:
    assert common_film_count(library, listed) == expected


@pytest.mark.asyncio
async def test_gate_drops_result_without_common_films(repo: Repository) -> None:
    actor_id = await _actor(repo, "同名人", ["MY-1", "MY-2", "MY-3"])
    for number in (
        "OTHER-1",
        "OTHER-2",
    ):  # (用户 12-21) 页面作品在库里, 官方名单 (2 人收录, 完整) 署的是别的演员: 冲突片, 页面不是她
        await repo.upsert_metadata(
            number=number,
            actors=["他人甲", "他人乙"],
            release="2020-03-01",
            raw={
                "dmm": {"title": "x 2人収録", "actors": [{"name": n, "gender": "female"} for n in ("他人甲", "他人乙")]}
            },
        )
    meta = _meta(names=["同名人", "别的艺名"], current="别的艺名", films=["OTHER-1", "OTHER-2"], complete=True)

    await _scrape(repo, _hot(), actor_id, meta)

    assert await _name(repo, actor_id) == "同名人"
    assert await repo.get_actor_aliases(actor_id) == []
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.raw["sougouwiki"]["name"]  # 原始结果保留, 但不采用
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
    ("start", "namesake", "expected"),
    [
        pytest.param("佐々木玲奈(2013)", None, "佐々木玲奈", id="库里没有同名的另一位: 去掉年份"),
        pytest.param("佐々木玲奈(2013)", "佐々木玲奈", "佐々木玲奈(2013)", id="库里另有同名演员: 年份还要用来区分"),
        pytest.param("旧名", None, "佐々木玲奈", id="按最新艺名改成带年份的页面名后当场去掉年份"),
    ],
)
@pytest.mark.asyncio
async def test_year_marker_is_dropped_on_scrape_and_not_put_back(
    repo: Repository, start: str, namesake: str | None, expected: str
) -> None:
    """sougouwiki 用出道年份区分同名的人 (页面名 佐々木玲奈(2013)): 展示名去掉年份, 原写法进别名;
    之后 sougouwiki 跳转到带年份的页面时, 不把年份改回去."""
    actor_id = await _actor(repo, start, ["SNOS-1", "SNOS-2"])
    if namesake is not None:
        await _actor(repo, namesake, ["ABP-1"])
    meta = _meta(
        names=["佐々木玲奈"], current="佐々木玲奈(2013)", films=["SNOS-1", "SNOS-2"], page_name="佐々木玲奈(2013)"
    )

    await _scrape(repo, _hot(), actor_id, meta)
    assert await _name(repo, actor_id) == expected
    film = await repo.get_metadata_by_number("SNOS-1")
    assert film is not None and film.actors == [expected]
    if namesake is None:
        assert "佐々木玲奈(2013)" in await repo.get_actor_aliases(actor_id)
        [review] = [r for r in (await repo.list_facet_dedup_reviews())[0] if r.source is FacetDedupSource.RULE]
        assert review.status is FacetDedupStatus.AUTO_MERGED and review.names == ["佐々木玲奈(2013)", "佐々木玲奈"]
        if start != "佐々木玲奈(2013)":
            assert start in await repo.get_actor_aliases(actor_id)

    outcome = await StageNameUpdater(repo, _hot()).apply(actor_id, meta)
    assert outcome.renamed == 0
    assert await _name(repo, actor_id) == expected


@pytest.mark.asyncio
async def test_undone_rename_is_not_applied_again(repo: Repository) -> None:
    actor_id = await _actor(repo, "河北彩伽", ["SNOS-1", "SNOS-2"])
    meta = _meta(names=["河北彩伽", "河北彩花"], current="河北彩花", films=["SNOS-1", "SNOS-2"], page_name="河北彩花")
    await _scrape(repo, _hot(), actor_id, meta)
    [review] = (await repo.list_facet_dedup_reviews())[0]
    assert review.id is not None
    await repo.undo_facet_group(review.id)
    assert await _name(repo, actor_id) == "河北彩伽"
    # 撤销后新名挂回别名 (改名前的状态).
    assert await repo.get_actor_aliases(actor_id) == ["河北彩花"]

    await _scrape(repo, _hot(), actor_id, meta)

    assert await _name(repo, actor_id) == "河北彩伽"
    rows, total = await repo.list_facet_dedup_reviews()
    assert total == 1 and rows[0].status is FacetDedupStatus.UNDONE
    assert await repo.get_actor_aliases(actor_id) == ["河北彩花"]
    # 存量核对同样不再改回去.
    await repo.update_actor(actor_id, raw={})
    result = await _check(_dedup(repo, _ScriptedCrawler({"河北彩伽": meta, "河北彩花": meta})))
    assert (result.name_renamed, result.name_merged, result.name_pending) == (0, 0, 0)
    assert await _name(repo, actor_id) == "河北彩伽"


@pytest.mark.asyncio
async def test_undone_merge_is_not_redone(repo: Repository) -> None:
    await repo.upsert_metadata("SNOS-0", actors=["河北彩伽"])
    await repo.upsert_metadata("SNOS-2", actors=["彩花"])
    await repo.upsert_metadata("SNOS-3", actors=["彩花"])
    actor_id = await _female(repo, "河北彩伽")
    await _female(repo, "彩花")
    meta = _meta(names=["河北彩伽", "彩花"], current=None, films=["SNOS-0", "SNOS-2", "SNOS-3"])
    await _scrape(repo, _hot(), actor_id, meta)
    [review] = (await repo.list_facet_dedup_reviews())[0]
    assert review.status is FacetDedupStatus.AUTO_MERGED and review.id is not None
    await repo.undo_facet_group(review.id)
    assert sorted(a.name for a in await repo.list_actors()) == ["彩花", "河北彩伽"]

    await _scrape(repo, _hot(), actor_id, meta)

    assert sorted(a.name for a in await repo.list_actors()) == ["彩花", "河北彩伽"]
    rows, total = await repo.list_facet_dedup_reviews()
    assert total == 1 and rows[0].status is FacetDedupStatus.UNDONE


@pytest.mark.asyncio
async def test_manual_display_name_is_not_overridden(repo: Repository) -> None:
    actor_id = await _actor(repo, "旧名", ["MY-1"])
    await repo.rename_facet_change(FacetKind.ACTOR, actor_id, "我定的名字")
    meta = _meta(names=["旧名", "新名"], current="新名", films=["MY-1"], page_name="旧名")

    await _scrape(repo, _hot(), actor_id, meta)

    assert await _name(repo, actor_id) == "我定的名字"
    assert (await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.AUTO_MERGED]))[1] == 0
    assert await repo.list_tasks(task_types=[TaskType.NFO_FIELD_SYNC]) == []


@pytest.mark.parametrize(
    ("case", "hot", "current", "locked", "expected_name", "user"),
    [
        ("最新艺名与现名相同", _hot(), "甲", False, "甲", True),
        ("最新艺名只差全半角", _hot(), "ＡＢＣ", False, "ABC", True),
        ("没有最新艺名", _hot(), None, False, "甲", True),
        ("别名被锁不改名", _hot(), "乙", True, "甲", True),
        ("关了 NFO 同步只改库", _hot(sync_nfo=False), "乙", False, "乙", True),
        ("自动排的刮削不写媒体库", _hot(), "乙", False, "乙", False),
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
    user: bool,
) -> None:
    start = "ABC" if current == "ＡＢＣ" else "甲"
    actor_id = await _actor(repo, start, ["MY-1"])
    if locked:
        await repo.set_actor_locks(actor_id, [ActorField.ALIASES])
    meta = _meta(names=[start, "乙"], current=current, films=["MY-1"])

    await _scrape(repo, hot, actor_id, meta, user=user)

    assert await _name(repo, actor_id) == expected_name, case
    assert await repo.list_tasks(task_types=[TaskType.NFO_FIELD_SYNC]) == [], case


@pytest.mark.asyncio
async def test_other_title_name_with_solo_films_is_merged(repo: Repository) -> None:
    await repo.upsert_metadata("SNOS-0", actors=["河北彩伽"])
    await repo.upsert_metadata("SNOS-1", actors=["河北彩伽", "彩花"])
    await repo.upsert_metadata("SNOS-2", actors=["彩花"])
    await repo.upsert_metadata("SNOS-3", actors=["彩花"])
    actor_id = await _female(repo, "河北彩伽")
    other_id = await _female(repo, "彩花")
    meta = _meta(
        names=["河北彩伽", "河北彩花", "彩花"], current="河北彩花", films=["SNOS-0", "SNOS-1", "SNOS-2", "SNOS-3"]
    )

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
async def test_other_title_name_without_listed_films_goes_pending(repo: Repository) -> None:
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


@pytest.mark.parametrize(
    ("case", "other_solo", "merged"),
    [
        ("只共演过一部不并入", [], False),
        ("独立作品只有一部 (旧口径) 仍待审", ["B-1"], False),
        ("独立作品两部并入", ["B-1", "B-2"], True),
    ],
)
@pytest.mark.asyncio
async def test_costar_films_are_not_evidence_for_merging(
    repo: Repository, case: str, other_solo: list[str], merged: bool
) -> None:
    await repo.upsert_metadata("A-1", actors=["椿つぼみ"])
    await repo.upsert_metadata("XXX-001", actors=["椿つぼみ", "森野のぞみ"])
    for number in other_solo:
        await repo.upsert_metadata(number, actors=["森野のぞみ"])
    actor_id = await _female(repo, "椿つぼみ")
    other_id = await _female(repo, "森野のぞみ")
    meta = _meta(names=["椿つぼみ", "森野のぞみ"], current=None, films=["A-1", "XXX-001", *other_solo])

    await _scrape(repo, _hot(single_min=0), actor_id, meta)  # 0 = 关闭单一信息源, 旧口径

    assert (await repo.get_actor(other_id) is None) is merged, case
    assert await _name(repo, actor_id) == "椿つぼみ"
    rows, _ = await repo.list_facet_dedup_reviews()
    expected = FacetDedupStatus.AUTO_MERGED if merged else FacetDedupStatus.PENDING
    assert [(r.status, r.names) for r in rows] == [(expected, ["椿つぼみ", "森野のぞみ"])], case


@pytest.mark.asyncio
async def test_single_source_with_one_film_merges_and_records_basis(repo: Repository) -> None:
    """只有 sougouwiki 一个信息源、有 1 部独立作品可对照、没有别的来源冲突: 并入, 依据写进记录; 没有独立作品 (占位式) 的仍待审."""
    await repo.upsert_metadata("A-1", actors=["演员子甲"])
    await repo.upsert_metadata("XXX-001", actors=["演员子甲", "演员子乙"])
    await repo.upsert_metadata("B-1", actors=["演员子乙"])
    await repo.upsert_metadata("C-1", actors=["丙"])
    actor_id = await _female(repo, "演员子甲")
    other_id = await _female(repo, "演员子乙")
    await _female(repo, "丙")
    meta = _meta(names=["演员子甲", "演员子乙", "丙"], current=None, films=["A-1", "XXX-001", "B-1"])

    await _scrape(repo, _hot(), actor_id, meta)

    assert await repo.get_actor(other_id) is None
    rows, _ = await repo.list_facet_dedup_reviews()
    merged = [r for r in rows if r.status is FacetDedupStatus.AUTO_MERGED]
    assert len(merged) == 1 and "单一信息源 sougouwiki" in merged[0].reason
    pending = [r for r in rows if r.status is FacetDedupStatus.PENDING]
    assert [r.names for r in pending] == [["演员子甲", "丙"]]  # 页面没有列出丙的作品: 没有作品可对照, 仍交人工


@pytest.mark.asyncio
async def test_holder_of_latest_name_needs_solo_films_too(repo: Repository) -> None:
    await repo.upsert_metadata("OLD-1", actors=["旧名"])
    await repo.upsert_metadata("BOTH-1", actors=["旧名", "新名"])
    actor_id = await _female(repo, "旧名")
    holder_id = await _female(repo, "新名")
    meta = _meta(names=["旧名", "新名"], current="新名", films=["OLD-1", "BOTH-1"], page_name="旧名")

    await _scrape(repo, _hot(), actor_id, meta)

    assert await _name(repo, actor_id) == "旧名" and await _name(repo, holder_id) == "新名"
    rows, _ = await repo.list_facet_dedup_reviews()
    assert [(r.status, r.names) for r in rows] == [(FacetDedupStatus.PENDING, ["旧名", "新名"])]


@pytest.mark.parametrize(
    ("case", "second_actor_films", "dropped"),
    [("只有与另一个标题艺名共演的作品", [], True), ("还有独立作品", ["SOLO-1"], False)],
)
@pytest.mark.asyncio
async def test_gate_ignores_films_shared_with_another_title_name(
    repo: Repository, case: str, second_actor_films: list[str], dropped: bool
) -> None:
    cast: dict[str, dict[str, object]] = {
        "dmm": {"actors": [{"name": "甲甲甲"}, {"name": "乙乙乙"}]}
    }  # 同一来源快照的同一份名单里并列
    await repo.upsert_metadata("SHARED-1", actors=["甲甲甲", "乙乙乙"], raw=cast)
    for number in second_actor_films:
        await repo.upsert_metadata(number, actors=["甲甲甲"])
    actor_id = await _female(repo, "甲甲甲")
    await _female(repo, "乙乙乙")
    meta = _meta(names=["甲甲甲", "乙乙乙"], current=None, films=["SHARED-1", *second_actor_films])

    await _scrape(repo, _hot(), actor_id, meta)

    actor = await repo.get_actor(actor_id)
    assert actor is not None
    records = {r.site: r for r in await repo.list_actor_identity_records(actor_id)}
    assert (records["sougouwiki"].status == "foreign") is dropped, case


@pytest.mark.parametrize(
    ("case", "holder_name", "holder_alias", "films", "outcome"),
    [
        ("展示名写法不同的占有者并入", "河北 彩伽", None, 2, "merged"),
        ("别名占有者并入", "别人名", "河北彩伽", 2, "merged"),
        ("写法不同的占有者独立作品不足则待审", "河北 彩伽", None, 1, "pending"),
    ],
)
@pytest.mark.asyncio
async def test_latest_name_holder_is_found_by_key_or_alias(
    repo: Repository, case: str, holder_name: str, holder_alias: str | None, films: int, outcome: str
) -> None:
    await repo.upsert_metadata("OLD-1", actors=["旧名"])
    solo = [f"H-{index}" for index in range(films)]
    for number in solo:
        await repo.upsert_metadata(number, actors=[holder_name])
    actor_id = await _female(repo, "旧名")
    holder_id = await _female(repo, holder_name)
    if holder_alias:
        await repo.add_actor_alias(holder_id, holder_alias)
    meta = _meta(names=["旧名", "河北彩伽"], current="河北彩伽", films=["OLD-1", *solo], page_name="旧名")

    await _scrape(repo, _hot(single_min=0), actor_id, meta)  # 旧口径: 独立作品至少两部

    rows, _ = await repo.list_facet_dedup_reviews()
    if outcome == "merged":
        assert await _name(repo, actor_id) == "河北彩伽" or await _name(repo, holder_id) == "河北彩伽", case
        assert len(await repo.list_actors()) == 1, case
        assert [r.status for r in rows] == [FacetDedupStatus.AUTO_MERGED], case
    else:
        assert len(await repo.list_actors()) == 2, case
        assert [r.status for r in rows] == [FacetDedupStatus.PENDING], case


async def _same_key_actor(repo: Repository, name: str, numbers: list[str]) -> int:
    """直接建实体 (经 ``upsert_metadata`` 会按比对键并进已有的同写法演员); 返回演员 id."""
    film_ids: list[int] = []
    for number in numbers:
        await repo.upsert_metadata(number, actors=[])
        film = await repo.get_metadata_by_number(number)
        assert film is not None and film.id is not None
        film_ids.append(film.id)
    async with repo._write_session() as session:
        actor = Actor(name=name, gender=ActorGender.FEMALE)
        session.add(actor)
        await session.flush()
        assert actor.id is not None
        session.add_all(MetadataActor(metadata_id=film_id, actor_id=actor.id) for film_id in film_ids)
        await session.commit()
        return actor.id


@pytest.mark.asyncio
async def test_duplicate_with_same_key_as_own_name_is_not_skipped(repo: Repository) -> None:
    actor_id = await _same_key_actor(repo, "河北彩伽", ["OWN-1"])
    await _same_key_actor(repo, "河北 彩伽", ["DUP-1", "DUP-2"])
    meta = _meta(names=["河北彩伽"], current="河北彩伽", films=["OWN-1", "DUP-1", "DUP-2"])

    await _scrape(repo, _hot(), actor_id, meta)

    assert [a.name for a in await repo.list_actors()] == ["河北彩伽"]


@pytest.mark.asyncio
async def test_latest_name_held_by_other_actor_merges_into_it(repo: Repository) -> None:
    await repo.upsert_metadata("SNOS-0", actors=["河北彩伽"])
    await repo.upsert_metadata("SNOS-1", actors=["河北彩伽", "河北彩花"])
    await repo.upsert_metadata("SNOS-8", actors=["河北彩花"])
    await repo.upsert_metadata("SNOS-9", actors=["河北彩花"])
    actor_id = await _female(repo, "河北彩伽")
    holder_id = await _female(repo, "河北彩花")
    meta = _meta(
        names=["河北彩伽", "河北彩花"],
        current="河北彩花",
        films=["SNOS-0", "SNOS-1", "SNOS-8", "SNOS-9"],
        page_name="河北彩花",
    )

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


class _ScriptedCrawler:
    """按查找名给结果: ``ActorMetadata`` 命中, ``None`` 未命中, 异常 (含取消) 则抛出."""

    def __init__(self, answers: dict[str, ActorMetadata | BaseException | None]) -> None:
        self._answers = answers
        self.calls: list[str] = []

    async def fetch(self, name: str) -> ActorMetadata | None:
        self.calls.append(name)
        answer = self._answers.get(name)
        if isinstance(answer, BaseException):
            raise answer
        return answer


def _dedup(
    repo: Repository, crawler: _ScriptedCrawler | None, *, name_check: bool = True, sync_nfo: bool = True
) -> FacetDedupHandler:
    hot = HotSettings()
    hot.facet_dedup = FacetDedupConfig(actor_name_check=name_check, sync_nfo=sync_nfo)
    factory = None if crawler is None else _Factory({"sougouwiki": crawler})
    return FacetDedupHandler(repo, hot, actor_factory=factory)


async def _check(handler: FacetDedupHandler) -> FacetDedupResult:
    result = await handler.handle(FacetDedupPayload(kind=FacetKind.ACTOR))
    assert result.success and result.result is not None
    return result.result


@pytest.mark.asyncio
async def test_name_check_renames_merges_and_remembers_the_answer(repo: Repository) -> None:
    await repo.upsert_metadata("SNOS-0", actors=["河北彩伽"])
    await repo.upsert_metadata("SNOS-1", actors=["河北彩伽", "彩花"])
    await repo.upsert_metadata("SNOS-2", actors=["彩花"])
    await repo.upsert_metadata("SNOS-3", actors=["彩花"])
    await repo.upsert_metadata("ELSE-1", actors=["路人"])
    actor_id = await _female(repo, "河北彩伽")
    await _female(repo, "彩花")
    await _female(repo, "路人")
    answer = _meta(
        names=["河北彩伽", "河北彩花", "彩花"],
        current="河北彩花",
        films=["SNOS-0", "SNOS-1", "SNOS-2", "SNOS-3"],
        page_name="河北彩伽",
    )
    crawler = _ScriptedCrawler({"河北彩伽": answer, "彩花": answer, "路人": None})

    result = await _check(_dedup(repo, crawler))

    assert (
        result.name_checked,
        result.name_renamed,
        result.name_merged,
        result.name_pending,
        result.name_not_found,
        result.name_failed,
    ) == (2, 1, 1, 0, 1, 0)
    assert await _name(repo, actor_id) == "河北彩花"
    names = sorted(a.name for a in await repo.list_actors())
    assert names == ["河北彩花", "路人"]
    sources = {r.source for r in (await repo.list_facet_dedup_reviews())[0]}
    assert sources == {FacetDedupSource.SOUGOUWIKI}
    survivor = await repo.get_actor(actor_id)
    assert survivor is not None and survivor.raw["sougouwiki"]["current_name"] == "河北彩花"

    # 快照还新: 再查一次不再请求, 也不重复改动.
    calls = len(crawler.calls)
    again = await _check(_dedup(repo, crawler))
    assert len(crawler.calls) == calls
    assert (again.name_checked, again.name_renamed, again.name_merged) == (0, 0, 0)


@pytest.mark.asyncio
async def test_name_check_not_found_is_remembered_and_stale_snapshot_is_rechecked(repo: Repository) -> None:
    actor_id = await _actor(repo, "甲", ["MY-1"])
    crawler = _ScriptedCrawler({"甲": None})
    handler = _dedup(repo, crawler)

    first = await _check(handler)
    assert (first.name_checked, first.name_not_found) == (1, 1)
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.raw["sougouwiki"]["fetched_at"] is not None
    assert (await _check(handler)).name_checked == 0
    assert crawler.calls == ["甲"]

    old = (datetime.now(UTC) - timedelta(days=45)).isoformat()
    await repo.update_actor(actor_id, raw={"sougouwiki": {"fetched_at": old}})
    assert (await _check(handler)).name_checked == 1
    assert crawler.calls == ["甲", "甲"]


@pytest.mark.asyncio
async def test_name_check_gate_and_lookup_names(repo: Repository) -> None:
    await _actor(repo, "甲", ["MY-1"])
    await _actor(repo, "乙", ["MY-2"])
    alias_actor = await _actor(repo, "丙", ["MY-3"])
    await repo.add_actor_alias(alias_actor, "丙别名")
    foreign = _meta(names=["甲", "甲甲"], current="甲甲", films=["OTHER-1"])
    crawler = _ScriptedCrawler(
        {
            "甲": foreign,
            "乙": SourceError(FailureReason.NOT_FOUND, detail="404"),
            "丙": None,
            "丙别名": _meta(names=["丙", "丙别名"], current="丙", films=["MY-3"]),
        }
    )

    result = await _check(_dedup(repo, crawler))

    # 乙在站点上被答复「没有」: 与未命中同样计未找到.
    # 甲: 番号对不上不采信; 乙: 站点答复「没有」按未命中; 丙: 展示名未命中后换别名查到.
    assert (result.name_checked, result.name_not_found, result.name_renamed) == (3, 2, 0)
    assert crawler.calls == ["甲", "乙", "丙", "丙别名"]


@pytest.mark.asyncio
async def test_name_check_only_asks_eligible_actors(repo: Repository) -> None:
    await _actor(repo, "女优", ["MY-1"])
    male_id = await _actor(repo, "男优", ["MY-2"])
    await repo.batch_set_actor_gender([male_id], ActorGender.MALE)
    async with repo._write_session() as session:
        session.add(Actor(name="没有影片", gender=ActorGender.FEMALE))
        await session.commit()
    crawler = _ScriptedCrawler({})

    result = await _check(_dedup(repo, crawler))

    assert crawler.calls == ["女优"]
    assert result.name_checked == 1


@pytest.mark.asyncio
async def test_name_check_stops_after_consecutive_failures(repo: Repository) -> None:
    for index in range(7):
        await _actor(repo, f"演员{index}", [f"MY-{index}"])
    boom = SourceError(FailureReason.NETWORK, detail="down")
    crawler = _ScriptedCrawler({f"演员{index}": boom for index in range(7)})

    result = await _check(_dedup(repo, crawler))

    assert (result.name_failed, result.name_checked, result.name_check_stopped) == (5, 0, True)
    assert len(crawler.calls) == 5
    # 失败的不写快照, 下次还会核对.
    assert len(await repo.list_actors_for_name_check(stale_before=datetime.now(UTC), site="sougouwiki")) == 7


@pytest.mark.asyncio
async def test_pending_rows_are_written_before_the_name_check_so_cancelling_keeps_them(repo: Repository) -> None:
    # 纯拉丁字母的写法只差大小写: 第一步交人工, 进待审.
    await repo.upsert_metadata("MY-1", actors=["AIKA"])
    await repo.upsert_metadata("MY-2", actors=["Aika"])
    crawler = _ScriptedCrawler({"AIKA": asyncio.CancelledError()})

    with pytest.raises(asyncio.CancelledError):
        await _check(_dedup(repo, crawler))

    rows, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert [(r.source, sorted(r.names)) for r in rows] == [(FacetDedupSource.KEY, ["AIKA", "Aika"])]


@pytest.mark.parametrize(
    ("case", "name_check", "has_factory"),
    [("配置关了", False, True), ("没有演员来源工厂", True, False)],
)
@pytest.mark.asyncio
async def test_name_check_skipped(repo: Repository, case: str, name_check: bool, has_factory: bool) -> None:
    await _actor(repo, "甲", ["MY-1"])
    crawler = _ScriptedCrawler({})

    result = await _check(_dedup(repo, crawler if has_factory else None, name_check=name_check))

    assert crawler.calls == [] and result.name_checked == 0, case


@pytest.mark.asyncio
async def test_name_check_follows_actor_name_check_setting(repo: Repository) -> None:
    await _actor(repo, "甲", ["MY-1"])
    off = _ScriptedCrawler({"甲": None})
    on = _ScriptedCrawler({"甲": None})

    off_result = await _check(_dedup(repo, off, name_check=False))
    on_result = await _check(_dedup(repo, on, name_check=True))

    assert (off.calls, off_result.name_checked) == ([], 0)
    assert (on.calls, on_result.name_checked) == (["甲"], 1)


@pytest.mark.asyncio
async def test_name_check_unavailable_source(repo: Repository) -> None:
    await _actor(repo, "甲", ["MY-1"])
    hot = HotSettings()
    result = await _check(FacetDedupHandler(repo, hot, actor_factory=_Factory({})))
    assert result.name_check_unavailable and result.name_checked == 0


@pytest.mark.asyncio
async def test_name_check_counts_pending(repo: Repository) -> None:
    await _actor(repo, "甲", ["MY-1"])
    await _actor(repo, "乙", ["ELSE-1"])
    crawler = _ScriptedCrawler({"甲": _meta(names=["甲", "乙"], current=None, films=["MY-1"]), "乙": None})

    result = await _check(_dedup(repo, crawler))

    assert (result.name_pending, result.name_merged, result.name_renamed) == (1, 0, 0)
    rows, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert [r.names for r in rows] == [["甲", "乙"]]
    # 再查重不会清掉 sougouwiki 的待审行.
    await repo.update_actor(1, raw={})
    again = await _check(_dedup(repo, crawler))
    assert again.pending == 0
    assert (await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING]))[1] == 1


@pytest.mark.asyncio
async def test_payload_name_check_false_skips_the_check(repo: Repository) -> None:
    """批量刮削后的自动查重不逐个核对艺名 (台账 Q210)."""
    await _actor(repo, "甲", ["MY-1"])
    crawler = _ScriptedCrawler({"甲": None})

    result = await _dedup(repo, crawler, name_check=True).handle(
        FacetDedupPayload(kind=FacetKind.ACTOR, name_check=False)
    )

    assert result.success and result.result is not None
    assert (crawler.calls, result.result.name_checked) == ([], 0)


@pytest.mark.asyncio
async def test_profile_backs_relaxes_the_solo_film_count_only_for_non_placeholder_pages(repo: Repository) -> None:
    """用户 12-18 #9: 单一信息源放宽开着 (``actor_single_source_min`` 在 1 与 2 之间) 时, 页面有资料项或头像 (别名不算) 就不再要求独立作品数;
    只有名字和别名的占位页、放宽关着 (0) 时不放宽."""
    profiled = ActorMetadata(name="甲", aliases=["乙"], birthday="1995-03-04")
    placeholder = ActorMetadata(name="甲", aliases=["乙"])
    with_image = ActorMetadata(name="甲", aliases=["乙"], image_urls=["https://example.invalid/a.jpg"])
    on = StageNameUpdater(repo, _hot(single_min=1))
    assert on.profile_backs(profiled, 0) and on.profile_backs(with_image, 0) and not on.profile_backs(placeholder, 0)
    assert not StageNameUpdater(repo, _hot(single_min=0)).profile_backs(profiled, 0)
    assert not StageNameUpdater(repo, _hot(single_min=2)).profile_backs(profiled, 0)  # 2 = 默认口径, 本来就要两部
    listed = profiled.model_copy(update={"film_numbers": ["ZZ-1"]})  # (审查第 3 轮) 列了作品却没有对方的: 不放宽
    assert on.profile_backs(listed, 1) and not on.profile_backs(listed, 0)


@pytest.mark.parametrize(
    ("status", "sougou_current", "expected", "reason"),
    [
        pytest.param(
            "accepted",
            None,
            "最上ゆら",
            "avbase 最新原创作品 NEW-1 (2025-12-27) 的署名, sougouwiki 也记着这个名字",
            id="avbase 作品署名",
        ),
        pytest.param(
            "accepted",
            "皆川ゆうな",
            "最上ゆら",
            "avbase 最新原创作品 NEW-1 (2025-12-27) 的署名, sougouwiki 也记着这个名字",
            id="不被 sougouwiki 跳转改回旧名",
        ),
        pytest.param(
            "held", "最上美香", "最上美香", "sougouwiki 记载的最新艺名", id="avbase 身份没采信: 照 sougouwiki"
        ),
        pytest.param("held", None, "皆川ゆうな", None, id="都没有: 不改"),
    ],
)
@pytest.mark.asyncio
async def test_latest_name_follows_avbase_credits(
    repo: Repository, status: str, sougou_current: str | None, expected: str, reason: str | None
) -> None:
    """(fork) sougouwiki 页面名停在旧名 (皆川ゆうな), avbase 原创作品的署名是新名: 按 avbase 改, 依据写进审核记录."""
    actor_id = await _actor(repo, "皆川ゆうな", ["CAWD-089"])
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.raw = {
        "avbase": {
            "name": "最上ゆら",
            "aliases": ["皆川ゆうな", "最上美香"],
            "current_name": "最上ゆら",
            "current_name_basis": "avbase 最新原创作品 NEW-1 (2025-12-27) 的署名",
        }
    }
    await repo.save_actor(actor)
    await repo.replace_actor_identity_records(
        actor_id, [ActorIdentityDraft("avbase", "films", status, 1, 30, "", {}, None)]
    )
    meta = _meta(names=["皆川ゆうな", "最上ゆら", "最上美香"], current=sougou_current, films=["CAWD-089"])

    await StageNameUpdater(repo, _hot()).apply(actor_id, meta)

    assert await _name(repo, actor_id) == expected
    rows, _ = await repo.list_facet_dedup_reviews()
    assert [r.reason for r in rows] == ([reason] if reason else [])


@pytest.mark.asyncio
async def test_latest_name_without_a_sougouwiki_page(repo: Repository) -> None:
    """(fork) 没有 sougouwiki 结果的演员刮削也按 avbase 定的最新艺名改名 (库里 minnano 快照的别名记着这个名字)."""
    actor_id = await _actor(repo, "橋本ありな", ["SNIS-1"])
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.raw = {
        "avbase": {"name": "新ありな", "current_name": "新ありな", "current_name_basis": "依据"},
        "minnano": {"name": "橋本ありな", "aliases": ["新ありな"]},
    }
    await repo.save_actor(actor)
    await repo.replace_actor_identity_records(
        actor_id,
        [
            ActorIdentityDraft("avbase", "films", "accepted", 1, 1, "", {}, None),
            ActorIdentityDraft("minnano", "films", "accepted", 1, 1, "", {}, None),
        ],
    )

    await StageNameUpdater(repo, _hot()).apply(actor_id, ActorMetadata())

    assert await _name(repo, actor_id) == "新ありな"
    assert await repo.get_actor_aliases(actor_id) == ["橋本ありな"]


@pytest.mark.parametrize(
    ("display", "own_listed", "status"),
    [
        pytest.param("有栖すず", False, FacetDedupStatus.PENDING, id="own-films-not-on-the-page-goes-pending"),
        pytest.param("Alice", False, None, id="only-a-given-name-links-them-is-not-proposed"),
        pytest.param("Alice", True, FacetDedupStatus.AUTO_MERGED, id="own-film-on-the-page-merges-under-the-full-name"),
    ],
)
@pytest.mark.asyncio
async def test_merge_needs_the_actors_own_evidence_for_the_page(
    repo: Repository, display: str, own_listed: bool, status: FacetDedupStatus | None
) -> None:
    """(fork) 页面带出的合并还要本演员自己对这一页有身份证据 (作品重合, 或页面主名就是她不是通用名的展示名), 否则只提待审;
    只靠单独一个名连上的连待审也不提; 通用名演员并入页面标题里的全名演员时展示名取全名 (3130 Alice 曾并掉 鈴木ありす 并把展示名改成 Alice)."""
    alice = await _actor(repo, display, ["QBD-011"])
    other = await _actor(repo, "鈴木ありす", ["HUNT-797"])
    films = ["HUNT-797", *(["QBD-011"] if own_listed else [])]
    meta = _meta(names=["鈴木ありす", display], current=None, films=films, page_name="鈴木ありす")

    outcome = await StageNameUpdater(repo, _hot()).apply(alice, meta)

    rows, _ = await repo.list_facet_dedup_reviews()
    if status is FacetDedupStatus.AUTO_MERGED:
        assert outcome.merged == 1
        survivor = outcome.actor_id if outcome.actor_id is not None else alice
        assert await _name(repo, survivor) == "鈴木ありす"
        assert [r.status for r in rows] == [FacetDedupStatus.AUTO_MERGED]
    else:
        assert outcome.merged == 0
        assert await _name(repo, alice) == display and await _name(repo, other) == "鈴木ありす"
        assert [r.status for r in rows] == ([status] if status else [])
        assert all("对不上" in r.reason for r in rows)


@pytest.mark.parametrize(
    ("display", "own_listed", "renamed"),
    [
        pytest.param("モカ", False, False, id="generic-display-name-without-own-films-keeps-the-name"),
        pytest.param("モカ", True, True, id="generic-display-name-with-own-film-on-the-page"),
        pytest.param("本庄ひな", False, False, id="full-display-name-but-the-listed-films-are-not-hers"),
        pytest.param("本庄ひな", None, True, id="page-named-after-a-full-display-name-lists-nothing"),
    ],
)
@pytest.mark.asyncio
async def test_sougouwiki_rename_needs_the_actors_own_evidence(
    repo: Repository, display: str, own_listed: bool | None, renamed: bool
) -> None:
    """(fork) 只凭 sougouwiki 记载的最新艺名改名: 页面列了作品却都不是她的 (可能是同名的另一个人)、或主名是通用展示名又没有作品可对时不改."""
    actor_id = await _actor(repo, display, ["OWN-001"])
    films = [] if own_listed is None else ["OTHER-001", *(["OWN-001"] if own_listed else [])]
    meta = _meta(names=[display, "新名字"], current="新名字", films=films)

    outcome = await StageNameUpdater(repo, _hot()).apply(actor_id, meta)

    assert outcome.renamed == int(renamed)
    assert await _name(repo, actor_id) == ("新名字" if renamed else display)


@pytest.mark.asyncio
async def test_film_credits_undo_a_rename_to_an_older_name(repo: Repository) -> None:
    """(fork) 展示名曾被改成 sougouwiki 停在旧名的页面名: 库里影片最近署的是新名, 刮削时改回来, 再算一遍不变."""
    for number, release, credited in (
        ("OLD-001", "2020-01-01", "花野旧"),
        ("NEW-001", "2024-06-01", "花野新"),
        ("NEW-002", "2025-01-01", "花野新"),
    ):
        await repo.upsert_metadata(
            number,
            actors=["花野旧"],
            release=release,
            title="作品",
            studio=number,  # 各家片商: 写法相近的名字只有一家片商时保持现名
            raw={"dmm": {"actors": [{"name": credited}]}},
        )
    actor_id = await _female(repo, "花野旧")
    assert await repo.add_actor_alias(actor_id, "花野新")
    page = _meta(names=["花野旧", "花野新"], current="花野旧", films=["OLD-001"])

    for _ in range(2):
        await StageNameUpdater(repo, _hot()).apply(actor_id, page)
        assert await _name(repo, actor_id) == "花野新"
    rows, _ = await repo.list_facet_dedup_reviews()
    assert [r.reason for r in rows] == [
        "单人作品 (含素人) 上各名字的使用时间不重叠, 最新的是 「花野新」2024-06-01 (NEW-001) 至 2025-01-01 (NEW-002); "
        "此前: 「花野旧」2020-01-01 (OLD-001)"
    ]


async def _male(repo: Repository, actor_id: int) -> None:
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.gender = ActorGender.MALE
    await repo.save_actor(actor)


async def _list_apart(repo: Repository, number: str, first: str, second: str) -> None:
    """一部片的站点出演名单把 ``first`` 与 ``second`` 分开列."""
    cast = [{"name": n, "gender": "female"} for n in (first, second)]
    await repo.upsert_metadata(number, actors=[first, second], release="2020-01-01", raw={"dmm": {"actors": cast}})


@pytest.mark.parametrize("contradiction", ["gender", "listed-apart"])
@pytest.mark.asyncio
async def test_hard_contradiction_is_checked_after_merging_into_the_holder(
    repo: Repository, contradiction: str
) -> None:
    """(fork) 本演员先并进最新艺名那一位、原来那一行删掉后, 后面的艺名仍要和现存的那一位查硬反证."""
    actor_id = await _actor(repo, "青木一花", ["OWN-1", "OWN-2"])
    holder_id = await _actor(repo, "赤井二葉", ["NEW-1", "NEW-2"])
    other_id = await _actor(repo, "白石三咲", ["OTH-1", "OTH-2"])
    if contradiction == "gender":
        await _male(repo, other_id)
    else:
        await _list_apart(repo, "BOTH-1", "赤井二葉", "白石三咲")
    meta = _meta(
        names=["青木一花", "赤井二葉", "白石三咲"],
        current="赤井二葉",
        films=["OWN-1", "OWN-2", "NEW-1", "NEW-2", "OTH-1", "OTH-2"],
    )

    outcome = await StageNameUpdater(repo, _hot()).apply(actor_id, meta)

    assert await repo.get_actor(actor_id) is None
    assert await _name(repo, other_id) == "白石三咲"
    assert (outcome.actor_id, outcome.merged, outcome.pending) == (holder_id, 1, 1)
    rows, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    [row] = rows
    assert row.names == ["赤井二葉", "白石三咲"]
    assert ("性别不同" if contradiction == "gender" else "名单把两人分开列") in row.reason


@pytest.mark.asyncio
async def test_hard_contradiction_is_checked_after_merging_into_a_title_name(repo: Repository) -> None:
    """(fork) 标题里的艺名那一步把本演员并进对方 (对方的全名留下) 之后, 再下一个艺名同样查硬反证."""
    actor_id = await _actor(repo, "Alice", ["OWN-1", "OWN-2"])
    full_id = await _actor(repo, "有栖すず", ["NEW-1", "NEW-2"])
    other_id = await _actor(repo, "白石三咲", ["OTH-1", "OTH-2"])
    await _male(repo, other_id)
    meta = _meta(
        names=["有栖すず", "Alice", "白石三咲"],
        current=None,
        films=["OWN-1", "OWN-2", "NEW-1", "NEW-2", "OTH-1", "OTH-2"],
    )

    outcome = await StageNameUpdater(repo, _hot()).apply(actor_id, meta)

    assert await repo.get_actor(actor_id) is None
    assert await _name(repo, other_id) == "白石三咲"
    assert (outcome.actor_id, outcome.merged, outcome.pending) == (full_id, 1, 1)


@pytest.mark.asyncio
async def test_outcome_keeps_the_actor_that_survives_the_holder_merge(repo: Repository) -> None:
    """(fork) 最新艺名只靠别名连到另一位、本演员影片更多时, 留下的是本演员那一行: 之后的比对和返回的 id 都指它."""
    actor_id = await _actor(repo, "青木一花", ["OWN-1", "OWN-2", "OWN-3"])
    holder_id = await _actor(repo, "緑川四葉", ["NEW-1", "NEW-2"])
    await repo.add_actor_alias(holder_id, "赤井二葉")
    other_id = await _actor(repo, "白石三咲", ["OTH-1", "OTH-2"])
    await _male(repo, other_id)
    meta = _meta(
        names=["青木一花", "赤井二葉", "緑川四葉", "白石三咲"],
        current="赤井二葉",
        films=["OWN-1", "OWN-2", "OWN-3", "NEW-1", "NEW-2", "OTH-1", "OTH-2"],
    )

    outcome = await StageNameUpdater(repo, _hot()).apply(actor_id, meta)

    assert await _name(repo, actor_id) == "赤井二葉"
    assert await repo.get_actor(holder_id) is None
    assert await _name(repo, other_id) == "白石三咲"
    assert outcome.actor_id == actor_id


@pytest.mark.asyncio
async def test_costar_films_stay_excluded_after_merging_into_a_holder_outside_the_titles(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(fork) 最新艺名不在页面标题里时, 本演员并过去以后, 与她共演的片仍不算对方的独立作品."""
    actor_id = await _actor(repo, "青木一花", ["OWN-1"])
    holder_id = await _actor(repo, "赤井二葉", ["NEW-1", "NEW-2"])
    for number in ("BOTH-1", "BOTH-2"):
        await repo.upsert_metadata(number, actors=["青木一花", "白石三咲"], release="2020-01-01")
    other_id = await _female(repo, "白石三咲")
    meta = _meta(names=["青木一花", "白石三咲"], current=None, films=["OWN-1", "NEW-1", "NEW-2", "BOTH-1", "BOTH-2"])
    updater = StageNameUpdater(repo, _hot())

    async def latest(*_: object) -> CurrentName:
        return CurrentName("赤井二葉", "avbase 依据")

    monkeypatch.setattr(updater, "latest_name", latest)

    outcome = await updater.apply(actor_id, meta)

    assert outcome.actor_id == holder_id
    assert await _name(repo, other_id) == "白石三咲"
    assert outcome.merged == 1


@pytest.mark.asyncio
async def test_a_single_source_rename_by_usage_is_withdrawn(repo: Repository) -> None:
    """(fork) 按单人作品时间改的名只有一个独立来源: 改回原名, 只撤一次."""
    actor_id = await _actor(repo, "架空旧", ["CAWD-089"])
    draft = FacetGroupDraft(
        kind=FacetKind.ACTOR,
        names=["架空旧", "架空新"],
        suggested_canonical="架空新",
        reason="单人作品 (含素人) 上各名字的使用时间不重叠, 最新的是「架空新」",
        source=FacetDedupSource.SOUGOUWIKI,
    )
    assert await repo.rename_actor_with_review(actor_id, "架空新", draft) is not None
    meta = _meta(names=["架空新"], current=None, films=["CAWD-089"])
    for _ in range(2):
        await StageNameUpdater(repo, _hot()).apply(actor_id, meta)
        assert await _name(repo, actor_id) == "架空旧"
    rows, _ = await repo.list_facet_dedup_reviews()
    assert sum(r.reason.startswith("撤回自动改名") for r in rows) == 1


async def _renamed_by_usage(repo: Repository, new_credits: list[str], page_name: str) -> int:
    """演员按单人作品时间从「花野旧子」改成了「月島新子」; avbase 页署过这些单人作品."""
    actor_id = await _actor(repo, "花野旧子", ["CAWD-089"])
    draft = FacetGroupDraft(
        kind=FacetKind.ACTOR,
        names=["花野旧子", "月島新子"],
        suggested_canonical="月島新子",
        reason="单人作品 (含素人) 上各名字的使用时间不重叠, 最新的是「月島新子」",
        source=FacetDedupSource.SOUGOUWIKI,
    )
    assert await repo.rename_actor_with_review(actor_id, "月島新子", draft) is not None
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    solo = {
        "花野旧子": [["2020-01-01", "DDD-004"]],
        "月島新子": [[day, f"{day[:4]}-{n}"] for n, day in enumerate(new_credits)],
    }
    actor.raw = {
        "avbase": ActorMetadata(name=page_name, solo_credits=solo).model_dump(mode="json"),
        "minnano": ActorMetadata(name="花野旧子", aliases=["月島新子"]).model_dump(mode="json"),
    }
    await repo.save_actor(actor)
    await repo.replace_actor_identity_records(
        actor_id,
        [ActorIdentityDraft(site, "films", "accepted", 1, 1, "", {}, None) for site in ("avbase", "minnano")],
    )
    return actor_id


@pytest.mark.asyncio
async def test_a_rename_backed_by_one_maker_and_one_site_is_kept(repo: Repository) -> None:
    actor_id = await _renamed_by_usage(repo, ["2026-01-01"], "月島新子")
    await StageNameUpdater(repo, _hot()).apply(actor_id, _meta(names=["月島新子"], current=None, films=["CAWD-089"]))
    assert await _name(repo, actor_id) == "月島新子"


@pytest.mark.asyncio
async def test_a_return_to_an_older_name_is_not_withdrawn(repo: Repository) -> None:
    """(fork, B-07) 早年用过又改回来的名字, 最近一部署的是它: 不撤."""
    actor_id = await _renamed_by_usage(repo, ["2018-01-01", "2026-01-01", "2026-02-01"], "月島新子")
    await StageNameUpdater(repo, _hot()).apply(actor_id, _meta(names=["月島新子"], current=None, films=["CAWD-089"]))
    assert await _name(repo, actor_id) == "月島新子"


@pytest.mark.asyncio
async def test_an_undone_withdrawal_is_not_repeated(repo: Repository) -> None:
    actor_id = await _renamed_by_usage(repo, ["2026-01-01"], "花野旧子")
    meta = _meta(names=["月島新子"], current=None, films=["CAWD-089"], page_name="花野旧子")
    await StageNameUpdater(repo, _hot()).apply(actor_id, meta)
    assert await _name(repo, actor_id) == "花野旧子"
    rows, _ = await repo.list_facet_dedup_reviews()
    [withdrawal] = [r for r in rows if r.reason.startswith("撤回自动改名")]
    assert withdrawal.id is not None
    assert await repo.undo_facet_group(withdrawal.id) is not None
    await StageNameUpdater(repo, _hot()).apply(actor_id, meta)
    assert await _name(repo, actor_id) == "月島新子"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("credits", "backed", "kept"),
    [
        (["2026-01-01"], True, True),  # 有资料页主名、不比原名早: 说不出错处
        (["2026-01-01"], False, False),  # 缺第二个独立来源 (用户 12-19)
        (["2018-01-01", "2026-01-01"], True, True),  # 早年用过又改回来, 最近一部是现名 (B-07、D1277)
        # 边界: 两个名字最早的发行日期同一天 (原名 2020-01-01). 不撤: 同一天说明不了现名更旧, 最近一部仍署现名 (B-07)
        (["2020-01-01", "2026-01-01"], True, True),
    ],
)
@pytest.mark.asyncio
async def test_a_rename_is_withdrawn_only_when_something_is_wrong_with_it(
    repo: Repository, credits: list[str], backed: bool, kept: bool
) -> None:
    """(fork, B-07) 从原名推不出现名本身不是撤回理由; 缺第二来源或比原名更早才撤."""
    actor_id = await _renamed_by_usage(repo, credits, "月島新子" if backed else "花野旧子")  # 资料页主名 = 第二来源
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    updater = StageNameUpdater(repo, _hot())
    updater._settle_from = AsyncMock(return_value=None)
    await updater._withdraw_rename(actor, _meta(names=["花野旧子"], current=None, films=["CAWD-089"]), False)
    assert await _name(repo, actor_id) == ("月島新子" if kept else "花野旧子")


@pytest.mark.asyncio
async def test_rename_records_are_not_read_as_a_whole_table_for_each_actor(repo: Repository) -> None:
    """(fork, B-07) 每刮一位演员只取和这个名字有关的改名记录."""
    actor_id = await _renamed_by_usage(repo, ["2026-01-01"], "月島新子")
    statements: list[str] = []

    def record(_conn: object, _cursor: object, statement: str, *_: object) -> None:
        if statement.lstrip().upper().startswith("SELECT") and "FROM facet_dedup_reviews" in statement:
            statements.append(statement)

    event.listen(repo._engine.sync_engine, "before_cursor_execute", record)
    try:
        await StageNameUpdater(repo, _hot()).apply(
            actor_id, _meta(names=["月島新子"], current=None, films=["CAWD-089"])
        )
    finally:
        event.remove(repo._engine.sync_engine, "before_cursor_execute", record)
    history = [s for s in statements if "facet_dedup_reviews.status IN" in s and "facet_dedup_reviews.reason" in s]
    assert history
    assert all("facet_dedup_reviews.decided_canonical =" in s for s in history), history


@pytest.mark.asyncio
@pytest.mark.parametrize(("new_day", "kept"), [("2019-01-01", False), ("2026-01-01", True)])
async def test_an_older_dmm_number_withdraws_only_when_the_latest_work_is_the_original(
    repo: Repository, new_day: str, kept: bool
) -> None:
    """(fork, B-07) 现名的 DMM 女优编号比原名早: 最近一部署原名才撤, 最近一部署现名不撤 (按发行日期, 原名最近 2020-01-01)."""
    actor_id = await _renamed_by_usage(repo, [new_day], "月島新子")
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.raw is not None
    actor.raw = {**actor.raw, "avbase": {**actor.raw["avbase"], "name_ids": {"月島新子": "100", "花野旧子": "200"}}}
    await repo.save_actor(actor)
    updater = StageNameUpdater(repo, _hot())
    updater._settle_from = AsyncMock(return_value=None)
    await updater._withdraw_rename(actor, _meta(names=["月島新子"], current=None, films=["CAWD-089"]), False)
    assert await _name(repo, actor_id) == ("月島新子" if kept else "花野旧子")


@pytest.mark.asyncio
async def test_withdrawing_counts_the_sougouwiki_page_like_renaming_does(repo: Repository) -> None:
    """(fork, B-07) 第二来源只有这次的 sougouwiki 结果给得出时, 不算缺第二来源."""
    actor_id = await _renamed_by_usage(repo, ["2026-01-01"], "花野旧子")
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.raw is not None
    actor.raw = {**actor.raw, "minnano": ActorMetadata(name="花野旧子").model_dump(mode="json")}
    await repo.save_actor(actor)
    updater = StageNameUpdater(repo, _hot())
    updater._settle_from = AsyncMock(return_value=None)
    await updater._withdraw_rename(actor, _meta(names=["月島新子"], current="月島新子", films=["CAWD-089"]), False)
    assert await _name(repo, actor_id) == "月島新子"


@pytest.mark.asyncio
async def test_q360_a_title_name_of_the_other_gender_is_not_merged_into_the_holder(repo: Repository) -> None:
    """(fork, Q360) 本演员已并进最新艺名那一位之后, 标题里的下一个艺名是男性: 查得出来, 只进待审."""
    actor_id = await _actor(repo, "架空一花", ["OWN-31", "OWN-32"])
    await _actor(repo, "架空二葉", ["NEW-31", "NEW-32"])
    other_id = await _actor(repo, "架空三咲", ["OTH-31", "OTH-32"])
    await _male(repo, other_id)
    meta = _meta(
        names=["架空一花", "架空二葉", "架空三咲"],
        current="架空二葉",
        films=["OWN-31", "OWN-32", "NEW-31", "NEW-32", "OTH-31", "OTH-32"],
    )
    outcome = await StageNameUpdater(repo, _hot()).apply(actor_id, meta)
    assert await _name(repo, other_id) == "架空三咲"
    assert (outcome.merged, outcome.pending) == (1, 1)


@pytest.mark.asyncio
async def test_q273_newest_name_held_by_another_actor_is_not_dropped_silently(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(fork, Q273) 规则定出的现名已是另一位演员的展示名, 又没有 sougouwiki 页可作连接: 不改名, 但要进待审."""
    actor_id = await _actor(repo, "架空旧花", ["OWN-41", "OWN-42"])
    await _actor(repo, "架空新花", ["NEW-41", "NEW-42"])
    updater = StageNameUpdater(repo, _hot())

    async def latest(*_: object) -> CurrentName:
        return CurrentName("架空新花", "单人作品上最新的名字")

    monkeypatch.setattr(updater, "latest_name", latest)
    outcome = await updater.apply(actor_id, ActorMetadata())
    assert await _name(repo, actor_id) == "架空旧花"
    assert (outcome.merged, outcome.pending) == (0, 1)
    rows, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert [sorted(row.names) for row in rows] == [sorted(["架空旧花", "架空新花"])]
