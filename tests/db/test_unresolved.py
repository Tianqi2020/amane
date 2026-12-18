"""落盘前确认的未决项汇总: 各类都能查出, 演员 / 片商类挡挂这个实体的全部影片, 已解决的不再出现."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from sqlmodel import col, select

from amane.db.models import (
    Actor,
    ActorFieldReviewKind,
    ActorFieldReviewStatus,
    CostarRecord,
    CostarStatus,
    FacetDedupReview,
    FacetDedupSource,
    FacetDedupStatus,
    FacetKind,
    ImageReviewKind,
    MediaFileStatus,
    NfoFieldReview,
    NfoReviewStatus,
    UnmaskRecord,
    UnresolvedKind,
)
from amane.db.repos import ActorFieldAlreadyResolved, ActorFieldReviewDraft, ImageFinding
from amane.enums import MetadataField

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio


async def _film(repo: Repository, number: str, **fields) -> int:
    meta = await repo.upsert_metadata(number=number, **fields)
    assert meta.id is not None
    return meta.id


async def _scraped(repo: Repository) -> None:
    """所有演员都当作刮削过 (记了演员刮削时间), 免得 ``actor_unscraped`` 干扰别的类别的断言."""
    async with repo._write_session() as session:
        for actor in (await session.exec(select(Actor))).all():
            actor.last_scraped_at = datetime.now(UTC)
            session.add(actor)
        await session.commit()


async def _kinds(repo: Repository, *ids: int) -> dict[int, set[UnresolvedKind]]:
    found = await repo.unresolved_items(ids)
    return {i: {item.kind for item in items} for i, items in found.items()}


async def _facet_review(repo: Repository, kind: FacetKind, names: list[str], **kw) -> int:
    async with repo._write_session() as session:
        row = FacetDedupReview(
            kind=kind,
            names=names,
            counts={},
            reason="r",
            suggested_canonical=kw.get("canonical"),
            source=kw.get("source", FacetDedupSource.LLM),
            status=kw.get("status", FacetDedupStatus.PENDING),
        )
        session.add(row)
        await session.commit()
        assert row.id is not None
        return row.id


async def test_clean_film_has_no_items(repo: Repository) -> None:
    a = await _film(repo, "AAA-001", actors=["甲"], studio="S1")
    await _scraped(repo)
    assert await repo.unresolved_items([a]) == {}
    summary = await repo.unresolved_summary()
    assert (summary.blocked_films, summary.by_kind) == (0, {})


async def test_nfo_field_pending_and_resolved(repo: Repository) -> None:
    a = await _film(repo, "AAA-001")
    await repo.replace_nfo_reviews(
        a,
        [
            NfoFieldReview(
                metadata_id=0,
                field=MetadataField.TITLE,
                status=NfoReviewStatus.PENDING,
                nfo_value="a",
                online_value="b",
            ),
            NfoFieldReview(
                metadata_id=0, field=MetadataField.PLOT, status=NfoReviewStatus.MANUAL, nfo_value="a", online_value="b"
            ),
        ],
    )
    items = (await repo.unresolved_items([a]))[a]
    assert [(i.kind, i.subject) for i in items] == [(UnresolvedKind.NFO_FIELD, "title")]
    assert items[0].tab == "nfo" and items[0].ref_id is not None


async def test_unmask_costar_image(repo: Repository) -> None:
    a = await _film(repo, "AAA-001")
    b = await _film(repo, "AAA-002")
    async with repo._write_session() as session:
        session.add(UnmaskRecord(metadata_id=a, field=MetadataField.TITLE, original="痴●", restored="痴●", pending=1))
        session.add(UnmaskRecord(metadata_id=b, field=MetadataField.TITLE, original="x", restored="x", pending=0))
        session.add(CostarRecord(metadata_id=a, name="乙", status=CostarStatus.PENDING))
        session.add(CostarRecord(metadata_id=b, name="乙", status=CostarStatus.REVOKED))
        await session.commit()
    await repo.replace_image_reviews(
        b,
        [ImageFinding(ImageReviewKind.LOW_RESOLUTION, "低清", [{"url": "u", "role": "primary"}])],
        checked=[ImageReviewKind.LOW_RESOLUTION],
    )
    found = await _kinds(repo, a, b)
    assert found == {a: {UnresolvedKind.UNMASK, UnresolvedKind.COSTAR}, b: {UnresolvedKind.IMAGE}}


async def test_actor_level_items_block_every_film_of_the_actor(repo: Repository) -> None:
    a = await _film(repo, "AAA-001", actors=["甲"])
    b = await _film(repo, "AAA-002", actors=["甲", "乙"])
    c = await _film(repo, "AAA-003", actors=["乙"])
    await _scraped(repo)
    async with repo._session() as session:
        actor_id = (await session.exec(select(Actor.id).where(col(Actor.name) == "甲"))).one()
    assert actor_id is not None
    await repo.replace_actor_field_reviews(
        actor_id,
        [ActorFieldReviewDraft("birthday", ActorFieldReviewKind.CONFLICT, {"1990-01-01": ["a"]}, None, "分歧")],
    )
    assert await _kinds(repo, a, b, c) == {a: {UnresolvedKind.ACTOR_FIELD}, b: {UnresolvedKind.ACTOR_FIELD}}
    review = (await repo.list_actor_field_reviews(status=ActorFieldReviewStatus.PENDING))[0]
    assert review.id is not None
    assert await repo.resolve_actor_field_review(review.id) is not None
    assert await _kinds(repo, a, b, c) == {}


async def test_facet_dedup_actor_and_studio_and_site_id(repo: Repository) -> None:
    a = await _film(repo, "AAA-001", actors=["甲"], studio="片商一")
    b = await _film(repo, "AAA-002", actors=["甲甲"], studio="片商 一")
    c = await _film(repo, "AAA-003", actors=["丙"], studio="其他")
    await _scraped(repo)
    await _facet_review(repo, FacetKind.ACTOR, ["甲", "甲甲"])
    await _facet_review(repo, FacetKind.STUDIO, ["片商一", "片商 一"])
    await _facet_review(repo, FacetKind.ACTOR, ["丙", "丁"], source=FacetDedupSource.SITE_ID)
    # 不挡: 已驳回
    await _facet_review(repo, FacetKind.ACTOR, ["其他人", "另一人"], status=FacetDedupStatus.REJECTED)
    assert await _kinds(repo, a, b, c) == {
        a: {UnresolvedKind.FACET_DEDUP},
        b: {UnresolvedKind.FACET_DEDUP},
        c: {UnresolvedKind.ACTOR_DUP},
    }
    blocked = await repo.blocked_metadata_by_kind()
    assert blocked[UnresolvedKind.FACET_DEDUP] == {a, b} and blocked[UnresolvedKind.ACTOR_DUP] == {c}


async def test_pending_group_that_would_change_no_film_does_not_block(repo: Repository) -> None:
    """待审组有建议名、其余写法都没有影片挂着: 并进建议名不会改动任何一部片, 不挡落盘; 其余写法有片的, 或没有建议名的照旧挡."""
    a = await _film(repo, "AAA-001", publisher="パコパコ団とゆかいな仲間たち")
    b = await _film(repo, "AAA-002", studio="Bermuda")
    c = await _film(repo, "AAA-003", studio="Mousouzoku")
    d = await _film(repo, "AAA-004", studio="Mousozoku")
    await _scraped(repo)
    brand = "パコパコ団とゆかいな仲間たち"
    await _facet_review(
        repo, FacetKind.PUBLISHER, [brand, f"{brand}/妄想族"], canonical=brand, source=FacetDedupSource.RULE
    )  # 复合名 0 片
    await _facet_review(repo, FacetKind.STUDIO, ["Bermuda", "Bermuda/Mousouzoku"])  # 没有建议名: 照旧挡
    await _facet_review(repo, FacetKind.STUDIO, ["Mousouzoku", "Mousozoku"], canonical="Mousouzoku")  # 另一边有片: 挡
    # 大模型给的组 (用户可能选没有影片的那一边当标准名, 已落盘的片会被改名): 照旧挡
    e = await _film(repo, "AAA-005", studio="Hero")
    await _scraped(repo)
    await _facet_review(repo, FacetKind.STUDIO, ["Hero", "Hero/Zero"], canonical="Hero")
    assert await _kinds(repo, a, b, c, d, e) == {
        b: {UnresolvedKind.FACET_DEDUP},
        c: {UnresolvedKind.FACET_DEDUP},
        d: {UnresolvedKind.FACET_DEDUP},
        e: {UnresolvedKind.FACET_DEDUP},
    }
    assert (await repo.blocked_metadata_by_kind())[UnresolvedKind.FACET_DEDUP] == {b, c, d, e}


async def test_llm_undecided_series_group_is_listed_but_does_not_block(repo: Repository) -> None:
    """问过大模型没有结论的系列组 (来源 llm_undecided): 审核页照常显示 (待审行还在), 不挡落盘; 同样的规则组 (没送 / 送出失败) 照旧挡."""
    a = await _film(repo, "AAA-001", series="系列甲")
    b = await _film(repo, "AAA-002", series="系列甲新")
    c = await _film(repo, "AAA-003", series="系列乙")
    d = await _film(repo, "AAA-004", series="系列乙新")
    await _scraped(repo)
    await _facet_review(repo, FacetKind.SERIES, ["系列甲", "系列甲新"], source=FacetDedupSource.LLM_UNDECIDED)
    await _facet_review(repo, FacetKind.SERIES, ["系列乙", "系列乙新"], source=FacetDedupSource.RULE)

    blocked = (await repo.blocked_metadata_by_kind()).get(UnresolvedKind.FACET_DEDUP, set())
    assert a not in blocked and b not in blocked and {c, d} <= blocked
    rows, total = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert total == 2 and {r.source for r in rows} == {FacetDedupSource.LLM_UNDECIDED, FacetDedupSource.RULE}


async def test_kinds_filter_and_summary_counts(repo: Repository) -> None:
    a = await _film(repo, "AAA-001", actors=["甲"], studio="片商一")
    b = await _film(repo, "AAA-002")
    c = await _film(repo, "AAA-003")
    await _scraped(repo)
    for number, meta_id in (("AAA-001", a), ("AAA-002", b), ("AAA-003", c)):
        await repo.create_media_file(
            await _lib(repo, number),
            path=f"/x/{number}.mp4",
            number=number,
            status=MediaFileStatus.SCRAPED,
            metadata_id=meta_id,
        )
    await _facet_review(repo, FacetKind.STUDIO, ["片商一", "片商 一"])  # 默认路径模板用片商: 会挡
    await repo.replace_nfo_reviews(
        a,
        [
            NfoFieldReview(
                metadata_id=0,
                field=MetadataField.TITLE,
                status=NfoReviewStatus.PENDING,
                nfo_value="a",
                online_value="b",
            )
        ],
    )
    assert {i.kind for i in (await repo.unresolved_items([a], {UnresolvedKind.NFO_FIELD}))[a]} == {
        UnresolvedKind.NFO_FIELD
    }
    assert await repo.unresolved_items([a], set()) == {}
    summary = await repo.unresolved_summary()
    assert summary.blocked_films == 1 and summary.ready_films == 2  # 有文件且还没整理过、没有未决项的: b、c
    assert summary.by_kind == {UnresolvedKind.NFO_FIELD: 1, UnresolvedKind.FACET_DEDUP: 1}
    assert (await repo.unresolved_summary({UnresolvedKind.COSTAR})).blocked_films == 0
    page, total = await repo.page_unresolved_metadata(None, offset=0, limit=10)
    assert (total, [row[1] for row in page]) == (1, ["AAA-001"])


async def _lib(repo: Repository, tag: str) -> int:
    lib = await repo.create_library(name=f"lib-{tag}", path=f"/lib-{tag}", write_nfo=False, copy_resources=[])
    assert lib.id is not None
    return lib.id


def test_config_literal_matches_enum_and_default_gates_everything() -> None:
    import typing

    from amane.config import NfoConfig
    from amane.config.manager import UnresolvedGateKind

    assert set(typing.get_args(UnresolvedGateKind.__value__)) == {k.value for k in UnresolvedKind}
    assert NfoConfig().gate_disabled_kinds == []  # 默认一类都不关: 以后新增的类别默认就挡


async def test_tag_dedup_blocks_by_default(repo: Repository) -> None:
    a = await _film(repo, "AAA-001", tags=["剧情", "劇情"])
    b = await _film(repo, "AAA-002", tags=["其他"])
    await _facet_review(repo, FacetKind.TAG, ["剧情", "劇情"])
    assert await _kinds(repo, a, b) == {a: {UnresolvedKind.TAG_DEDUP}}
    assert (await repo.blocked_metadata_by_kind({UnresolvedKind.TAG_DEDUP}))[UnresolvedKind.TAG_DEDUP] == {a}


async def test_single_name_series_hint_does_not_block(repo: Repository) -> None:
    a = await _film(repo, "AAA-001", series="B")
    b = await _film(repo, "AAA-002", series="系列一")
    await _scraped(repo)
    await _facet_review(repo, FacetKind.SERIES, ["B"], source=FacetDedupSource.RULE)
    await _facet_review(repo, FacetKind.SERIES, ["系列一", "系列壹"], source=FacetDedupSource.RULE)
    assert await _kinds(repo, a, b) == {b: {UnresolvedKind.FACET_DEDUP}}


async def test_other_facets_resolve_to_films(repo: Repository) -> None:
    a = await _film(repo, "AAA-001", publisher="发行一", series="系列一", directors=["导演甲"])
    b = await _film(repo, "AAA-002", publisher="发行二")
    await _facet_review(repo, FacetKind.PUBLISHER, ["发行一", "发行 一"])
    await _facet_review(repo, FacetKind.SERIES, ["系列一", "系列 一"])
    await _facet_review(repo, FacetKind.DIRECTOR, ["导演甲", "导演乙"])
    found = await repo.unresolved_items([a, b])
    assert {i.kind for i in found[a]} == {UnresolvedKind.FACET_DEDUP} and len(found[a]) == 3
    assert b not in found
    assert {"发行商写法查重待审: 发行一 / 发行 一"} <= {i.detail for i in found[a]}


async def test_actor_unscraped_and_unverified_are_separate_kinds(repo: Repository) -> None:
    a = await _film(repo, "AAA-001", actors=["甲"])
    b = await _film(repo, "AAA-002", actors=["乙"])
    async with repo._write_session() as session:
        actor = (await session.exec(select(Actor).where(col(Actor.name) == "乙"))).one()
        actor.last_scraped_at = datetime.now(UTC)
        session.add(actor)
        await session.commit()
        actor_id = actor.id
    assert await _kinds(repo, a, b) == {a: {UnresolvedKind.ACTOR_UNSCRAPED}}
    # 没有刮削时间就是没刮削过
    async with repo._write_session() as session:
        actor = (await session.exec(select(Actor).where(col(Actor.name) == "甲"))).one()
        actor.last_scraped_at = None
        session.add(actor)
        await session.commit()
    assert await _kinds(repo, a) == {a: {UnresolvedKind.ACTOR_UNSCRAPED}}
    assert actor_id is not None
    await repo.replace_actor_field_reviews(
        actor_id, [ActorFieldReviewDraft("birthday", ActorFieldReviewKind.UNVERIFIED, {"1990-01-01": ["a"]}, None, "")]
    )
    assert await _kinds(repo, b) == {b: {UnresolvedKind.ACTOR_UNVERIFIED}}
    blocked = await repo.blocked_metadata_by_kind()
    assert blocked[UnresolvedKind.ACTOR_UNVERIFIED] == {b} and blocked[UnresolvedKind.ACTOR_UNSCRAPED] == {a}
    assert UnresolvedKind.ACTOR_FIELD not in blocked


async def test_actor_field_fingerprint_reopens_only_when_candidates_change(repo: Repository) -> None:
    a = await _film(repo, "AAA-001", actors=["甲"])
    await _scraped(repo)
    async with repo._session() as session:
        actor_id = (await session.exec(select(Actor.id).where(col(Actor.name) == "甲"))).one()
    assert actor_id is not None

    def draft(values: dict[str, list[str]]) -> list[ActorFieldReviewDraft]:
        return [ActorFieldReviewDraft("birthday", ActorFieldReviewKind.CONFLICT, values, "1990-01-01", "分歧")]

    await repo.replace_actor_field_reviews(actor_id, draft({"1990-01-01": ["a"], "1991-01-01": ["b"]}))
    review = (await repo.list_actor_field_reviews(status=ActorFieldReviewStatus.PENDING))[0]
    assert review.id is not None
    items = (await repo.unresolved_items([a]))[a]
    assert "1991-01-01" in items[0].detail and "库里现值: 1990-01-01" in items[0].detail
    done = await repo.resolve_actor_field_review(review.id)
    assert done is not None and done.resolution == "kept" and done.resolved_at is not None
    with pytest.raises(ActorFieldAlreadyResolved):
        await repo.resolve_actor_field_review(review.id)
    # 候选没变: 重刮不重开
    await repo.replace_actor_field_reviews(actor_id, draft({"1991-01-01": ["b"], "1990-01-01": ["a"]}))
    assert await _kinds(repo, a) == {}
    # 候选变了: 重开
    await repo.replace_actor_field_reviews(actor_id, draft({"1990-01-01": ["a"], "1992-02-02": ["c"]}))
    assert await _kinds(repo, a) == {a: {UnresolvedKind.ACTOR_FIELD}}


async def test_superseded_unmask_does_not_block(repo: Repository) -> None:
    from datetime import UTC, datetime

    a = await _film(repo, "AAA-001")
    async with repo._write_session() as session:
        session.add(
            UnmaskRecord(
                metadata_id=a,
                field=MetadataField.TITLE,
                original="痴●",
                restored="痴●",
                pending=1,
                superseded_at=datetime.now(UTC),
            )
        )
        await session.commit()
    assert await repo.unresolved_items([a]) == {}
    assert UnresolvedKind.UNMASK not in await repo.blocked_metadata_by_kind()


async def test_name_only_duplicates_do_not_block_when_the_path_template_lacks_that_facet(repo: Repository) -> None:
    """路径模板里只有片商 / 系列: 演员、标签、导演重名合并只改 NFO, 不挡落盘; 片商重名挡. 模板加上演员占位符后演员重名也挡."""
    lib = await repo.create_library(
        name="lib-t",
        path="/lib-t",
        write_nfo=False,
        copy_resources=[],
        video_template="{studio}/{series}/{number}.{ext}",
    )
    a = await _film(repo, "AAA-001", actors=["甲"], tags=["剧情", "劇情"], studio="片商一", directors=["导演甲"])
    b = await _film(repo, "AAA-002", actors=["甲甲"], studio="片商 一")
    await _scraped(repo)
    await _facet_review(repo, FacetKind.ACTOR, ["甲", "甲甲"])
    await _facet_review(repo, FacetKind.TAG, ["剧情", "劇情"])
    await _facet_review(repo, FacetKind.DIRECTOR, ["导演甲", "导演乙"])
    await _facet_review(repo, FacetKind.STUDIO, ["片商一", "片商 一"])
    assert await _kinds(repo, a, b) == {a: {UnresolvedKind.FACET_DEDUP}, b: {UnresolvedKind.FACET_DEDUP}}
    found = await repo.unresolved_items([a])
    assert [i.detail for i in found[a]] == ["片商写法查重待审: 片商一 / 片商 一"]

    await repo.update_library(lib.id or 0, video_template="{actor}/{studio}/{number}.{ext}")
    assert (await _kinds(repo, a, b))[b] == {UnresolvedKind.FACET_DEDUP}
    assert len((await repo.unresolved_items([a]))[a]) == 2  # 片商 + 演员
