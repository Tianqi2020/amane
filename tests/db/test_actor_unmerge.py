"""(fork) 靠错挂的片并起来的两条官方记录由程序拆回; 撤别名后靠它挂上的片重新认人."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from sqlmodel import col, select

from amane.aggregate.merge_evidence import misfiled, name_keys, separate_official_entries
from amane.config import HotSettings
from amane.crawlers.actor import ActorMetadata
from amane.db.library_version import library_version
from amane.db.models import (
    Actor,
    ActorAlias,
    ActorCorrection,
    ActorFieldReview,
    FacetDedupReview,
    FacetDedupSource,
    FacetDedupStatus,
    FacetKind,
    Metadata,
    MetadataActor,
)
from amane.db.repo_types import FacetGroupDraft, UndoConflictError
from amane.db.repos.actor_unmerge import MergeReversal, MergeStuck
from amane.enums import SiteName
from amane.handlers.actor_avatar import borrowed_image_owner
from amane.handlers.actor_scrape import ActorScrapePayload
from amane.handlers.actor_stage_name import StageNameUpdater
from amane.handlers.nfo_field_sync import nfo_sync_payload
from amane.handlers.rule_targets import ACTOR_TARGETS
from amane.lineage.guard import lineage_write
from tests.handlers.test_actor_identity_recheck import _Crawler, _Factory, _hot, _run

if TYPE_CHECKING:
    from amane.db.repository import Repository

KEEP, GONE = "野野美里", "小野舞"


def _cast(*names: str, pid: str = "") -> dict[str, Any]:
    actors = [{"name": n, **({"source_person_id": pid} if pid else {})} for n in names]
    return {"r18dev:jp": {"actors": actors}}


def _ids(minnano: str, avbase: str, **more: str) -> dict[str, str]:
    return {"minnano": f"https://www.minnano-av.com/actress{minnano}.html", "avbase": avbase, **more}


async def _add(repo: Repository, actor: Actor, films: list[tuple[str, dict[str, Any]]]) -> int:
    async with repo._write_session() as session:
        session.add(actor)
        await session.flush()
        assert actor.id is not None
        for number, raw in films:
            film = Metadata(number=number, actors=[actor.name], raw=raw, release="2019-05-05")
            session.add(film)
            await session.flush()
            assert film.id is not None
            session.add(MetadataActor(metadata_id=film.id, actor_id=actor.id, position=0))
        await session.commit()
        return actor.id


async def _seed(
    repo: Repository, *, wrong: bool = True, extra: list[tuple[str, dict[str, Any]]] | None = None
) -> tuple[int, int, int]:
    """并好的现场: ``GONE`` 名下 3 部其实署 ``KEEP`` 的片 (``wrong=False`` 时署她自己), 合并后又刮进了她的资料页."""
    listed = ["WW-001", "WW-002", "WW-003"]
    wiki = {"name": GONE, "provider_ids": {"fanza": "22", "twitter": "onomai"}}
    keep = Actor(
        name=KEEP,
        birthday="1992-12-14",
        provider_ids=_ids("1", "10"),
        raw={"sougouwiki": {"name": KEEP, "aliases": [KEEP, GONE], "film_numbers": listed}},
    )
    keep_id = await _add(repo, keep, [("KK-001", _cast(KEEP, pid="11"))])
    gone = Actor(
        name=GONE,
        birthday="2000-03-01",
        provider_ids=_ids("2", "20", fanza="22"),
        raw={"wikipedia": wiki},
        field_sources={"overview": "wikipedia"},
        overview="她的简介",
    )
    written = KEEP if wrong else GONE
    films = [(n, _cast(written)) for n in listed] + [("GG-001", _cast(GONE, pid="22")), *(extra or [])]
    gone_id = await _add(repo, gone, films)
    draft = FacetGroupDraft(
        kind=FacetKind.ACTOR,
        names=[KEEP, GONE],
        suggested_canonical=KEEP,
        reason="sougouwiki 标题里的另一个艺名, 两边有足够的独立作品相同",
        source=FacetDedupSource.SOUGOUWIKI,
    )
    merged = await repo.merge_facet_group(
        FacetKind.ACTOR,
        [KEEP, GONE],
        KEEP,
        review=(draft, FacetDedupStatus.AUTO_MERGED),
        archive_actors=True,
    )
    assert merged is not None and merged.review.id is not None
    async with repo._write_session() as session:  # 合并后重新刮削写进来的对方页面
        actor = await session.get(Actor, keep_id)
        assert actor is not None
        actor.raw = {**actor.raw, "wikipedia": {**wiki, "fetched_at": "2026-01-02T00:00:00Z"}}
        actor.provider_ids = {**actor.provider_ids, "fanza": "22", "twitter": "onomai"}
        actor.field_sources = {**actor.field_sources, "overview": "wikipedia"}
        actor.overview = "她的简介"
        session.add(actor)
        await session.commit()
    return keep_id, gone_id, merged.review.id


@pytest.mark.asyncio
async def test_two_official_records_are_never_merged_automatically(repo: Repository) -> None:
    one = await _add(repo, Actor(name=KEEP, provider_ids=_ids("1", "10", fanza="11")), [])
    two = await _add(repo, Actor(name=GONE, provider_ids=_ids("2", "20", fanza="22")), [])
    draft = FacetGroupDraft(kind=FacetKind.ACTOR, names=[KEEP, GONE], reason="查重", source=FacetDedupSource.KEY)
    merged = await repo.merge_facet_group(
        FacetKind.ACTOR, [KEEP, GONE], KEEP, review=(draft, FacetDedupStatus.AUTO_MERGED)
    )
    assert merged is None and await repo.get_actor(two) is not None
    [row], _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert "DMM 女优编号不同" in row.reason
    # 用户手工合并不拦
    assert await repo.merge_facet_group(FacetKind.ACTOR, [KEEP, GONE], KEEP, review=row.id or 0) is not None
    assert await repo.get_actor(two) is None and await repo.get_actor(one) is not None


@pytest.mark.asyncio
async def test_scrape_relinks_films_of_aliases_withdrawn_earlier(repo: Repository) -> None:
    other_id = await _add(repo, Actor(name=KEEP), [])
    holder_id = await _add(repo, Actor(name=GONE), [("WW-001", _cast(KEEP)), ("GG-001", _cast(GONE))])
    async with repo._write_session() as session:
        session.add(
            ActorCorrection(
                batch_id="old",
                actor_id=holder_id,
                kind="alias",
                target=KEEP,
                old_value=KEEP,
                reason="来源站点身份不可信, 别名回撤",
                applied_by="actor_scrape.withdraw",
            )
        )
        await session.commit()
    assert await ACTOR_TARGETS["actor-alias-relink"](repo, [holder_id, other_id]) == {holder_id}
    factory = _Factory({"avbase": _Crawler(None)})
    await _run(repo, factory, _hot(SiteName.AVBASE), ActorScrapePayload(actor_id=holder_id))
    assert await _numbers(repo, other_id) == ["WW-001"]
    assert await _numbers(repo, holder_id) == ["GG-001"]


async def _numbers(repo: Repository, actor_id: int) -> list[str]:
    return sorted(await repo.get_actor_film_numbers(actor_id))


def test_misfiled_and_separate_entries() -> None:
    own, theirs = name_keys([GONE]), name_keys([KEEP])
    assert misfiled(_cast(KEEP), own, theirs)
    assert not misfiled(_cast(KEEP, GONE), own, theirs)
    assert not misfiled({"local_nfo": {"actors": [{"name": KEEP}]}}, own, theirs)  # 旧 NFO 不算
    assert separate_official_entries({"1"}, {"2"}, _ids("1", "10"), _ids("2", "20"))
    assert separate_official_entries({"1"}, {"2"}, _ids("1", "10"), _ids("1", "20")) is None
    assert separate_official_entries({"1"}, {"1"}, _ids("1", "10"), _ids("2", "20")) is None
    assert separate_official_entries(set(), {"2"}, _ids("1", "10"), _ids("2", "20")) is None


@pytest.mark.asyncio
async def test_merge_built_on_misfiled_films_is_reversed(repo: Repository) -> None:
    keep_id, gone_id, review_id = await _seed(repo)
    assert await ACTOR_TARGETS["actor-merge-misfiled"](repo, [keep_id]) == {keep_id}
    [(found, name, why)] = await repo.misfiled_merges(keep_id)
    assert (found, name) == (review_id, GONE)

    done = await repo.reverse_misfiled_merge(review_id, why)
    assert isinstance(done, MergeReversal) and done.restored_id == gone_id
    assert await _numbers(repo, gone_id) == ["GG-001"]
    assert await _numbers(repo, keep_id) == ["KK-001", "WW-001", "WW-002", "WW-003"]
    # 建回的那一位拿到的是留下那一位的图片文件: 别名里还写着对方的名字也判别人的
    restored_actor = await repo.get_actor(gone_id)
    assert restored_actor is not None
    page = ActorMetadata(name=GONE, content_path=f"Content/x/{KEEP}.jpg")
    assert await borrowed_image_owner(repo, restored_actor, page, aliases=[KEEP]) == KEEP
    keep, gone = await repo.get_actor(keep_id), await repo.get_actor(gone_id)
    assert keep is not None and gone is not None
    assert "wikipedia" not in keep.raw and keep.overview is None and keep.birthday == "1992-12-14"
    assert "fanza" not in keep.provider_ids and "twitter" not in keep.provider_ids
    assert "wikipedia" in gone.raw and gone.overview == "她的简介" and gone.provider_ids["fanza"] == "22"
    assert GONE not in await repo.get_actor_aliases(keep_id)

    async with repo._session() as session:
        review = await session.get(FacetDedupReview, review_id)
    assert review is not None and review.status is FacetDedupStatus.UNDONE
    assert review.reason.startswith("程序撤销: ")
    assert frozenset({KEEP, GONE}) in await repo.list_facet_dedup_declined(FacetKind.ACTOR)
    assert [m["site"] for m in await repo.mixed_actor_pages(keep_id)] == ["wikipedia"]
    assert await repo.mixed_actor_pages(gone_id) == []
    assert await repo.misfiled_merges(keep_id) == []
    assert nfo_sync_payload(done.change.renames, done.change.metadata_ids) is not None
    # 两条官方记录: 之后也只进待审
    await repo.record_actor_site_ids([(KEEP, "r18dev", "11")])  # 影片署名给的编号, 生产里由刮削记下
    draft = FacetGroupDraft(kind=FacetKind.ACTOR, names=[KEEP, GONE], reason="查重", source=FacetDedupSource.KEY)
    auto = FacetDedupStatus.AUTO_MERGED
    assert await repo.merge_facet_group(FacetKind.ACTOR, [KEEP, GONE], KEEP, review=(draft, auto)) is None
    assert await repo.get_actor(gone_id) is not None
    check = await StageNameUpdater(repo, HotSettings()).pair_check(keep_id, gone_id)
    assert any("DMM 女优编号不同" in h for h in check.hard)


@pytest.mark.asyncio
async def test_reversal_moves_back_films_whose_cast_changed_after_the_merge(repo: Repository) -> None:
    """合并后重刮过的片名单与合并当时不一样, 撤销改不回; 两个独立来源组署对方的改挂回去, 只有一个的不动."""
    hers = {"name": GONE}
    both = {"javbus": {"actors": [hers]}, "javdb": {"actors": [hers]}}
    keep_id, gone_id, review_id = await _seed(
        repo, extra=[("GG-002", both), ("GG-003", {"javbus": {"actors": [hers]}})]
    )
    async with lineage_write("test"), repo._write_session() as session:
        for film in (await session.exec(select(Metadata).where(col(Metadata.number).in_(["GG-002", "GG-003"])))).all():
            film.actors = [*film.actors, "共演"]
            session.add(film)
        await session.commit()

    assert isinstance(await repo.reverse_misfiled_merge(review_id, "依据"), MergeReversal)

    assert await _numbers(repo, gone_id) == ["GG-001", "GG-002"]
    assert "GG-003" in await _numbers(repo, keep_id)


@pytest.mark.asyncio
async def test_merge_with_real_evidence_stays(repo: Repository) -> None:
    keep_id, _, _ = await _seed(repo, wrong=False)
    assert await repo.misfiled_merges(keep_id) == []


@pytest.mark.asyncio
async def test_scrape_reverses_the_merge(repo: Repository) -> None:
    keep_id, gone_id, _ = await _seed(repo)
    factory = _Factory({"avbase": _Crawler(None)})
    await _run(repo, factory, _hot(SiteName.AVBASE), ActorScrapePayload(actor_id=keep_id))
    assert await repo.get_actor(gone_id) is not None
    assert await _numbers(repo, gone_id) == ["GG-001"]


@pytest.mark.asyncio
async def test_films_under_a_withdrawn_alias_are_relinked(repo: Repository) -> None:
    other_id = await _add(repo, Actor(name=KEEP), [])
    holder_id = await _add(
        repo, Actor(name=GONE), [("WW-001", _cast(KEEP)), ("GG-001", _cast(GONE)), ("UU-001", _cast("无名氏"))]
    )
    async with repo._write_session() as session:
        session.add(ActorAlias(actor_id=holder_id, name="旧名", position=0))
        await session.commit()
    assert [n for _, n, _, _ in await repo.stranded_films(holder_id, [KEEP, "无名氏"])] == ["WW-001"]
    [change] = await repo.relink_films_of_withdrawn_aliases(holder_id, [KEEP, "无名氏"])
    assert len(change.changes) == 1
    assert nfo_sync_payload(change.renames, change.metadata_ids) is not None
    assert await _numbers(repo, other_id) == ["WW-001"]
    assert await _numbers(repo, holder_id) == ["GG-001", "UU-001"]
    async with repo._session() as session:
        film = (await session.exec(select(Metadata).where(col(Metadata.number) == "WW-001"))).one()
    assert film.actors == [KEEP]


async def _unmerge_reviews(repo: Repository) -> list[ActorFieldReview]:
    async with repo._session() as session:
        return list((await session.exec(select(ActorFieldReview))).all())


@pytest.mark.asyncio
async def test_merge_that_cannot_be_undone_is_asked_once(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    keep_id, _, review_id = await _seed(repo)
    calls: list[int] = []

    async def conflict(found: int, **_kwargs: Any) -> None:
        calls.append(found)
        raise UndoConflictError("规则又改过")

    monkeypatch.setattr(repo, "undo_facet_group", conflict)
    factory = _Factory({"avbase": _Crawler(None)})
    for _ in range(2):
        await _run(repo, factory, _hot(SiteName.AVBASE), ActorScrapePayload(actor_id=keep_id))
    assert calls == [review_id]  # 第二次刮不再重试
    [row] = await _unmerge_reviews(repo)
    assert row.actor_id == keep_id and row.field == f"identity:unmerge:{GONE}" and "规则又改过" in row.reason
    assert await repo.misfiled_merges(keep_id) == []
    done = await repo.reverse_misfiled_merge(review_id, "依据")
    assert isinstance(done, MergeStuck) and len(await _unmerge_reviews(repo)) == 1


@pytest.mark.asyncio
async def test_missing_canonical_name_after_undo_is_not_an_assertion_error(repo: Repository) -> None:
    keep_id, gone_id, review_id = await _seed(repo)
    async with repo._write_session() as session:  # 合并时带改名: 撤销后现在的标准名不再存在
        review = await session.get(FacetDedupReview, review_id)
        assert review is not None
        review.affected = {**review.affected, "renamed_from": "旧名"}
        session.add(review)
        await session.commit()
    done = await repo.reverse_misfiled_merge(review_id, "依据")
    assert isinstance(done, MergeStuck) and KEEP in done.reason
    keep = await repo.get_actor(keep_id)
    assert keep is not None and keep.name == KEEP and await repo.get_actor(gone_id) is None  # 整个事务回滚
    [row] = await _unmerge_reviews(repo)
    assert row.actor_id == keep_id and row.field == f"identity:unmerge:{GONE}"


@pytest.mark.asyncio
async def test_reversal_keeps_hand_typed_ids(repo: Repository) -> None:
    keep_id, _, review_id = await _seed(repo)
    async with repo._write_session() as session:
        session.add(
            ActorCorrection(
                batch_id="manual",
                actor_id=keep_id,
                kind="manual_id",
                target="twitter",
                old_value={"value": None},
                new_value={"value": "onomai"},
                reason="用户手工写的外部编号",
                applied_by="manual",
            )
        )
        await session.commit()
    assert isinstance(await repo.reverse_misfiled_merge(review_id, "依据"), MergeReversal)
    keep = await repo.get_actor(keep_id)
    assert keep is not None and keep.provider_ids.get("twitter") == "onomai" and "fanza" not in keep.provider_ids


@pytest.mark.asyncio
async def test_misfiled_merge_film_threshold_is_a_setting(repo: Repository) -> None:
    keep_id, _, _ = await _seed(repo)  # 三部重合作品都是挂错的
    assert await repo.misfiled_merges(keep_id)
    settings = HotSettings().actor_scraping.model_copy(update={"misfiled_merge_min_films": 4})
    repo.set_actor_rules(lambda: settings)
    assert await repo.misfiled_merges(keep_id) == []


@pytest.mark.asyncio
async def test_releasing_a_savepoint_does_not_bump_the_library_version(repo: Repository) -> None:
    async with repo._write_session() as session:
        before = library_version()
        async with session.begin_nested():
            session.add(Metadata(number="SAVE-001"))
        assert library_version() == before  # 释放保存点时还没提交
        await session.commit()
    assert library_version() == before + 1
