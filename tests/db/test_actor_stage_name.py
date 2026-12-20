"""演员最新艺名的库层: 查同名演员、取影片番号、切换展示名并记审核行、追加待审行."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from sqlmodel import select

from amane.db.models import Actor, FacetDedupSource, FacetDedupStatus, FacetKind
from amane.db.repo_types import FacetGroupDraft
from amane.enums import ActorGender

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio


def _draft(names: list[str], *, source: FacetDedupSource = FacetDedupSource.SOUGOUWIKI) -> FacetGroupDraft:
    return FacetGroupDraft(kind=FacetKind.ACTOR, names=names, suggested_canonical=names[-1], reason="r", source=source)


async def _actor_id(repo: Repository, name: str) -> int:
    [actor] = await repo.get_actors_by_names([name])
    assert actor.id is not None
    return actor.id


async def test_film_numbers_of_actor(repo: Repository) -> None:
    await repo.upsert_metadata("ACT-2", actors=["甲"])
    await repo.upsert_metadata("ACT-1", actors=["甲", "乙"])
    assert await repo.get_actor_film_numbers(await _actor_id(repo, "甲")) == ["ACT-1", "ACT-2"]
    assert await repo.get_actor_film_numbers(await _actor_id(repo, "乙")) == ["ACT-1"]
    assert await repo.get_actor_film_numbers(9999) == []


async def test_solo_film_numbers_skip_films_shared_with_given_actors(repo: Repository) -> None:
    await repo.upsert_metadata("ACT-1", actors=["甲", "乙"])
    await repo.upsert_metadata("ACT-2", actors=["乙"])
    await repo.upsert_metadata("ACT-3", actors=["乙", "丙"])
    a = await _actor_id(repo, "甲")
    b = await _actor_id(repo, "乙")
    c = await _actor_id(repo, "丙")

    assert await repo.get_actor_solo_film_numbers(b, []) == ["ACT-1", "ACT-2", "ACT-3"]
    assert await repo.get_actor_solo_film_numbers(b, [a]) == ["ACT-2", "ACT-3"]
    assert await repo.get_actor_solo_film_numbers(b, [a, c]) == ["ACT-2"]
    assert await repo.get_actor_solo_film_numbers(b, [b]) == ["ACT-1", "ACT-2", "ACT-3"]
    assert await repo.get_actor_solo_film_numbers(9999, [a]) == []


async def test_find_actors_like_name(repo: Repository) -> None:
    await repo.upsert_metadata("ACT-1", actors=["河北彩花"])
    await repo.upsert_metadata("ACT-2", actors=["三上 悠亜"])
    await repo.upsert_metadata("ACT-3", actors=["Aika"])
    await repo.upsert_metadata("ACT-4", actors=["別人"])
    holder = await _actor_id(repo, "別人")
    await repo.add_actor_alias(holder, "河北彩伽")
    kawakita = await _actor_id(repo, "河北彩花")

    async def found(name: str, *, exclude: int | None = None) -> list[str]:
        return [actor.name for actor in await repo.find_actors_like_name(name, exclude_id=exclude)]

    assert await found("河北彩花") == ["河北彩花"]
    assert await found("河北彩花", exclude=kawakita) == []
    # 别名命中给出别名所属的演员.
    assert await found("河北彩伽") == ["別人"]
    # 展示名只差空白: 比对键相等.
    assert await found("三上悠亜") == ["三上 悠亜"]
    # 纯拉丁字母不按比对键找 (AIKA 与 Aika 不自动认成同一人), 精确相同仍命中.
    assert await found("AIKA") == []
    assert await found("Aika") == ["Aika"]
    assert await found("") == []
    assert await found("没有这个人") == []


async def test_rename_actor_with_review_rewrites_films_and_can_be_undone(repo: Repository) -> None:
    await repo.upsert_metadata("ACT-1", actors=["河北彩伽", "共演者"])
    await repo.upsert_metadata("ACT-2", actors=["河北彩伽"])
    actor_id = await _actor_id(repo, "河北彩伽")
    await repo.add_actor_alias(actor_id, "河北彩花")

    result = await repo.rename_actor_with_review(actor_id, "河北彩花", _draft(["河北彩伽", "河北彩花"]))

    assert result is not None
    review = result.review
    assert (review.kind, review.source, review.status) == (
        FacetKind.ACTOR,
        FacetDedupSource.SOUGOUWIKI,
        FacetDedupStatus.AUTO_MERGED,
    )
    assert (review.names, review.decided_canonical, review.counts) == (
        ["河北彩伽", "河北彩花"],
        "河北彩花",
        {"河北彩伽": 2, "河北彩花": 2},
    )
    assert [(r.old, r.new) for r in result.change.renames] == [("河北彩伽", "河北彩花")]
    assert len(result.change.metadata_ids) == 2
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.name == "河北彩花"
    assert await repo.get_actor_aliases(actor_id) == ["河北彩伽"]
    meta = await repo.get_metadata_by_number("ACT-1")
    assert meta is not None and meta.actors == ["河北彩花", "共演者"]

    assert review.id is not None
    undone = await repo.undo_facet_group(review.id)

    assert undone is not None and undone.skipped == 0
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.name == "河北彩伽"
    # 新名挂回别名: 回到改名前 (新名是别名行) 的状态.
    assert await repo.get_actor_aliases(actor_id) == ["河北彩花"]
    meta = await repo.get_metadata_by_number("ACT-1")
    assert meta is not None and meta.actors == ["河北彩伽", "共演者"]


@pytest.mark.parametrize(
    ("case", "target"),
    [
        ("名字没变", "甲"),
        ("新名已是另一个演员的展示名", "乙"),
    ],
)
async def test_rename_actor_with_review_refuses(repo: Repository, case: str, target: str) -> None:
    await repo.upsert_metadata("ACT-1", actors=["甲", "乙"])
    actor_id = await _actor_id(repo, "甲")
    assert await repo.rename_actor_with_review(actor_id, target, _draft(["甲", target])) is None, case
    assert await repo.rename_actor_with_review(9999, "丙", _draft(["甲", "丙"])) is None
    assert (await repo.list_facet_dedup_reviews())[1] == 0
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.name == "甲"


async def test_rename_withdraws_pending_rows_of_the_old_name_and_keeps_them(repo: Repository) -> None:
    """改名后涉及旧名的逐条待审行记撤回 (留着能追查, 不算用户判过不同), 不涉及旧名的、别的来源的照旧待审."""
    await repo.upsert_metadata("ACT-1", actors=["甲", "乙"])
    await repo.upsert_metadata("ACT-2", actors=["丙", "丁"])
    old = await repo.add_pending_facet_dedup(_draft(["乙", "甲"], source=FacetDedupSource.SITE_ID))
    other = await repo.add_pending_facet_dedup(_draft(["丙", "丁"], source=FacetDedupSource.SITE_ID))
    assert old is not None and other is not None

    assert await repo.rename_actor_with_review(await _actor_id(repo, "甲"), "甲新", _draft(["甲", "甲新"])) is not None

    rows = {row.id: row for row in (await repo.list_facet_dedup_reviews())[0]}
    assert rows[old.id].status == FacetDedupStatus.WITHDRAWN
    assert rows[old.id].decided_at is not None
    assert rows[old.id].reason.startswith("改名 / 合并 / 撤销后作废: 涉及的名字「甲」已不存在 | ")
    assert rows[other.id].status == FacetDedupStatus.PENDING
    assert frozenset(["乙", "甲"]) not in await repo.list_facet_dedup_declined(FacetKind.ACTOR)


async def test_undoing_a_rename_withdraws_pending_rows_of_the_undone_name(repo: Repository) -> None:
    """撤销改名后新名不存在了: 涉及它的逐条待审记撤回, 免得和撤销后按原名重新提出的同组待审重复; 别的待审照旧."""
    await repo.upsert_metadata("ACT-1", actors=["甲", "乙"])
    await repo.upsert_metadata("ACT-2", actors=["丙", "丁"])
    renamed = await repo.rename_actor_with_review(await _actor_id(repo, "甲"), "甲（乙）", _draft(["甲", "甲（乙）"]))
    assert renamed is not None and renamed.review.id is not None
    stale = await repo.add_pending_facet_dedup(_draft(["丙", "甲（乙）"], source=FacetDedupSource.SITE_ID))
    other = await repo.add_pending_facet_dedup(_draft(["丙", "丁"], source=FacetDedupSource.SITE_ID))
    assert stale is not None and other is not None

    await repo.undo_facet_group(renamed.review.id)

    rows = {row.id: row for row in (await repo.list_facet_dedup_reviews())[0]}
    assert rows[stale.id].status == FacetDedupStatus.WITHDRAWN and "「甲（乙）」已不存在" in rows[stale.id].reason
    assert rows[other.id].status == FacetDedupStatus.PENDING
    assert rows[renamed.review.id].status == FacetDedupStatus.UNDONE


@pytest.mark.parametrize(
    "source",
    [FacetDedupSource.SITE_ID, FacetDedupSource.KEY, FacetDedupSource.LLM],
)
async def test_withdraw_stale_pending_covers_every_source(repo: Repository, source: FacetDedupSource) -> None:
    await repo.upsert_metadata("ACT-1", actors=["甲", "乙", "丙"])
    stale = await repo.add_pending_facet_dedup(_draft(["甲", "乙"], source=source))
    live = await repo.add_pending_facet_dedup(_draft(["乙", "丙"], source=source))
    assert stale is not None and live is not None
    await repo.rename_actor_with_review(
        await _actor_id(repo, "甲"), "甲新", _draft(["甲", "甲新"], source=FacetDedupSource.RULE)
    )

    assert await repo.withdraw_stale_pending_facet_dedup(FacetKind.ACTOR) == (
        0 if source is FacetDedupSource.SITE_ID else 1
    )
    rows = {row.id: row for row in (await repo.list_facet_dedup_reviews())[0]}
    assert rows[stale.id].status == FacetDedupStatus.WITHDRAWN  # SITE_ID 那条改名时已撤回
    assert rows[live.id].status == FacetDedupStatus.PENDING
    assert await repo.withdraw_stale_pending_facet_dedup(FacetKind.ACTOR) == 0


async def test_manual_actor_rename_leaves_a_pin_marker(repo: Repository) -> None:
    await repo.upsert_metadata("ACT-1", actors=["甲", "乙"])
    actor_id = await _actor_id(repo, "甲")

    assert not await repo.facet_name_pinned(FacetKind.ACTOR, "甲")
    change = await repo.rename_facet_change(FacetKind.ACTOR, actor_id, "甲新")

    assert [(r.old, r.new) for r in change.renames] == [("甲", "甲新")]
    assert await repo.facet_name_pinned(FacetKind.ACTOR, "甲新")
    assert not await repo.facet_name_pinned(FacetKind.ACTOR, "甲")
    assert not await repo.facet_name_pinned(FacetKind.ACTOR, "乙")
    [row] = (await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.RENAMED]))[0]
    assert (row.source, row.names, row.decided_canonical) == (FacetDedupSource.MANUAL, ["甲", "甲新"], "甲新")
    # 名字没变不留标记.
    await repo.rename_facet_change(FacetKind.ACTOR, actor_id, "甲新")
    assert (await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.RENAMED]))[1] == 1
    # 自动改名 (sougouwiki) 不算用户定的.
    await repo.rename_actor_with_review(actor_id, "甲新2", _draft(["甲新", "甲新2"]))
    assert not await repo.facet_name_pinned(FacetKind.ACTOR, "甲新2")


async def test_add_pending_dedupes_and_respects_decisions(repo: Repository) -> None:
    await repo.upsert_metadata("ACT-1", actors=["甲", "乙"])
    await repo.upsert_metadata("ACT-2", actors=["乙"])

    first = await repo.add_pending_facet_dedup(_draft(["甲", "乙"]))
    assert first is not None
    assert (first.status, first.counts, first.source) == (
        FacetDedupStatus.PENDING,
        {"甲": 1, "乙": 2},
        FacetDedupSource.SOUGOUWIKI,
    )
    # 同一组名字 (不论顺序) 已有待审行.
    assert await repo.add_pending_facet_dedup(_draft(["乙", "甲"])) is None
    # 名字对不上现状.
    assert await repo.add_pending_facet_dedup(_draft(["甲", "不存在"])) is None
    assert first.id is not None
    await repo.reject_facet_dedup(first.id)
    # 判过不是同一个的组不再提出.
    assert await repo.add_pending_facet_dedup(_draft(["甲", "乙"])) is None
    assert [r.status for r in (await repo.list_facet_dedup_reviews())[0]] == [FacetDedupStatus.REJECTED]


async def test_replace_pending_keeps_sougouwiki_rows(repo: Repository) -> None:
    await repo.upsert_metadata("ACT-1", actors=["甲", "乙", "丙", "丁"])
    kept = await repo.add_pending_facet_dedup(_draft(["甲", "乙"]))
    assert kept is not None
    await repo.replace_pending_facet_dedup(
        FacetKind.ACTOR, [(_draft(["丙", "丁"], source=FacetDedupSource.KEY), {"丙": 1, "丁": 1})]
    )
    await repo.replace_pending_facet_dedup(FacetKind.ACTOR, [])
    rows, total = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert total == 1 and rows[0].id == kept.id


async def test_replace_pending_drops_stale_and_duplicate_sougouwiki_rows(repo: Repository) -> None:
    await repo.upsert_metadata("ACT-1", actors=["甲", "乙", "丙", "丁", "戊"])
    stale = await repo.add_pending_facet_dedup(_draft(["甲", "乙"]))
    same_group = await repo.add_pending_facet_dedup(_draft(["丙", "丁"]))
    kept = await repo.add_pending_facet_dedup(_draft(["丁", "戊"]))
    assert stale is not None and same_group is not None and kept is not None
    # 甲换了展示名: 那一行对不上现存的展示名了.
    await repo.rename_actor_with_review(await _actor_id(repo, "甲"), "甲新", _draft(["甲", "甲新"]))
    # 查重这次又算出了 [丁, 丙] (来源不同): 同一组名字只留这一条.
    fresh = _draft(["丁", "丙"], source=FacetDedupSource.KEY)
    await repo.replace_pending_facet_dedup(FacetKind.ACTOR, [(fresh, {"丁": 1, "丙": 1})])

    rows, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert sorted((tuple(r.names), r.source) for r in rows) == sorted(
        [(("丁", "丙"), FacetDedupSource.KEY), (("丁", "戊"), FacetDedupSource.SOUGOUWIKI)]
    )


async def test_stale_sougouwiki_row_is_dropped_when_a_name_no_longer_exists(repo: Repository) -> None:
    await repo.upsert_metadata("ACT-1", actors=["甲", "乙"])
    row = await repo.add_pending_facet_dedup(_draft(["甲", "乙"]))
    assert row is not None
    async with repo._write_session() as session:
        actor = (await session.exec(select(Actor).where(Actor.name == "乙"))).one()
        actor.name = "乙改"
        session.add(actor)
        await session.commit()

    await repo.replace_pending_facet_dedup(FacetKind.ACTOR, [])

    assert (await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING]))[1] == 0


async def test_rename_and_merge_void_pending_sougouwiki_rows_with_the_old_names(repo: Repository) -> None:
    await repo.upsert_metadata("ACT-1", actors=["甲", "乙", "丙", "丁", "戊", "己"])
    await repo.upsert_metadata("ACT-2", actors=["丙", "丁"])
    for names in (["甲", "乙"], ["丙", "戊"], ["丁", "己"], ["乙", "己"]):
        assert await repo.add_pending_facet_dedup(_draft(names)) is not None

    # 甲改名: 涉及甲的待审行作废.
    await repo.rename_actor_with_review(await _actor_id(repo, "甲"), "甲新", _draft(["甲", "甲新"]))
    names_after_rename = sorted(
        tuple(r.names) for r in (await repo.list_facet_dedup_reviews())[0] if r.status is FacetDedupStatus.PENDING
    )
    assert names_after_rename == [("丁", "己"), ("丙", "戊"), ("乙", "己")]

    # 丁并入丙: 涉及丁的待审行作废, 丙那一行 (丙仍在) 保留.
    merged = await repo.merge_facet_group(
        FacetKind.ACTOR, ["丙", "丁"], "丙", review=(_draft(["丙", "丁"]), FacetDedupStatus.AUTO_MERGED)
    )
    assert merged is not None
    rows, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert sorted(tuple(r.names) for r in rows) == [("丙", "戊"), ("乙", "己")]


async def test_merging_a_pending_sougouwiki_row_keeps_that_row(repo: Repository) -> None:
    await repo.upsert_metadata("ACT-1", actors=["甲", "乙"])
    row = await repo.add_pending_facet_dedup(_draft(["甲", "乙"]))
    assert row is not None and row.id is not None

    merged = await repo.merge_facet_group(FacetKind.ACTOR, ["甲", "乙"], "甲", review=row.id)

    assert merged is not None
    assert (await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.MERGED]))[1] == 1


async def test_actors_for_name_check_filters_by_gender_films_and_snapshot_age(repo: Repository) -> None:
    now = datetime(2026, 12, 8, tzinfo=UTC)
    fresh = (now - timedelta(days=3)).isoformat()
    old = (now - timedelta(days=45)).isoformat()
    spec: dict[str, tuple[ActorGender, dict[str, object]]] = {
        "无快照": (ActorGender.FEMALE, {}),
        "性别未知": (ActorGender.UNKNOWN, {}),
        "男优": (ActorGender.MALE, {}),
        "新快照": (ActorGender.FEMALE, {"sougouwiki": {"fetched_at": fresh}}),
        "旧快照": (ActorGender.FEMALE, {"sougouwiki": {"fetched_at": old}}),
        "快照没有时间": (ActorGender.FEMALE, {"sougouwiki": {"name": "x"}}),
        "快照时间写坏": (ActorGender.FEMALE, {"sougouwiki": {"fetched_at": "昨天"}}),
        "别站快照不算": (ActorGender.FEMALE, {"minnano": {"fetched_at": fresh}}),
        "无时区的新快照": (ActorGender.FEMALE, {"sougouwiki": {"fetched_at": "2026-12-05T00:00:00"}}),
    }
    for index, name in enumerate([*spec, "没有影片"]):
        if name != "没有影片":
            await repo.upsert_metadata(f"CHK-{index}", actors=[name])
    async with repo._write_session() as session:
        session.add(Actor(name="没有影片", gender=ActorGender.FEMALE))
        await session.commit()
    for name, (gender, raw) in spec.items():
        [actor] = await repo.get_actors_by_names([name])
        assert actor.id is not None
        actor.gender = gender
        actor.raw = raw
        await repo.save_actor(actor)

    ids = await repo.list_actors_for_name_check(stale_before=now - timedelta(days=30), site="sougouwiki")

    names = await repo.get_actor_names(ids)
    assert [names[i] for i in ids] == ["无快照", "性别未知", "旧快照", "快照没有时间", "快照时间写坏", "别站快照不算"]
