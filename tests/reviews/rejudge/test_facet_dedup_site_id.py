"""演员重复 (站点 id 核对来源) 待审行的离线重审: 同口径的四种去向 (合并 / 记不是同一人 / 撤回 / 仍待审), 全部可在日志页撤销."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.models import Actor, FacetDedupSource, FacetDedupStatus, FacetKind
from amane.db.repo_types import FacetGroupDraft
from amane.db.repos import ActorIdentityDraft
from amane.enums import ActorGender
from amane.reviews.rejudge.protocol import RejudgeKind, RejudgeOutcome

from .helpers import assert_no_forbidden_tasks, outcome_of, preview, run

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio

GFRIENDS = "https://github.com/gfriends/gfriends/blob/master/Content/2-X/%E6%9C%89%E6%9C%AC.jpg"


async def _actor(
    repo: Repository,
    name: str,
    films: int,
    *,
    pages: dict[str, dict[str, object]] | None = None,
    aliases: tuple[str, ...] = (),
    gender: ActorGender = ActorGender.FEMALE,
    source_urls: dict[str, str] | None = None,
    birthday: str | None = None,
) -> int:
    """演员 + 各站页面快照 (``pages``: 站 -> {别名, provider_ids}; 页面主名就是展示名) + 通过的身份核对记录."""
    if films:
        for i in range(films):
            await repo.upsert_metadata(f"{name}-{i}", actors=[name])
    else:
        async with repo._write_session() as session:
            session.add(Actor(name=name))
            await session.commit()
    [actor] = await repo.get_actors_by_names([name])
    assert actor.id is not None
    raw = {site: {"name": name, **page} for site, page in (pages or {}).items()}
    await repo.update_actor(
        actor.id, aliases=list(aliases), raw=raw, gender=gender, source_urls=source_urls or {}, birthday=birthday
    )
    await repo.replace_actor_identity_records(
        actor.id, [ActorIdentityDraft(site, "confirmed", "accepted", 1, 5, "测试", {}, None) for site in raw]
    )
    return actor.id


async def _row(repo: Repository, a: str, b: str) -> int:
    row = await repo.add_pending_facet_dedup(
        FacetGroupDraft(
            kind=FacetKind.ACTOR, names=[a, b], suggested_canonical=a, reason="测试", source=FacetDedupSource.SITE_ID
        )
    )
    assert row is not None and row.id is not None
    return row.id


def _page(aliases: list[str], **ids: str) -> dict[str, object]:
    return {"aliases": aliases, "provider_ids": ids}


async def test_two_site_groups_listing_both_names_merge_automatically_and_can_be_undone(repo: Repository) -> None:
    pages = {"minnano": _page(["测试乙"], minnano="actress1"), "javdb": _page(["测试乙"], javdb="AAAA")}
    b = await _actor(repo, "测试乙", 1)
    a = await _actor(repo, "测试甲", 2, pages=pages, aliases=("测试乙",))
    row = await _row(repo, "测试甲", "测试乙")
    p = await preview(repo, RejudgeKind.FACET_DEDUP)
    assert outcome_of(p, row) is RejudgeOutcome.AUTO
    assert "2 个独立站点组" in p.samples["auto"][0].reason
    result = await run(repo, RejudgeKind.FACET_DEDUP, token=p.token)
    assert result.applied == {"auto": 1}
    review = await repo.get_facet_dedup_review(row)
    assert review is not None and review.status is FacetDedupStatus.AUTO_MERGED
    assert await repo.get_actor(a) is not None and await repo.get_actor(b) is None
    await assert_no_forbidden_tasks(repo)


async def test_one_site_group_listing_both_names_stays_pending(repo: Repository) -> None:
    await _actor(repo, "测试乙", 1)
    await _actor(repo, "测试甲", 2, pages={"minnano": _page(["测试乙"], minnano="actress1")}, aliases=("测试乙",))
    row = await _row(repo, "测试甲", "测试乙")
    p = await preview(repo, RejudgeKind.FACET_DEDUP)
    assert outcome_of(p, row) is RejudgeOutcome.KEEP
    assert "只有 1 个独立站点组页面互列" in p.samples["keep"][0].reason


async def test_gender_difference_blocks_alias_merge(repo: Repository) -> None:
    pages = {"minnano": _page(["测试乙"], minnano="actress1"), "javdb": _page(["测试乙"], javdb="AAAA")}
    await _actor(repo, "测试乙", 1, gender=ActorGender.MALE)
    await _actor(repo, "测试甲", 2, pages=pages, aliases=("测试乙",))
    row = await _row(repo, "测试甲", "测试乙")
    p = await preview(repo, RejudgeKind.FACET_DEDUP)
    assert outcome_of(p, row) is RejudgeOutcome.KEEP
    assert "性别不同" in p.samples["keep"][0].reason


async def test_same_site_id_difference_blocks_alias_merge(repo: Repository) -> None:
    pages = {"minnano": _page(["测试乙"], minnano="actress1"), "javdb": _page(["测试乙"], javdb="AAAA")}
    await _actor(repo, "测试乙", 1, pages={"minnano": _page([], minnano="actress2")})
    await _actor(repo, "测试甲", 2, pages=pages, aliases=("测试乙",))
    row = await _row(repo, "测试甲", "测试乙")
    assert outcome_of(await preview(repo, RejudgeKind.FACET_DEDUP), row) is RejudgeOutcome.KEEP


async def test_a_renamed_page_wins_over_separate_pages_and_birthdays(repo: Repository) -> None:
    """(fork) 两人采信同一页、那一页写明改过名, 又有别的站互列: 别的站各有一页、生日不同都不挡合并, 与分类重名的重审同一结论."""
    renamed = {"name": "测试甲", "current_name": "测试乙", "aliases": ["测试乙"], "provider_ids": {"avbase": "9"}}
    first = {"avbase": renamed, "javdb": _page(["测试乙"], javdb="AA"), "minnano": _page([], minnano="actress1")}
    second = {"avbase": renamed, "minnano": _page([], minnano="actress2")}
    b = await _actor(repo, "测试乙", 1, pages=second, birthday="1976-08-27")
    await _actor(repo, "测试甲", 2, pages=first, birthday="1974-01-21")
    row = await _row(repo, "测试甲", "测试乙")
    p = await preview(repo, RejudgeKind.FACET_DEDUP)
    assert outcome_of(p, row) is RejudgeOutcome.AUTO
    assert "每个艺名各立一页" in p.samples["auto"][0].reason
    await run(repo, RejudgeKind.FACET_DEDUP, token=p.token)
    assert await repo.get_actor(b) is None


async def test_strong_ids_with_one_side_without_films_merge_without_cross_credit(repo: Repository) -> None:
    ids = {"minnano": _page([], minnano="actress100"), "avbase": _page([], avbase="55")}
    await _actor(repo, "测试甲", 2, pages=ids)
    b = await _actor(repo, "测试乙", 0, pages=ids)
    row = await _row(repo, "测试甲", "测试乙")
    p = await preview(repo, RejudgeKind.FACET_DEDUP)
    assert outcome_of(p, row) is RejudgeOutcome.AUTO
    assert "无从佐证" in p.samples["auto"][0].reason
    await run(repo, RejudgeKind.FACET_DEDUP, token=p.token)
    assert await repo.get_actor(b) is None


async def test_strong_ids_with_films_on_both_sides_still_need_the_online_credit_check(repo: Repository) -> None:
    ids = {"minnano": _page([], minnano="actress100"), "avbase": _page([], avbase="55")}
    await _actor(repo, "测试甲", 2, pages=ids)
    await _actor(repo, "测试乙", 1, pages=ids)
    row = await _row(repo, "测试甲", "测试乙")
    p = await preview(repo, RejudgeKind.FACET_DEDUP)
    assert outcome_of(p, row) is RejudgeOutcome.KEEP
    assert "不核交叉署名" in p.samples["keep"][0].reason


async def test_different_ids_in_two_site_groups_are_recorded_as_not_the_same_person_and_can_be_undone(
    repo: Repository,
) -> None:
    await _actor(
        repo,
        "测试乙",
        1,
        pages={"minnano": _page([], minnano="actress2"), "javdb": _page([], javdb="BBBB")},
        source_urls={"gfriends": GFRIENDS},
    )
    await _actor(
        repo,
        "测试甲",
        2,
        pages={"minnano": _page([], minnano="actress1"), "javdb": _page([], javdb="AAAA")},
        source_urls={"gfriends": GFRIENDS},
    )
    row = await _row(repo, "测试甲", "测试乙")
    p = await preview(repo, RejudgeKind.FACET_DEDUP)
    assert outcome_of(p, row) is RejudgeOutcome.AUTO
    assert "明确不是同一人" in p.samples["auto"][0].reason
    result = await run(repo, RejudgeKind.FACET_DEDUP, token=p.token)
    assert result.applied == {"auto": 1}
    review = await repo.get_facet_dedup_review(row)
    assert review is not None and review.status is FacetDedupStatus.REJECTED
    assert frozenset({"测试甲", "测试乙"}) in await repo.list_facet_dedup_declined(FacetKind.ACTOR)  # 以后不再提
    assert (
        await repo.get_actors_by_names(["测试甲", "测试乙"])
        and len(await repo.get_actors_by_names(["测试甲", "测试乙"])) == 2
    )
    [entry] = (await repo.list_rejudge_log(kind="facet_dedup"))[0]
    assert entry.id is not None
    await repo.undo_rejudge_columns(entry.id)
    review = await repo.get_facet_dedup_review(row)
    assert review is not None and review.status is FacetDedupStatus.PENDING


async def test_one_site_group_with_different_id_is_not_decided(repo: Repository) -> None:
    await _actor(
        repo, "测试乙", 1, pages={"minnano": _page([], minnano="actress2")}, source_urls={"gfriends": GFRIENDS}
    )
    await _actor(
        repo, "测试甲", 2, pages={"minnano": _page([], minnano="actress1")}, source_urls={"gfriends": GFRIENDS}
    )
    row = await _row(repo, "测试甲", "测试乙")
    assert outcome_of(await preview(repo, RejudgeKind.FACET_DEDUP), row) is RejudgeOutcome.KEEP


async def test_only_the_same_avatar_file_is_not_evidence_and_is_withdrawn(repo: Repository) -> None:
    urls = {"gfriends": GFRIENDS}
    await _actor(repo, "测试甲", 2, source_urls=urls)
    await _actor(repo, "测试乙", 1, source_urls=dict(urls))
    row = await _row(repo, "测试甲", "测试乙")
    p = await preview(repo, RejudgeKind.FACET_DEDUP)
    assert outcome_of(p, row) is RejudgeOutcome.WITHDRAW
    assert "gfriends" in p.samples["withdraw"][0].reason
    await run(repo, RejudgeKind.FACET_DEDUP, token=p.token)
    review = await repo.get_facet_dedup_review(row)
    assert review is not None and review.status is FacetDedupStatus.WITHDRAWN
    assert frozenset({"测试甲", "测试乙"}) not in await repo.list_facet_dedup_declined(
        FacetKind.ACTOR
    )  # 撤回不等于「不是同一人」


async def test_names_listed_together_block_the_different_people_verdict(repo: Repository) -> None:
    """一方的库里别名列着对方的展示名 (资料站把两个名字放在一起): 即使两个站点组 id 都不同也不自动判不同人."""
    await _actor(
        repo,
        "测试乙",
        1,
        pages={"minnano": _page([], minnano="actress2"), "javdb": _page([], javdb="BBBB")},
        source_urls={"gfriends": GFRIENDS},
    )
    await _actor(
        repo,
        "测试甲",
        2,
        pages={"minnano": _page([], minnano="actress1"), "javdb": _page([], javdb="AAAA")},
        aliases=("测试乙",),
    )
    row = await _row(repo, "测试甲", "测试乙")
    assert outcome_of(await preview(repo, RejudgeKind.FACET_DEDUP), row) is RejudgeOutcome.KEEP


async def test_one_actor_in_two_merges_needs_the_other_two_to_agree_as_well(repo: Repository) -> None:
    """甲/乙、甲/丙各自判强, 但乙丙生日不同 (合并后会变成同一人): 两条都转保留, 理由写明."""
    pages = {
        "minnano": _page(["测试乙", "测试丙"], minnano="actress1"),
        "javdb": _page(["测试乙", "测试丙"], javdb="AAAA"),
    }
    await _actor(repo, "测试乙", 1, birthday="1990-01-01")
    await _actor(repo, "测试丙", 1, birthday="1991-02-02")
    await _actor(repo, "测试甲", 3, pages=pages, aliases=("测试乙", "测试丙"))
    first = await _row(repo, "测试甲", "测试乙")
    second = await _row(repo, "测试甲", "测试丙")
    p = await preview(repo, RejudgeKind.FACET_DEDUP)
    assert outcome_of(p, first) is RejudgeOutcome.KEEP and outcome_of(p, second) is RejudgeOutcome.KEEP
    assert "同一个演员出现在多个要合并的组里" in p.samples["keep"][0].reason


async def test_one_actor_in_two_merges_without_conflict_merges_both(repo: Repository) -> None:
    pages = {
        "minnano": _page(["测试乙", "测试丙"], minnano="actress1"),
        "javdb": _page(["测试乙", "测试丙"], javdb="AAAA"),
    }
    await _actor(repo, "测试乙", 1)
    await _actor(repo, "测试丙", 1)
    await _actor(repo, "测试甲", 3, pages=pages, aliases=("测试乙", "测试丙"))
    first = await _row(repo, "测试甲", "测试乙")
    second = await _row(repo, "测试甲", "测试丙")
    p = await preview(repo, RejudgeKind.FACET_DEDUP)
    assert outcome_of(p, first) is RejudgeOutcome.AUTO and outcome_of(p, second) is RejudgeOutcome.AUTO
