"""演员库里同一个人的两条实体 (台账 Q185): 站点 id 核对, 强证据合并 / 弱证据待审, 预演不写库."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from amane.config import FacetDedupConfig, HotSettings
from amane.db import raw_archive
from amane.db.models import (
    Actor,
    ActorCorrection,
    ActorFieldReview,
    ActorFieldReviewKind,
    ActorFieldReviewStatus,
    ActorIdentityRecord,
    FacetDedupSource,
    FacetDedupStatus,
    FacetKind,
    TaskType,
)
from amane.db.performer_flag_models import ActorPerformerFlag
from amane.enums import ActorField
from amane.handlers import ActorDupMergeHandler, ActorDupMergePayload

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.handlers.models import ActorDupMergeResult

pytestmark = pytest.mark.asyncio

_SITE_OF = {
    "minnano": "minnano",
    "javdb": "javdb",
    "theporndb": "theporndb",
    "avbase": "avbase",
    "wikidata": "wikipedia",
}

STRONG = {"minnano": "https://www.minnano-av.com/actress100.html", "avbase": "55"}


async def _actor(
    repo: Repository,
    name: str,
    numbers: list[str],
    *,
    provider_ids: dict[str, str] | None = None,
    birthday: str | None = None,
    aliases: list[str] | None = None,
    raw: dict[str, dict[str, object]] | None = None,
) -> int:
    raw = {site: dict(snapshot) for site, snapshot in (raw or {}).items()}
    for key, value in (provider_ids or {}).items():  # 各站快照里记着自己给的 id 与页面主名 (票按爬虫站分组)
        snapshot = raw.setdefault(_SITE_OF[key], {})
        snapshot.setdefault("name", name)
        snapshot.setdefault("provider_ids", {})[key] = value  # type: ignore[index]
    for number in numbers:
        await repo.upsert_metadata(number, actors=[name])
    [actor] = await repo.get_actors_by_names([name])
    assert actor.id is not None
    await repo.update_actor(
        actor.id,
        provider_ids=provider_ids or {},
        birthday=birthday,
        aliases=aliases or [],
        raw=raw,
    )
    return actor.id


async def _run(repo: Repository, *, dry_run: bool, sync_nfo: bool = False) -> ActorDupMergeResult:
    hot = HotSettings()
    hot.facet_dedup = FacetDedupConfig(sync_nfo=sync_nfo)
    result = await ActorDupMergeHandler(repo, hot).handle(ActorDupMergePayload(dry_run=dry_run))
    assert result.success and result.result is not None
    return result.result


async def _exists(repo: Repository, actor_id: int) -> bool:
    return await repo.get_actor(actor_id) is not None


async def test_strong_evidence_merges_keeps_aliases_moves_films_and_archives(repo: Repository, tmp_path: Path) -> None:
    raw_archive.set_archive_dir(tmp_path / "archive")
    try:
        # 甲: 影片多 -> 主实体; 乙: 影片少 -> 被并入. 两个独立站点组 (minnano、avbase) 一致.
        main = await _actor(
            repo, "测试甲", ["A-1", "A-2"], provider_ids=STRONG, aliases=["甲甲"], birthday="1999-01-01"
        )
        gone = await _actor(
            repo, "测试乙", ["B-1"], provider_ids=STRONG, aliases=["乙乙"], raw={"minnano": {"name": "测试乙"}}
        )
        result = await _run(repo, dry_run=False)
    finally:
        raw_archive.set_archive_dir(None)

    assert (result.strong, result.weak, result.merged_groups, result.merged_actors) == (1, 0, 1, 1)
    assert result.groups[0].outcome == "merged"
    assert result.groups[0].primary.id == main
    assert not await _exists(repo, gone)
    assert set(await repo.get_actor_aliases(main)) == {"甲甲", "测试乙", "乙乙"}  # 双方别名与被并掉的展示名都在
    films = {m.number: m for m in (await repo.list_metadata(limit=10))[0]}
    assert {n: m.actors for n, m in films.items()}["B-1"] == ["测试甲"]  # 影片的出演名单改指主实体
    assert len(await repo.get_actor_film_numbers(main)) == 3  # 关联行迁到主实体
    reviews, _ = await repo.list_facet_dedup_reviews()
    [review] = [r for r in reviews if r.source is FacetDedupSource.SITE_ID]
    assert review.status is FacetDedupStatus.AUTO_MERGED and review.decided_canonical == "测试甲"
    # 被并掉的一方整行存档 (合并前)
    lines = [
        json.loads(line)
        for f in (tmp_path / "archive").glob("raw-snapshots-*.jsonl")
        for line in f.read_text(encoding="utf-8").splitlines()
    ]
    assert any(
        row.get("reason") == raw_archive.REASON_MERGE_DISCARDED
        and row.get("subject") == "测试乙"
        and row.get("site") == "actor_row"
        for row in lines
    )


async def test_tie_on_film_count_picks_smaller_id(repo: Repository) -> None:
    first = await _actor(repo, "先到者", ["T-1"], provider_ids=STRONG)
    second = await _actor(repo, "后到者", ["T-2"], provider_ids=STRONG)
    result = await _run(repo, dry_run=False)
    assert result.groups[0].primary.id == min(first, second)
    assert await _exists(repo, first) and not await _exists(repo, second)


async def test_dry_run_lists_groups_but_writes_nothing(repo: Repository, tmp_path: Path) -> None:
    raw_archive.set_archive_dir(tmp_path / "archive")
    try:
        a = await _actor(repo, "测试甲", ["A-1"], provider_ids=STRONG)
        b = await _actor(repo, "测试乙", ["B-1"], provider_ids=STRONG)
        # 弱证据: 只有一个站点组一致
        c = await _actor(repo, "测试丙", ["C-1"], provider_ids={"minnano": "https://www.minnano-av.com/actress9.html"})
        d = await _actor(repo, "测试丁", ["D-1"], provider_ids={"minnano": "https://www.minnano-av.com/actress9.html"})
        result = await _run(repo, dry_run=True)
    finally:
        raw_archive.set_archive_dir(None)

    assert result.dry_run and (result.strong, result.weak) == (1, 1)
    assert {(g.verdict, g.action) for g in result.groups} == {("strong", "merge"), ("weak", "pending")}
    assert all(g.outcome is None for g in result.groups)
    assert all([await _exists(repo, i) for i in (a, b, c, d)])
    assert (await repo.list_facet_dedup_reviews())[1] == 0  # 没有审核行
    assert not (tmp_path / "archive").exists()  # 没有存档
    assert (await repo.list_tasks(task_types=[TaskType.NFO_FIELD_SYNC], limit=5)) == []


async def test_weak_evidence_goes_to_pending_and_is_not_merged(repo: Repository) -> None:
    c = await _actor(repo, "测试丙", ["C-1"], provider_ids={"minnano": "https://www.minnano-av.com/actress9.html"})
    d = await _actor(repo, "测试丁", ["D-1"], provider_ids={"minnano": "https://www.minnano-av.com/actress9.html"})

    first = await _run(repo, dry_run=False)
    assert first.groups[0].outcome == "pending_added" and first.pending_added == 1
    assert await _exists(repo, c) and await _exists(repo, d)
    reviews, _ = await repo.list_facet_dedup_reviews()
    [review] = reviews
    assert review.status is FacetDedupStatus.PENDING and review.source is FacetDedupSource.SITE_ID
    assert "弱证据" in review.reason and "minnano" in review.reason

    again = await _run(repo, dry_run=False)  # 重跑不重复记
    assert again.groups[0].outcome == "pending_exists" and again.pending_added == 0
    assert (await repo.list_facet_dedup_reviews())[1] == 1


async def test_site_conflict_goes_to_pending(repo: Repository) -> None:
    """756/760 型: minnano、avbase 一致, 但 wikidata 不同 -> 待审, 不合并."""
    ids = {"minnano": "https://www.minnano-av.com/actress5.html", "avbase": "859"}
    a = await _actor(repo, "测试甲", ["A-1"], provider_ids={**ids, "wikidata": "Q1"})
    b = await _actor(repo, "测试乙", ["B-1"], provider_ids={**ids, "wikidata": "Q2"})
    result = await _run(repo, dry_run=False)
    assert (result.strong, result.weak, result.merged_groups) == (0, 1, 0)
    assert "wikidata 不同" in result.groups[0].reasons[0]
    assert await _exists(repo, a) and await _exists(repo, b)


async def test_declined_pair_is_not_proposed_again(repo: Repository) -> None:
    await _actor(repo, "测试丙", ["C-1"], provider_ids={"minnano": "https://www.minnano-av.com/actress9.html"})
    await _actor(repo, "测试丁", ["D-1"], provider_ids={"minnano": "https://www.minnano-av.com/actress9.html"})
    await _run(repo, dry_run=False)
    [review] = (await repo.list_facet_dedup_reviews())[0]
    assert review.id is not None
    await repo.reject_facet_dedup(review.id)
    result = await _run(repo, dry_run=False)
    assert result.declined == 1 and result.groups[0].outcome == "declined" and result.pending_added == 0


async def test_locked_aliases_demote_strong_to_pending(repo: Repository) -> None:
    main = await _actor(repo, "测试甲", ["A-1", "A-2"], provider_ids=STRONG)
    other = await _actor(repo, "测试乙", ["B-1"], provider_ids=STRONG)
    await repo.set_actor_locks(main, [ActorField.ALIASES])
    result = await _run(repo, dry_run=False)
    assert (result.strong, result.weak, result.merged_groups) == (0, 1, 0)
    assert "被锁定的字段 (aliases)" in result.groups[0].reasons[0]
    assert await _exists(repo, other)


async def test_merge_queues_nfo_sync_when_enabled(repo: Repository) -> None:
    await _actor(repo, "测试甲", ["A-1", "A-2"], provider_ids=STRONG)
    await _actor(repo, "测试乙", ["B-1"], provider_ids=STRONG)
    result = await _run(repo, dry_run=False, sync_nfo=True)
    assert result.nfo_sync_tasks == 1
    assert len(await repo.list_tasks(task_types=[TaskType.NFO_FIELD_SYNC], limit=5)) == 1


async def test_pending_rows_survive_actor_facet_dedup(repo: Repository) -> None:
    """分类查重 (演员) 整体重算待审行时, 站点 id 核对的待审行不被清掉."""
    await _actor(repo, "测试丙", ["C-1"], provider_ids={"minnano": "https://www.minnano-av.com/actress9.html"})
    await _actor(repo, "测试丁", ["D-1"], provider_ids={"minnano": "https://www.minnano-av.com/actress9.html"})
    await _run(repo, dry_run=False)
    assert (await repo.list_facet_dedup_reviews())[1] == 1
    await repo.replace_pending_facet_dedup(FacetKind.ACTOR, [])
    assert (await repo.list_facet_dedup_reviews())[1] == 1


async def test_declined_pair_inside_a_three_member_strong_group_demotes_the_whole_group(repo: Repository) -> None:
    """用户驳回过 {甲, 乙}: 强证据的 {甲, 乙, 丙} 整组转待审, 不合并 (驳回的这一对不能被第三者绕回去)."""
    ab = {"minnano": "https://www.minnano-av.com/actress300.html", "avbase": "300"}
    bc = {"javdb": "J300", "theporndb": "T300"}
    a = await _actor(repo, "测试甲", ["A-1", "A-2", "A-3"], provider_ids=ab)
    b = await _actor(repo, "测试乙", ["B-1"], provider_ids={**ab, **bc})
    c = await _actor(repo, "测试丙", ["C-1"], provider_ids=bc)
    async with repo._write_session() as session:
        from amane.db.models import FacetDedupReview

        session.add(
            FacetDedupReview(
                kind=FacetKind.ACTOR,
                names=["测试甲", "测试乙"],
                counts={},
                suggested_canonical="测试甲",
                reason="用户驳回",
                source=FacetDedupSource.SITE_ID,
                status=FacetDedupStatus.REJECTED,
            )
        )
        await session.commit()
    result = await _run(repo, dry_run=False)
    assert (result.strong, result.weak, result.merged_groups, result.pending_added) == (0, 1, 0, 1)
    assert "驳回" in result.groups[0].reasons[0]
    assert all([await _exists(repo, i) for i in (a, b, c)])
    reviews, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert [set(r.names) for r in reviews] == [{"测试甲", "测试乙", "测试丙"}]


async def test_locked_field_on_either_side_or_pinned_name_demotes_to_pending(repo: Repository) -> None:
    main = await _actor(repo, "测试甲", ["A-1", "A-2"], provider_ids=STRONG)
    other = await _actor(repo, "测试乙", ["B-1"], provider_ids=STRONG)
    await repo.set_actor_locks(other, [ActorField.HEIGHT])  # 被并方有锁 (不是别名也算)
    result = await _run(repo, dry_run=True)
    assert (result.strong, result.weak) == (0, 1) and "被锁定的字段 (height)" in result.groups[0].reasons[0]
    await repo.set_actor_locks(other, [])
    assert (await _run(repo, dry_run=True)).strong == 1
    # 展示名是用户亲手改的 (renamed 标记行)
    async with repo._write_session() as session:
        from amane.db.models import FacetDedupReview

        session.add(
            FacetDedupReview(
                kind=FacetKind.ACTOR,
                names=["旧名", "测试乙"],
                counts={},
                suggested_canonical="测试乙",
                reason="用户手动改了展示名",
                source=FacetDedupSource.MANUAL,
                status=FacetDedupStatus.RENAMED,
                decided_canonical="测试乙",
            )
        )
        await session.commit()
    result = await _run(repo, dry_run=True)
    assert (result.strong, result.weak) == (0, 1) and "亲手定" in result.groups[0].reasons[0]
    assert await _exists(repo, main) and await _exists(repo, other)


async def test_undo_restores_both_sides_to_the_state_before_the_merge(repo: Repository, tmp_path: Path) -> None:
    raw_archive.set_archive_dir(tmp_path / "archive")
    try:
        main = await _actor(
            repo,
            "测试甲",
            ["A-1", "A-2"],
            provider_ids={**STRONG, "javdb": "J1"},
            aliases=["甲甲"],
            birthday="1999-01-01",
        )
        gone = await _actor(
            repo,
            "测试乙",
            ["B-1"],
            provider_ids={**STRONG, "theporndb": "T1"},
            aliases=["乙乙"],
            raw={"avbase": {"name": "测试乙", "provider_ids": {"avbase": "55"}, "note": "x"}},
        )
        await repo.update_actor(gone, height=160, bust=85)
        async with repo._write_session() as session:
            session.add(ActorIdentityRecord(actor_id=gone, site="minnano", evidence="confirmed", status="accepted"))
            session.add(
                ActorFieldReview(
                    actor_id=gone,
                    field="source:minnano",
                    kind=ActorFieldReviewKind.SUSPECT,
                    status=ActorFieldReviewStatus.PENDING,
                    candidates={"160": ["a"]},
                )
            )
            session.add(ActorCorrection(batch_id="b1", actor_id=gone, kind="alias", target="乙乙"))
            session.add(ActorPerformerFlag(actor_id=gone, level="mark", categories=["x"], evidence=[{"a": 1}]))
            await session.commit()

        def dump(actor: Actor | None) -> dict[str, object]:
            assert actor is not None
            data = actor.model_dump(mode="json")
            data.pop("updated_at")
            return data

        before_main = dump(await repo.get_actor(main))
        before_gone = dump(await repo.get_actor(gone))
        before_aliases = (set(await repo.get_actor_aliases(main)), set(await repo.get_actor_aliases(gone)))
        result = await _run(repo, dry_run=False)
        assert result.merged_groups == 1 and not await _exists(repo, gone)
        merged_main = dump(await repo.get_actor(main))
        assert merged_main["height"] == 160 and merged_main != before_main  # 被并方的字段填进了主实体
        [review] = [r for r in (await repo.list_facet_dedup_reviews())[0] if r.source is FacetDedupSource.SITE_ID]
        assert review.id is not None
        assert await repo.undo_facet_group(review.id) is not None
    finally:
        raw_archive.set_archive_dir(None)

    assert dump(await repo.get_actor(main)) == before_main  # provider_ids / raw / 填进来的字段都回到合并前
    restored = await repo.get_actor(gone)
    assert dump(restored) == before_gone  # 整行 (含原 id、raw、provider_ids) 建回
    assert (set(await repo.get_actor_aliases(main)), set(await repo.get_actor_aliases(gone))) == before_aliases
    async with repo._session() as session:
        from sqlmodel import select

        for model in (ActorIdentityRecord, ActorFieldReview, ActorCorrection, ActorPerformerFlag):
            rows = (await session.exec(select(model).where(model.actor_id == gone))).all()
            assert len(rows) == 1, model


async def test_undo_leaves_target_fields_changed_after_the_merge(repo: Repository) -> None:
    main = await _actor(repo, "测试甲", ["A-1", "A-2"], provider_ids=STRONG)
    gone = await _actor(repo, "测试乙", ["B-1"], provider_ids=STRONG)
    await repo.update_actor(gone, height=160)
    await _run(repo, dry_run=False)
    await repo.update_actor(main, height=170)  # 合并后用户改过
    [review] = [r for r in (await repo.list_facet_dedup_reviews())[0] if r.source is FacetDedupSource.SITE_ID]
    assert review.id is not None and await repo.undo_facet_group(review.id) is not None
    restored = await repo.get_actor(main)
    assert restored is not None and restored.height == 170
    assert await _exists(repo, gone)


async def test_stale_merge_leaves_no_discarded_archive(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """合并因名字对不上作废 (stale) 时, 不留下「已并掉」的存档."""
    raw_archive.set_archive_dir(tmp_path / "archive")
    try:
        await _actor(repo, "测试甲", ["A-1", "A-2"], provider_ids=STRONG)
        await _actor(repo, "测试乙", ["B-1"], provider_ids=STRONG)

        async def stale(*_a: object, **_k: object) -> None:
            return None

        monkeypatch.setattr(repo, "merge_facet_group", stale)
        result = await _run(repo, dry_run=False)
    finally:
        raw_archive.set_archive_dir(None)
    assert result.stale == 1 and result.groups[0].outcome == "stale"
    assert not (tmp_path / "archive").exists() or not list((tmp_path / "archive").glob("raw-snapshots-*.jsonl"))


async def test_pending_outcome_is_stale_when_names_no_longer_exist(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _actor(repo, "测试丙", ["C-1"], provider_ids={"minnano": "https://www.minnano-av.com/actress9.html"})
    await _actor(repo, "测试丁", ["D-1"], provider_ids={"minnano": "https://www.minnano-av.com/actress9.html"})

    async def vanished(*_a: object, **_k: object) -> list[object]:
        return []

    monkeypatch.setattr(repo, "get_actors_by_names", vanished)

    async def declined(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(repo, "add_pending_facet_dedup", declined)
    result = await _run(repo, dry_run=False)
    assert result.stale == 1 and result.groups[0].outcome == "stale"
