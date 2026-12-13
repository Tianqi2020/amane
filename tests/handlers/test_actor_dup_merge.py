"""演员库里同一个人的两条实体 (台账 Q185): 站点 id 核对, 强证据合并 / 弱证据待审, 预演不写库."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from amane.config import FacetDedupConfig, HotSettings
from amane.db import raw_archive
from amane.db.models import FacetDedupSource, FacetDedupStatus, FacetKind, TaskType
from amane.enums import ActorField
from amane.handlers import ActorDupMergeHandler, ActorDupMergePayload

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.handlers.models import ActorDupMergeResult

pytestmark = pytest.mark.asyncio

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
    for number in numbers:
        await repo.upsert_metadata(number, actors=[name])
    [actor] = await repo.get_actors_by_names([name])
    assert actor.id is not None
    await repo.update_actor(
        actor.id,
        provider_ids=provider_ids or {},
        birthday=birthday,
        aliases=aliases or [],
        raw=raw or {},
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
        main = await _actor(repo, "甲", ["A-1", "A-2"], provider_ids=STRONG, aliases=["甲甲"], birthday="1999-01-01")
        gone = await _actor(repo, "乙", ["B-1"], provider_ids=STRONG, aliases=["乙乙"], raw={"minnano": {"name": "乙"}})
        result = await _run(repo, dry_run=False)
    finally:
        raw_archive.set_archive_dir(None)

    assert (result.strong, result.weak, result.merged_groups, result.merged_actors) == (1, 0, 1, 1)
    assert result.groups[0].outcome == "merged"
    assert result.groups[0].primary.id == main
    assert not await _exists(repo, gone)
    assert set(await repo.get_actor_aliases(main)) == {"甲甲", "乙", "乙乙"}  # 双方别名与被并掉的展示名都在
    films = {m.number: m for m in (await repo.list_metadata(limit=10))[0]}
    assert {n: m.actors for n, m in films.items()}["B-1"] == ["甲"]  # 影片的出演名单改指主实体
    assert len(await repo.get_actor_film_numbers(main)) == 3  # 关联行迁到主实体
    reviews, _ = await repo.list_facet_dedup_reviews()
    [review] = [r for r in reviews if r.source is FacetDedupSource.SITE_ID]
    assert review.status is FacetDedupStatus.AUTO_MERGED and review.decided_canonical == "甲"
    # 被并掉的一方整行存档 (合并前)
    lines = [
        json.loads(line)
        for f in (tmp_path / "archive").glob("raw-snapshots-*.jsonl")
        for line in f.read_text(encoding="utf-8").splitlines()
    ]
    assert any(
        row.get("reason") == raw_archive.REASON_MERGE_DISCARDED
        and row.get("subject") == "乙"
        and row.get("site") == "actor_row"
        for row in lines
    )


async def test_tie_on_film_count_picks_smaller_id(repo: Repository) -> None:
    first = await _actor(repo, "先", ["T-1"], provider_ids=STRONG)
    second = await _actor(repo, "后", ["T-2"], provider_ids=STRONG)
    result = await _run(repo, dry_run=False)
    assert result.groups[0].primary.id == min(first, second)
    assert await _exists(repo, first) and not await _exists(repo, second)


async def test_dry_run_lists_groups_but_writes_nothing(repo: Repository, tmp_path: Path) -> None:
    raw_archive.set_archive_dir(tmp_path / "archive")
    try:
        a = await _actor(repo, "甲", ["A-1"], provider_ids=STRONG)
        b = await _actor(repo, "乙", ["B-1"], provider_ids=STRONG)
        # 弱证据: 只有一个站点组一致
        c = await _actor(repo, "丙", ["C-1"], provider_ids={"minnano": "https://www.minnano-av.com/actress9.html"})
        d = await _actor(repo, "丁", ["D-1"], provider_ids={"minnano": "https://www.minnano-av.com/actress9.html"})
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
    c = await _actor(repo, "丙", ["C-1"], provider_ids={"minnano": "https://www.minnano-av.com/actress9.html"})
    d = await _actor(repo, "丁", ["D-1"], provider_ids={"minnano": "https://www.minnano-av.com/actress9.html"})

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
    a = await _actor(repo, "甲", ["A-1"], provider_ids={**ids, "wikidata": "Q1"})
    b = await _actor(repo, "乙", ["B-1"], provider_ids={**ids, "wikidata": "Q2"})
    result = await _run(repo, dry_run=False)
    assert (result.strong, result.weak, result.merged_groups) == (0, 1, 0)
    assert "wikidata 不同" in result.groups[0].reasons[0]
    assert await _exists(repo, a) and await _exists(repo, b)


async def test_declined_pair_is_not_proposed_again(repo: Repository) -> None:
    await _actor(repo, "丙", ["C-1"], provider_ids={"minnano": "https://www.minnano-av.com/actress9.html"})
    await _actor(repo, "丁", ["D-1"], provider_ids={"minnano": "https://www.minnano-av.com/actress9.html"})
    await _run(repo, dry_run=False)
    [review] = (await repo.list_facet_dedup_reviews())[0]
    assert review.id is not None
    await repo.reject_facet_dedup(review.id)
    result = await _run(repo, dry_run=False)
    assert result.declined == 1 and result.groups[0].outcome == "declined" and result.pending_added == 0


async def test_locked_aliases_demote_strong_to_pending(repo: Repository) -> None:
    main = await _actor(repo, "甲", ["A-1", "A-2"], provider_ids=STRONG)
    other = await _actor(repo, "乙", ["B-1"], provider_ids=STRONG)
    await repo.set_actor_locks(main, [ActorField.ALIASES])
    result = await _run(repo, dry_run=False)
    assert (result.strong, result.weak, result.merged_groups) == (0, 1, 0)
    assert "别名已锁" in result.groups[0].reasons[0]
    assert await _exists(repo, other)


async def test_merge_queues_nfo_sync_when_enabled(repo: Repository) -> None:
    await _actor(repo, "甲", ["A-1", "A-2"], provider_ids=STRONG)
    await _actor(repo, "乙", ["B-1"], provider_ids=STRONG)
    result = await _run(repo, dry_run=False, sync_nfo=True)
    assert result.nfo_sync_tasks == 1
    assert len(await repo.list_tasks(task_types=[TaskType.NFO_FIELD_SYNC], limit=5)) == 1


async def test_pending_rows_survive_actor_facet_dedup(repo: Repository) -> None:
    """分类查重 (演员) 整体重算待审行时, 站点 id 核对的待审行不被清掉."""
    await _actor(repo, "丙", ["C-1"], provider_ids={"minnano": "https://www.minnano-av.com/actress9.html"})
    await _actor(repo, "丁", ["D-1"], provider_ids={"minnano": "https://www.minnano-av.com/actress9.html"})
    await _run(repo, dry_run=False)
    assert (await repo.list_facet_dedup_reviews())[1] == 1
    await repo.replace_pending_facet_dedup(FacetKind.ACTOR, [])
    assert (await repo.list_facet_dedup_reviews())[1] == 1
