"""(fork, 审查第 5 轮) 合并 / 撤销合并 / 再合并、删除与清空演员时, 用户还原过的值、手填编号与认定可信的站跟到哪里."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from sqlmodel import col, select

from amane.crawlers.actor import ActorMetadata
from amane.db.actor_trust_models import ActorTrustedSite
from amane.db.models import Actor, ActorCorrection, FacetDedupStatus, FacetKind
from amane.db.repo_types import FacetDedupSource, FacetGroupDraft, WriteMode
from amane.db.repos import ActorCorrectionDraft
from amane.enums import ActorGender, SiteName
from amane.handlers.models import ActorScrapePayload
from tests.handlers.test_actor_identity_recheck import _actor, _Factory, _hot, _run

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

KEEP, GONE, THIRD = "甲野はなこ", "乙野みく", "丙野うめ"


async def _pair(repo: Repository) -> tuple[int, int]:
    """同一人的两条档案, 都有同一个 minnano 页, 页上把第三人的展示名列成别名 (核对不过, 会撤)."""
    ids = [await _actor(repo, n, f"RT-{i}01", gender=ActorGender.FEMALE) for i, n in enumerate((KEEP, GONE, THIRD))]
    for actor_id, name in zip(ids[:2], (KEEP, GONE), strict=True):
        actor = await repo.get_actor(actor_id)
        assert actor is not None
        actor.raw = {"minnano": ActorMetadata(name=name, aliases=[THIRD]).model_dump(mode="json")}
        await repo.save_actor(actor, aliases=[THIRD] if name == GONE else [])
    return ids[0], ids[1]


async def _recompute(repo: Repository, actor_id: int) -> None:
    await _run(repo, _Factory({}), _hot(SiteName.MINNANO), ActorScrapePayload(actor_id=actor_id, offline=True))


async def _merge(repo: Repository, *, archive: bool) -> int:
    draft = FacetGroupDraft(kind=FacetKind.ACTOR, names=[KEEP, GONE], reason="同一人", source=FacetDedupSource.SITE_ID)
    merged = await repo.merge_facet_group(
        FacetKind.ACTOR, [KEEP, GONE], KEEP, review=(draft, FacetDedupStatus.AUTO_MERGED), archive_actors=archive
    )
    assert merged is not None and merged.review.id is not None
    return merged.review.id


async def _id_of(repo: Repository, name: str) -> int:
    [actor] = await repo.get_actors_by_names([name])
    assert actor.id is not None
    return actor.id


async def _rows(repo: Repository, model: type[Any], actor_id: int) -> int:
    async with repo._session() as session:
        return len((await session.exec(select(model).where(col(model.actor_id) == actor_id))).all())


@pytest.mark.parametrize("archive", [True, False], ids=["archived", "not-archived"])
async def test_restored_alias_follows_merge_undo_and_merge_again(fk_repo: Repository, archive: bool) -> None:
    repo = fk_repo
    keep, gone = await _pair(repo)
    await _recompute(repo, gone)
    assert THIRD not in await repo.get_actor_aliases(gone)
    async with repo._session() as session:
        [batch] = (await session.exec(select(ActorCorrection.batch_id))).all()
    assert (await repo.revert_actor_corrections(batch)).done == 1

    review = await _merge(repo, archive=archive)
    assert await _rows(repo, ActorCorrection, keep) == 1
    await _recompute(repo, keep)
    assert THIRD in await repo.get_actor_aliases(keep)

    assert await repo.undo_facet_group(review) is not None
    gone = await _id_of(repo, GONE)
    assert (await repo.restored_actor_values(gone)).aliases == {THIRD}
    assert (await repo.restored_actor_values(keep)).aliases == set()  # 留下的那位不多出保护
    assert await _rows(repo, ActorCorrection, gone) == 1
    await _recompute(repo, gone)
    assert THIRD in await repo.get_actor_aliases(gone)

    # 用户改主意又合并一次 (撤销过的一对只有用户能再合)
    await _merge(repo, archive=archive)
    assert (await repo.restored_actor_values(keep)).aliases == {THIRD}
    assert await _rows(repo, ActorCorrection, keep) == 1
    await _recompute(repo, keep)
    assert THIRD in await repo.get_actor_aliases(keep)


@pytest.mark.parametrize("archive", [True, False], ids=["archived", "not-archived"])
async def test_both_sides_with_the_same_restored_alias(fk_repo: Repository, archive: bool) -> None:
    """两边各还原过同一个别名: 合并后一样受保护, 撤销后各剩自己的那条."""
    keep, gone = await _pair(fk_repo)
    for actor_id in (keep, gone):
        if actor_id == keep:
            await fk_repo.add_actor_alias(keep, THIRD)
        draft = ActorCorrectionDraft(
            kind="alias", actor_id=actor_id, target=THIRD, new_value=None, reason="", evidence={"sites": ["minnano"]}
        )
        assert (await fk_repo.apply_actor_corrections(f"b{actor_id}", [draft], applied_by="x")).done == 1
        assert (await fk_repo.revert_actor_corrections(f"b{actor_id}")).done == 1
    review = await _merge(fk_repo, archive=archive)
    assert await _rows(fk_repo, ActorCorrection, keep) == 2
    assert (await fk_repo.restored_actor_values(keep)).aliases == {THIRD}
    await fk_repo.undo_facet_group(review)
    for actor_id in (keep, await _id_of(fk_repo, GONE)):
        assert await _rows(fk_repo, ActorCorrection, actor_id) == 1
        assert (await fk_repo.restored_actor_values(actor_id)).aliases == {THIRD}


@pytest.mark.parametrize("newer", [KEEP, GONE])
@pytest.mark.parametrize("archive", [True, False], ids=["archived", "not-archived"])
async def test_manual_id_on_both_sides_the_newer_one_counts(fk_repo: Repository, newer: str, archive: bool) -> None:
    keep, gone = await _pair(fk_repo)
    values = {KEEP: (keep, "111"), GONE: (gone, "222")}
    for actor_id, value in (values[GONE if newer == KEEP else KEEP], values[newer]):
        await fk_repo.update_actor(actor_id, mode=WriteMode.MANUAL, provider_ids={"tmdb": value})
    review = await _merge(fk_repo, archive=archive)
    for _ in range(2):
        merged = await fk_repo.get_actor(keep)
        assert merged is not None and merged.provider_ids == {"tmdb": values[newer][1]}
        assert (await fk_repo.restored_actor_values(keep)).manual_ids == {"tmdb": values[newer][1]}
        await _recompute(fk_repo, keep)
    await fk_repo.undo_facet_group(review)
    gone = await _id_of(fk_repo, GONE)
    assert (await fk_repo.restored_actor_values(keep)).manual_ids == {"tmdb": "111"}
    assert (await fk_repo.restored_actor_values(gone)).manual_ids == {"tmdb": "222"}
    # 再合并: 建回来的行号变了, 仍按写的时刻认新旧
    await _merge(fk_repo, archive=archive)
    assert (await fk_repo.restored_actor_values(keep)).manual_ids == {"tmdb": values[newer][1]}


async def test_id_the_source_had_removed_does_not_unprotect_the_target(fk_repo: Repository) -> None:
    keep, gone = await _pair(fk_repo)
    await fk_repo.update_actor(keep, mode=WriteMode.MANUAL, provider_ids={"tmdb": "111"})
    await fk_repo.update_actor(gone, mode=WriteMode.MANUAL, provider_ids={"tmdb": "222"})
    await fk_repo.update_actor(gone, mode=WriteMode.MANUAL, provider_ids={})
    await _merge(fk_repo, archive=False)
    assert (await fk_repo.restored_actor_values(keep)).manual_ids == {"tmdb": "111"}


@pytest.mark.parametrize("archive", [True, False], ids=["archived", "not-archived"])
@pytest.mark.parametrize("both", [True, False], ids=["both-trust", "only-source"])
async def test_trusted_sites_follow_merge_and_undo(fk_repo: Repository, archive: bool, both: bool) -> None:
    keep, gone = await _pair(fk_repo)
    await fk_repo.trust_actor_site(gone, "minnano", note="核对过")
    if both:
        await fk_repo.trust_actor_site(keep, "minnano", note="自己的")
    for _ in range(2):
        review = await _merge(fk_repo, archive=archive)
        assert await fk_repo.trusted_actor_sites(keep) == {"minnano"}
        await fk_repo.undo_facet_group(review)
        gone = await _id_of(fk_repo, GONE)
        assert await fk_repo.trusted_actor_sites(gone) == {"minnano"}
        assert await fk_repo.trusted_actor_sites(keep) == ({"minnano"} if both else set())
    async with fk_repo._session() as session:
        notes = {r.actor_id: r.note for r in (await session.exec(select(ActorTrustedSite))).all()}
    assert notes == {gone: "核对过", **({keep: "自己的"} if both else {})}


async def test_undo_two_merges_in_a_row(fk_repo: Repository) -> None:
    """乙并进甲、甲再并进丁, 倒着撤销: 保护一步步还回去."""
    _keep, gone = await _pair(fk_repo)
    last = await _actor(fk_repo, "丁野ゆき", "RT-901", gender=ActorGender.FEMALE)
    await fk_repo.update_actor(gone, mode=WriteMode.MANUAL, provider_ids={"tmdb": "222"})
    first = await _merge(fk_repo, archive=True)
    draft = FacetGroupDraft(kind=FacetKind.ACTOR, names=[KEEP, "丁野ゆき"], source=FacetDedupSource.SITE_ID)
    second = await fk_repo.merge_facet_group(
        FacetKind.ACTOR, draft.names, "丁野ゆき", review=(draft, FacetDedupStatus.AUTO_MERGED), archive_actors=True
    )
    assert second is not None and second.review.id is not None
    assert (await fk_repo.restored_actor_values(last)).manual_ids == {"tmdb": "222"}
    await fk_repo.undo_facet_group(second.review.id)
    assert (await fk_repo.restored_actor_values(last)).manual_ids == {}
    assert (await fk_repo.restored_actor_values(await _id_of(fk_repo, KEEP))).manual_ids == {"tmdb": "222"}
    await fk_repo.undo_facet_group(first)
    assert (await fk_repo.restored_actor_values(await _id_of(fk_repo, KEEP))).manual_ids == {}
    assert (await fk_repo.restored_actor_values(await _id_of(fk_repo, GONE))).manual_ids == {"tmdb": "222"}


async def test_records_go_with_the_actor_when_deleted_and_stay_when_films_move(fk_repo: Repository) -> None:
    """影片改挂到别人 (弱名署名重判) 不动她的记录; 清空档案去掉手填编号的记录、留下还原过的与可信站; 删除演员时一起删."""
    keep, gone = await _pair(fk_repo)
    await fk_repo.trust_actor_site(gone, "minnano")
    await fk_repo.update_actor(gone, mode=WriteMode.MANUAL, provider_ids={"tmdb": "222"})
    async with fk_repo._write_session() as session:
        at = datetime.now(UTC) - timedelta(days=1)
        session.add(
            ActorCorrection(batch_id="b", actor_id=gone, kind="alias", target=THIRD, old_value=THIRD, reverted_at=at)
        )
        await session.commit()
    await fk_repo.upsert_metadata(number="RT-101", actors=[KEEP], release="2020-01-01")
    assert await fk_repo.get_actor(gone) is not None
    assert (await _rows(fk_repo, ActorCorrection, gone), await _rows(fk_repo, ActorTrustedSite, gone)) == (2, 1)
    await fk_repo.clear_actor_person(gone)
    left = await fk_repo.restored_actor_values(gone)
    assert (left.manual_ids, left.aliases) == ({}, {THIRD})
    assert await fk_repo.trusted_actor_sites(gone) == {"minnano"}
    await fk_repo.batch_delete_facets(FacetKind.ACTOR, [gone])
    assert await fk_repo.get_actor(gone) is None
    assert (await _rows(fk_repo, ActorCorrection, gone), await _rows(fk_repo, ActorTrustedSite, gone)) == (0, 0)
    assert await fk_repo.get_actor(keep) is not None


async def test_manual_id_wins_over_the_page(repo: Repository) -> None:
    """手填 222、采用的页面给 111: 重算多少遍都是 222; 用户删掉手填值后才用页面的."""
    me = await _actor(repo, KEEP, "RT-001", gender=ActorGender.FEMALE)
    actor = await repo.get_actor(me)
    assert actor is not None
    page = ActorMetadata(name=KEEP, film_numbers=["RT-001"], provider_ids={"minnano": "111"})
    actor.raw = {"minnano": page.model_dump(mode="json")}
    await repo.save_actor(actor)
    await repo.update_actor(me, mode=WriteMode.MANUAL, provider_ids={"minnano": "222"})

    async def current() -> dict[str, str]:
        found: Actor | None = await repo.get_actor(me)
        assert found is not None
        return found.provider_ids

    for _ in range(2):
        await _recompute(repo, me)
        assert await current() == {"minnano": "222"}
    await repo.update_actor(me, mode=WriteMode.MANUAL, provider_ids={})
    await _recompute(repo, me)
    assert await current() == {"minnano": "111"}


async def test_value_restored_only_by_trust_is_withdrawn_after_untrust(repo: Repository) -> None:
    _, me = await _pair(repo)
    await _recompute(repo, me)
    assert THIRD not in await repo.get_actor_aliases(me)
    for _ in range(2):  # 反复认定 / 取消都一样
        await repo.trust_actor_site(me, "minnano")
        assert (await repo.revert_site_withdrawals(me, "minnano")).done == 1
        await _recompute(repo, me)
        assert THIRD in await repo.get_actor_aliases(me)
        await repo.untrust_actor_site(me, "minnano")
        await _recompute(repo, me)
        assert THIRD not in await repo.get_actor_aliases(me)
