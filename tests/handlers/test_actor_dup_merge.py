"""演员库里同一个人的两条实体 (台账 Q185): 站点 id 核对, 强证据合并 / 弱证据待审, 预演不写库."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
from sqlmodel import select

from amane.aggregate.actor_dup import NO_CREDIT_STORE_REASON
from amane.aggregate.models import SiteObservation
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
    Metadata,
    TaskType,
)
from amane.db.performer_flag_models import ActorPerformerFlag
from amane.db.repo_types import ActorFieldChange, ActorMergeArchive, FacetGroupDraft
from amane.db.repos import ActorIdentityDraft
from amane.db.repos.actor_merge_archive import restore_target_fields
from amane.enums import ActorField
from amane.handlers import ActorDupMergeHandler, ActorDupMergePayload, actor_dup_merge
from amane.handlers.actor_cast_namesake import votes_between
from amane.reviews.rejudge.protocol import RejudgeKind, RejudgeOutcome
from amane.sources import SOURCES_DB_NAME, SourcesStore
from amane.sources import runtime as sources_runtime
from amane.sources.safeopen import DatabaseUnavailable
from amane.sources.store import StoreClosedError
from tests.reviews.rejudge.helpers import outcome_of, preview

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.handlers.models import ActorDupMergeResult

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def sources(tmp_path: Path) -> AsyncIterator[SourcesStore]:
    """来源库 (第一层): 强证据还要有交叉署名佐证, 取自这里的影片快照."""
    store = SourcesStore(tmp_path / SOURCES_DB_NAME)
    yield store
    await store.close()


@pytest_asyncio.fixture
async def repo(fk_repo: Repository) -> Repository:
    """这个文件的合并与撤销一律在外键打开的库上跑 (与生产一致: 被并掉的演员的关联行随外键级联删除)."""
    return fk_repo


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


async def sign(
    store: SourcesStore, number: str, names: list[Any], site: str = "javlibrary", *, fetched: datetime | None = None
) -> None:
    """来源库里记一份站点快照: 这个站把这部片署成了 ``names``."""
    observation = SiteObservation(
        key=site,
        payload={
            "number": number,
            "actors": [
                {"name": n, "gender": "female"} if isinstance(n, str) else {"name": n[0], "gender": n[1]} for n in names
            ],
        },
        detail_url=f"https://{site}.test/{number}",
        fetched_at=fetched or datetime(2026, 12, 1, tzinfo=UTC),
    )
    await store.record_observations(subject_kind="movie", subject_key=number, observations=[observation])


async def _cross_sign(repo: Repository, store: SourcesStore) -> None:
    """让每对共用某个站点 id 的实体互相有交叉署名 (各自的第一部片在 javdb 署成对方的名字): 旧测试关心合并本身, 不关心佐证."""
    by_id: dict[tuple[str, str, str], list[Any]] = {}
    for item in await repo.list_actor_dup_inputs():
        for site, mapping in item.site_ids.items():
            for key, value in mapping.items():
                by_id.setdefault((site, key, value), []).append(item)
    for members in by_id.values():
        for owner in members:
            for other in members:
                if owner.id != other.id and owner.films:
                    [meta] = await repo.get_metadata_by_ids([min(owner.films)])
                    await sign(store, meta.number, [owner.name], site="local_nfo")  # 锚: 这部片确实挂在 owner 名下
                    await sign(store, meta.number, [other.name])


async def _run(
    repo: Repository, store: SourcesStore, *, dry_run: bool, sync_nfo: bool = False, cross: bool = True
) -> ActorDupMergeResult:
    hot = HotSettings()
    hot.facet_dedup = FacetDedupConfig(
        sync_nfo=sync_nfo, actor_single_source_min=0
    )  # 这个文件测旧口径 (至少两个站点组)
    if cross:
        await _cross_sign(repo, store)
    result = await ActorDupMergeHandler(repo, hot, store).handle(ActorDupMergePayload(dry_run=dry_run, sync_nfo=True))
    assert result.success and result.result is not None
    return result.result


async def _exists(repo: Repository, actor_id: int) -> bool:
    return await repo.get_actor(actor_id) is not None


async def test_strong_evidence_merges_keeps_aliases_moves_films_and_archives(
    repo: Repository, tmp_path: Path, sources: SourcesStore
) -> None:
    raw_archive.set_archive_dir(tmp_path / "archive")
    try:
        # 甲: 影片多 -> 主实体; 乙: 影片少 -> 被并入. 两个独立站点组 (minnano、avbase) 一致.
        main = await _actor(
            repo, "测试甲", ["A-1", "A-2"], provider_ids=STRONG, aliases=["甲甲"], birthday="1999-01-01"
        )
        gone = await _actor(
            repo, "测试乙", ["B-1"], provider_ids=STRONG, aliases=["乙乙"], raw={"minnano": {"name": "测试乙"}}
        )
        result = await _run(repo, sources, dry_run=False)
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


async def test_judging_runs_off_the_event_loop(
    repo: Repository, sources: SourcesStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(fork) 两遍全库判重都不占事件循环."""
    loop_thread = threading.current_thread()
    seen: list[threading.Thread] = []
    real = actor_dup_merge.judge_actor_duplicates

    def spy(*args: Any, **kwargs: Any) -> Any:
        seen.append(threading.current_thread())
        return real(*args, **kwargs)

    monkeypatch.setattr(actor_dup_merge, "judge_actor_duplicates", spy)
    await _actor(repo, "测试甲", ["A-1"], provider_ids=STRONG)
    await _actor(repo, "测试乙", ["B-1"], provider_ids=STRONG)
    await _run(repo, sources, dry_run=True)
    assert len(seen) == 2 and loop_thread not in seen


async def test_tie_on_film_count_picks_smaller_id(repo: Repository, sources: SourcesStore) -> None:
    first = await _actor(repo, "先到者", ["T-1"], provider_ids=STRONG)
    second = await _actor(repo, "后到者", ["T-2"], provider_ids=STRONG)
    result = await _run(repo, sources, dry_run=False)
    assert result.groups[0].primary.id == min(first, second)
    assert await _exists(repo, first) and not await _exists(repo, second)


async def test_dry_run_lists_groups_but_writes_nothing(repo: Repository, tmp_path: Path, sources: SourcesStore) -> None:
    raw_archive.set_archive_dir(tmp_path / "archive")
    try:
        a = await _actor(repo, "测试甲", ["A-1"], provider_ids=STRONG)
        b = await _actor(repo, "测试乙", ["B-1"], provider_ids=STRONG)
        # 弱证据: 只有一个站点组一致
        c = await _actor(repo, "测试丙", ["C-1"], provider_ids={"minnano": "https://www.minnano-av.com/actress9.html"})
        d = await _actor(repo, "测试丁", ["D-1"], provider_ids={"minnano": "https://www.minnano-av.com/actress9.html"})
        result = await _run(repo, sources, dry_run=True)
    finally:
        raw_archive.set_archive_dir(None)

    assert result.dry_run and (result.strong, result.weak) == (1, 1)
    assert {(g.verdict, g.action) for g in result.groups} == {("strong", "merge"), ("weak", "pending")}
    assert all(g.outcome is None for g in result.groups)
    assert all([await _exists(repo, i) for i in (a, b, c, d)])
    assert (await repo.list_facet_dedup_reviews())[1] == 0  # 没有审核行
    assert not (tmp_path / "archive").exists()  # 没有存档
    assert (await repo.list_tasks(task_types=[TaskType.NFO_FIELD_SYNC], limit=5)) == []


async def test_weak_evidence_goes_to_pending_and_is_not_merged(repo: Repository, sources: SourcesStore) -> None:
    c = await _actor(repo, "测试丙", ["C-1"], provider_ids={"minnano": "https://www.minnano-av.com/actress9.html"})
    d = await _actor(repo, "测试丁", ["D-1"], provider_ids={"minnano": "https://www.minnano-av.com/actress9.html"})

    first = await _run(repo, sources, dry_run=False)
    assert first.groups[0].outcome == "pending_added" and first.pending_added == 1
    assert await _exists(repo, c) and await _exists(repo, d)
    reviews, _ = await repo.list_facet_dedup_reviews()
    [review] = reviews
    assert review.status is FacetDedupStatus.PENDING and review.source is FacetDedupSource.SITE_ID
    assert "弱证据" in review.reason and "minnano" in review.reason

    again = await _run(repo, sources, dry_run=False)  # 重跑不重复记
    assert again.groups[0].outcome == "pending_exists" and again.pending_added == 0
    assert (await repo.list_facet_dedup_reviews())[1] == 1


async def test_site_conflict_goes_to_pending(repo: Repository, sources: SourcesStore) -> None:
    """756/760 型: minnano、avbase 一致, 但 wikidata 不同 -> 待审, 不合并."""
    ids = {"minnano": "https://www.minnano-av.com/actress5.html", "avbase": "859"}
    a = await _actor(repo, "测试甲", ["A-1"], provider_ids={**ids, "wikidata": "Q1"})
    b = await _actor(repo, "测试乙", ["B-1"], provider_ids={**ids, "wikidata": "Q2"})
    result = await _run(repo, sources, dry_run=False)
    assert (result.strong, result.weak, result.merged_groups) == (0, 1, 0)
    assert "wikidata 不同" in result.groups[0].reasons[0]
    assert await _exists(repo, a) and await _exists(repo, b)


async def test_declined_pair_is_not_proposed_again(repo: Repository, sources: SourcesStore) -> None:
    await _actor(repo, "测试丙", ["C-1"], provider_ids={"minnano": "https://www.minnano-av.com/actress9.html"})
    await _actor(repo, "测试丁", ["D-1"], provider_ids={"minnano": "https://www.minnano-av.com/actress9.html"})
    await _run(repo, sources, dry_run=False)
    [review] = (await repo.list_facet_dedup_reviews())[0]
    assert review.id is not None
    await repo.reject_facet_dedup(review.id)
    result = await _run(repo, sources, dry_run=False)
    assert result.declined == 1 and result.groups[0].outcome == "declined" and result.pending_added == 0


async def test_locked_aliases_demote_strong_to_pending(repo: Repository, sources: SourcesStore) -> None:
    main = await _actor(repo, "测试甲", ["A-1", "A-2"], provider_ids=STRONG)
    other = await _actor(repo, "测试乙", ["B-1"], provider_ids=STRONG)
    await repo.set_actor_locks(main, [ActorField.ALIASES])
    result = await _run(repo, sources, dry_run=False)
    assert (result.strong, result.weak, result.merged_groups) == (0, 1, 0)
    assert "被锁定的字段 (aliases)" in result.groups[0].reasons[0]
    assert await _exists(repo, other)


async def test_merge_queues_nfo_sync_when_enabled(repo: Repository, sources: SourcesStore) -> None:
    await _actor(repo, "测试甲", ["A-1", "A-2"], provider_ids=STRONG)
    await _actor(repo, "测试乙", ["B-1"], provider_ids=STRONG)
    result = await _run(repo, sources, dry_run=False, sync_nfo=True)
    assert result.nfo_sync_tasks == 1
    assert len(await repo.list_tasks(task_types=[TaskType.NFO_FIELD_SYNC], limit=5)) == 1


async def test_pending_rows_survive_actor_facet_dedup(repo: Repository, sources: SourcesStore) -> None:
    """分类查重 (演员) 整体重算待审行时, 站点 id 核对的待审行不被清掉."""
    await _actor(repo, "测试丙", ["C-1"], provider_ids={"minnano": "https://www.minnano-av.com/actress9.html"})
    await _actor(repo, "测试丁", ["D-1"], provider_ids={"minnano": "https://www.minnano-av.com/actress9.html"})
    await _run(repo, sources, dry_run=False)
    assert (await repo.list_facet_dedup_reviews())[1] == 1
    await repo.replace_pending_facet_dedup(FacetKind.ACTOR, [])
    assert (await repo.list_facet_dedup_reviews())[1] == 1


async def test_declined_pair_inside_a_three_member_strong_group_is_split_along_the_evidence(
    repo: Repository, sources: SourcesStore
) -> None:
    """用户驳回过 {甲, 乙}: 强证据的 {甲, 乙, 丙} 不合并, 待审里也不再带着这一对; 只提有直接依据的 {乙, 丙} (甲、丙是靠乙连起来的)."""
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
    result = await _run(repo, sources, dry_run=False)
    assert (result.strong, result.weak, result.merged_groups, result.pending_added) == (0, 1, 0, 1)
    assert "驳回" in result.groups[0].reasons[0]
    assert all([await _exists(repo, i) for i in (a, b, c)])
    reviews, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    assert [set(r.names) for r in reviews] == [{"测试乙", "测试丙"}]
    assert "测试甲、测试乙 你驳回过" in reviews[0].reason


async def test_every_linked_pair_declined_leaves_nothing_to_propose(repo: Repository, sources: SourcesStore) -> None:
    """甲乙、乙丙都驳回过: 剩下的甲、丙没有直接依据, 不提."""
    ab = {"minnano": "https://www.minnano-av.com/actress300.html", "avbase": "300"}
    bc = {"javdb": "J300", "theporndb": "T300"}
    await _actor(repo, "测试甲", ["A-1", "A-2", "A-3"], provider_ids=ab)
    await _actor(repo, "测试乙", ["B-1"], provider_ids={**ab, **bc})
    await _actor(repo, "测试丙", ["C-1"], provider_ids=bc)
    async with repo._write_session() as session:
        from amane.db.models import FacetDedupReview

        for pair in (["测试甲", "测试乙"], ["测试乙", "测试丙"]):
            session.add(
                FacetDedupReview(
                    kind=FacetKind.ACTOR,
                    names=pair,
                    counts={},
                    suggested_canonical=pair[0],
                    reason="用户驳回",
                    source=FacetDedupSource.SITE_ID,
                    status=FacetDedupStatus.REJECTED,
                )
            )
        await session.commit()
    result = await _run(repo, sources, dry_run=False)
    assert (result.merged_groups, result.pending_added, result.declined) == (0, 0, 1)
    assert (await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING]))[1] == 0


async def test_locked_field_on_either_side_or_pinned_name_demotes_to_pending(
    repo: Repository, sources: SourcesStore
) -> None:
    main = await _actor(repo, "测试甲", ["A-1", "A-2"], provider_ids=STRONG)
    other = await _actor(repo, "测试乙", ["B-1"], provider_ids=STRONG)
    await repo.set_actor_locks(other, [ActorField.HEIGHT])  # 被并方有锁 (不是别名也算)
    result = await _run(repo, sources, dry_run=True)
    assert (result.strong, result.weak) == (0, 1) and "被锁定的字段 (height)" in result.groups[0].reasons[0]
    await repo.set_actor_locks(other, [])
    assert (await _run(repo, sources, dry_run=True)).strong == 1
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
    result = await _run(repo, sources, dry_run=True)
    assert (result.strong, result.weak) == (0, 1) and "亲手定" in result.groups[0].reasons[0]
    assert await _exists(repo, main) and await _exists(repo, other)


async def test_undo_restores_both_sides_to_the_state_before_the_merge(
    repo: Repository, tmp_path: Path, sources: SourcesStore
) -> None:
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
        result = await _run(repo, sources, dry_run=False)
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
        for model in (ActorIdentityRecord, ActorFieldReview, ActorCorrection, ActorPerformerFlag):
            rows = (await session.exec(select(model).where(model.actor_id == gone))).all()
            assert len(rows) == 1, model


async def test_undo_leaves_target_fields_changed_after_the_merge(repo: Repository, sources: SourcesStore) -> None:
    main = await _actor(repo, "测试甲", ["A-1", "A-2"], provider_ids=STRONG)
    gone = await _actor(repo, "测试乙", ["B-1"], provider_ids=STRONG)
    await repo.update_actor(gone, height=160)
    await _run(repo, sources, dry_run=False)
    await repo.update_actor(main, height=170)  # 合并后用户改过
    [review] = [r for r in (await repo.list_facet_dedup_reviews())[0] if r.source is FacetDedupSource.SITE_ID]
    assert review.id is not None and await repo.undo_facet_group(review.id) is not None
    restored = await repo.get_actor(main)
    assert restored is not None and restored.height == 170
    assert await _exists(repo, gone)


async def test_stale_merge_leaves_no_discarded_archive(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sources: SourcesStore
) -> None:
    """合并因名字对不上作废 (stale) 时, 不留下「已并掉」的存档."""
    raw_archive.set_archive_dir(tmp_path / "archive")
    try:
        await _actor(repo, "测试甲", ["A-1", "A-2"], provider_ids=STRONG)
        await _actor(repo, "测试乙", ["B-1"], provider_ids=STRONG)

        async def stale(*_a: object, **_k: object) -> None:
            return None

        monkeypatch.setattr(repo, "merge_facet_group", stale)
        result = await _run(repo, sources, dry_run=False)
    finally:
        raw_archive.set_archive_dir(None)
    assert result.stale == 1 and result.groups[0].outcome == "stale"
    assert not (tmp_path / "archive").exists() or not list((tmp_path / "archive").glob("raw-snapshots-*.jsonl"))


async def test_pending_outcome_is_stale_when_names_no_longer_exist(
    repo: Repository, monkeypatch: pytest.MonkeyPatch, sources: SourcesStore
) -> None:
    await _actor(repo, "测试丙", ["C-1"], provider_ids={"minnano": "https://www.minnano-av.com/actress9.html"})
    await _actor(repo, "测试丁", ["D-1"], provider_ids={"minnano": "https://www.minnano-av.com/actress9.html"})

    async def vanished(*_a: object, **_k: object) -> list[object]:
        return []

    monkeypatch.setattr(repo, "get_actors_by_names", vanished)

    async def declined(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(repo, "add_pending_facet_dedup", declined)
    result = await _run(repo, sources, dry_run=False)
    assert result.stale == 1 and result.groups[0].outcome == "stale"


async def _merged_pair(
    repo: Repository,
    sources: SourcesStore,
    *,
    main_fields: dict[str, Any] | None = None,
    gone_raw: dict[str, dict[str, object]] | None = None,
    gone_record_site: str | None = None,
    **gone_fields: Any,
) -> tuple[int, int, int]:
    """甲 (主) 与乙 (被并掉) 按强证据合并, 返回 (主 id, 被并 id, 审核行 id)."""
    main = await _actor(repo, "测试甲", ["A-1", "A-2"], provider_ids=STRONG)
    gone = await _actor(repo, "测试乙", ["B-1"], provider_ids=STRONG, raw=gone_raw)
    if main_fields:
        await repo.update_actor(main, **main_fields)
    if gone_fields:
        await repo.update_actor(gone, **gone_fields)
    if gone_record_site:
        async with repo._write_session() as session:
            session.add(ActorIdentityRecord(actor_id=gone, site=gone_record_site, evidence="none", status="accepted"))
            await session.commit()
    result = await _run(repo, sources, dry_run=False)
    assert result.merged_groups == 1 and not await _exists(repo, gone)
    [review] = [r for r in (await repo.list_facet_dedup_reviews())[0] if r.source is FacetDedupSource.SITE_ID]
    assert review.id is not None
    return main, gone, review.id


async def test_undo_restores_field_sources_with_the_field(repo: Repository, sources: SourcesStore) -> None:
    """合并带进来的字段与它的来源记录一起还原; 合并后别的字段的来源记录是新写的, 不动."""
    main, _gone, review_id = await _merged_pair(repo, sources, height=160, field_sources={"height": "minnano"})
    merged = await repo.get_actor(main)
    assert merged is not None and merged.height == 160 and merged.field_sources.get("height") == "minnano"
    await repo.update_actor(main, field_sources={**merged.field_sources, "cup": "javdb"})  # 合并后只给来源记录加了 cup
    undone = await repo.undo_facet_group(review_id)
    assert undone is not None and undone.skipped_fields == [] and undone.skipped_groups == []
    restored = await repo.get_actor(main)
    assert restored is not None
    assert restored.height is None
    assert "height" not in restored.field_sources  # 来源记录不指向空值
    assert restored.field_sources.get("cup") == "javdb"


async def test_restore_puts_back_the_previous_source_record_of_a_field(repo: Repository) -> None:
    """合并前就有来源记录的字段被合并改过: 字段还原时, 它的来源记录回到合并前的值 (直接用存档驱动, 不依赖合并怎么改来源记录)."""
    main = await _actor(repo, "测试甲", ["A-1"])
    before = await repo.get_actor(main)
    assert before is not None
    archive = ActorMergeArchive(
        target_row={**before.model_dump(mode="json"), "bust": 80, "field_sources": {"bust": "javdb", "cup": "x"}},
        target_changes={"bust": ActorFieldChange(before=80, after=88)},
    )
    await repo.update_actor(main, bust=88, field_sources={"bust": "minnano", "cup": "y"})
    async with repo._write_session() as session:
        target = await session.get(Actor, main)
        assert target is not None
        outcome = await restore_target_fields(session, archive, target)
        await session.commit()
    assert outcome.restored == ["bust"]
    restored = await repo.get_actor(main)
    assert restored is not None and restored.bust == 80
    assert restored.field_sources == {"bust": "javdb", "cup": "y"}  # 只动 bust 的来源记录


async def test_undo_skips_a_field_changed_after_the_merge_and_says_so(repo: Repository, sources: SourcesStore) -> None:
    main, _gone, review_id = await _merged_pair(repo, sources, height=160, field_sources={"height": "minnano"}, bust=85)
    await repo.update_actor(main, height=170)
    undone = await repo.undo_facet_group(review_id)
    assert undone is not None and undone.skipped_fields == ["height"] and undone.skipped_groups == []
    restored = await repo.get_actor(main)
    assert restored is not None and restored.height == 170 and restored.bust is None
    assert restored.field_sources.get("height") == "minnano"  # 没还原的字段, 来源记录也不动


async def test_undo_leaves_the_whole_source_group_when_one_member_changed_after_the_merge(
    repo: Repository, sources: SourcesStore
) -> None:
    """provider_ids / raw / source_urls / image_urls 是一个整体: 合并后任一项被改过, 整组都不还原."""
    main, _gone, review_id = await _merged_pair(repo, sources, gone_raw={"gfriends": {"note": "x"}}, height=160)
    merged = await repo.get_actor(main)
    assert merged is not None and "gfriends" in merged.raw  # 合并把被并方的快照带进了主实体 (raw 被合并改过)
    await repo.update_actor(main, source_urls={"minnano": "https://www.minnano-av.com/actress100.html"})
    undone = await repo.undo_facet_group(review_id)
    assert undone is not None and undone.skipped_groups == ["source_data"] and undone.skipped_fields == []
    restored = await repo.get_actor(main)
    assert restored is not None
    assert restored.raw == merged.raw and restored.provider_ids == merged.provider_ids  # 整组留在合并后的样子
    assert restored.source_urls == {"minnano": "https://www.minnano-av.com/actress100.html"}
    assert restored.height is None  # 不在组里的字段照常还原


async def test_undo_restores_the_whole_source_group_when_untouched(repo: Repository, sources: SourcesStore) -> None:
    main, _gone, review_id = await _merged_pair(repo, sources, gone_raw={"gfriends": {"note": "x"}})
    undone = await repo.undo_facet_group(review_id)
    assert undone is not None and undone.skipped_groups == []
    restored = await repo.get_actor(main)
    assert restored is not None and "gfriends" not in restored.raw


async def test_undo_when_the_original_id_is_taken_rebuilds_under_a_new_id(
    repo: Repository, sources: SourcesStore
) -> None:
    """撤销时被并方的原 id 已被别的演员占用: 建回时换新 id, 存档里的关联行跟着新 id, 占用者自己的行不被碰."""
    _main, gone, review_id = await _merged_pair(repo, sources, gone_record_site="javdb", height=160)
    async with repo._write_session() as session:
        session.add(Actor(id=gone, name="占位的人"))
        session.add(ActorIdentityRecord(actor_id=gone, site="minnano", evidence="none", status="accepted"))
        await session.commit()
    undone = await repo.undo_facet_group(review_id)
    assert undone is not None and undone.name_conflicts == []
    [back] = await repo.get_actors_by_names(["测试乙"])
    assert back.id is not None and back.id != gone and back.height == 160
    squatter = await repo.get_actor(gone)
    assert squatter is not None and squatter.name == "占位的人"
    async with repo._session() as session:
        mine = (await session.exec(select(ActorIdentityRecord).where(ActorIdentityRecord.actor_id == back.id))).all()
        assert [r.site for r in mine] == ["javdb"]
        theirs = (await session.exec(select(ActorIdentityRecord).where(ActorIdentityRecord.actor_id == gone))).all()
        assert [r.site for r in theirs] == ["minnano"]


async def test_undo_reports_a_same_name_actor_instead_of_skipping_silently(
    repo: Repository, sources: SourcesStore
) -> None:
    """撤销时演员库里已有同名实体 (用户后来又建了): 不动它, 撤销结果里列出这个名字."""
    _main, _gone, review_id = await _merged_pair(repo, sources, height=160)
    async with repo._write_session() as session:
        session.add(Actor(name="测试乙"))
        await session.commit()
    undone = await repo.undo_facet_group(review_id)
    assert undone is not None and undone.name_conflicts == ["测试乙"]
    [same] = await repo.get_actors_by_names(["测试乙"])
    assert same.height is None  # 没有拿存档去覆盖用户后建的实体


# ---- 交叉署名佐证: 强证据要有影片站把一方的片署成另一方的名字 (来源库 snapshots + 演员影片关系 metadata_actors) ----

OTHER = {"minnano": "https://www.minnano-av.com/actress200.html", "avbase": "77"}


async def test_real_run_merges_only_groups_with_cross_credit(repo: Repository, sources: SourcesStore) -> None:
    """两组站 id 都判强: 甲乙有 javdb 的交叉署名 -> 合并; 丙丁只有旧 NFO 与 avbase 的署名 -> 不算佐证, 记待审."""
    a = await _actor(repo, "测试甲", ["A-1", "A-2"], provider_ids=STRONG)
    b = await _actor(repo, "测试乙", ["B-1"], provider_ids=STRONG)
    c = await _actor(repo, "测试丙", ["C-1", "C-2"], provider_ids=OTHER)
    d = await _actor(repo, "测试丁", ["D-1"], provider_ids=OTHER)
    await sign(sources, "B-1", ["测试乙"], site="local_nfo")
    await sign(sources, "B-1", ["测试甲"], site="javdb")  # 乙名下的 B-1, javdb 署成了甲
    await sign(sources, "D-1", ["测试丙"], site="local_nfo")
    await sign(sources, "C-1", ["测试丁"], site="avbase")

    dry = await _run(repo, sources, dry_run=True, cross=False)
    assert (dry.strong, dry.weak) == (1, 1)
    strong = next(g for g in dry.groups if g.verdict == "strong")
    assert any("交叉署名: B-1 javdb=测试甲" in line for line in strong.evidence)
    weak = next(g for g in dry.groups if g.verdict == "weak")
    assert "没有交叉署名佐证" in weak.reasons

    result = await _run(repo, sources, dry_run=False, cross=False)
    assert (result.merged_groups, result.merged_actors, result.pending_added) == (1, 1, 1)
    assert await _exists(repo, a) and not await _exists(repo, b)
    assert await _exists(repo, c) and await _exists(repo, d)
    [review] = (await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING]))[0]
    assert set(review.names) == {"测试丙", "测试丁"} and "没有交叉署名佐证" in review.reason


async def test_credit_is_read_from_the_latest_snapshot(repo: Repository, sources: SourcesStore) -> None:
    """站点后来把署名改回自己: 看最新快照, 旧快照里的署名不再算佐证."""
    await _actor(repo, "测试甲", ["A-1"], provider_ids=STRONG)
    await _actor(repo, "测试乙", ["B-1"], provider_ids=STRONG)
    await sign(sources, "B-1", ["测试乙"], site="local_nfo")
    await sign(sources, "B-1", ["测试甲"], fetched=datetime(2026, 11, 1, tzinfo=UTC))
    assert (await _run(repo, sources, dry_run=True, cross=False)).strong == 1
    await sign(sources, "B-1", ["测试乙"], fetched=datetime(2026, 12, 2, tzinfo=UTC))
    result = await _run(repo, sources, dry_run=True, cross=False)
    assert (result.strong, result.weak) == (0, 1)


async def test_multi_actor_film_listing_both_is_not_a_credit(repo: Repository, sources: SourcesStore) -> None:
    await _actor(repo, "测试甲", ["A-1"], provider_ids=STRONG)
    await _actor(repo, "测试乙", ["B-1"], provider_ids=STRONG)
    await sign(sources, "B-1", ["测试乙", "测试甲"])
    result = await _run(repo, sources, dry_run=True, cross=False)
    assert (result.strong, result.weak) == (0, 1)


async def test_without_a_sources_store_dry_run_demotes_and_real_run_fails(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """来源库没有: 预演把强证据降为待审, 原因写「来源库不可用, 未核交叉署名」, 结果标 credits_checked=False; 真跑直接失败, 什么也不写."""
    await _actor(repo, "测试甲", ["A-1"], provider_ids=STRONG)
    await _actor(repo, "测试乙", ["B-1"], provider_ids=STRONG)
    monkeypatch.setattr(sources_runtime, "get_store", lambda: None)
    handler = ActorDupMergeHandler(repo, HotSettings())
    dry = await handler.handle(ActorDupMergePayload(dry_run=True))
    assert dry.result is not None and (dry.result.strong, dry.result.weak, dry.result.credits_checked) == (0, 1, False)
    assert dry.result.groups[0].reasons == [NO_CREDIT_STORE_REASON]
    real = await handler.handle(ActorDupMergePayload(dry_run=False))
    assert not real.success and real.error and "来源库不可用" in real.error
    assert (await repo.list_facet_dedup_reviews())[1] == 0


@pytest.mark.parametrize(
    "error", [DatabaseUnavailable("sources.db"), StoreClosedError("closed"), sqlite3.OperationalError("locked")]
)
async def test_store_errors_are_handled_like_a_missing_store(repo: Repository, error: Exception) -> None:
    await _actor(repo, "测试甲", ["A-1"], provider_ids=STRONG)
    await _actor(repo, "测试乙", ["B-1"], provider_ids=STRONG)

    class Broken:
        async def movie_actor_credits(self, films: Any) -> Any:
            raise error

    handler = ActorDupMergeHandler(repo, HotSettings(), Broken())  # type: ignore[arg-type]
    dry = await handler.handle(ActorDupMergePayload(dry_run=True))
    assert (
        dry.result is not None
        and not dry.result.credits_checked
        and dry.result.groups[0].reasons == [NO_CREDIT_STORE_REASON]
    )
    assert not (await handler.handle(ActorDupMergePayload(dry_run=False))).success


async def test_male_actors_are_dropped_and_capped_javlibrary_lists_do_not_count(
    repo: Repository, sources: SourcesStore
) -> None:
    await _actor(repo, "测试甲", ["A-1"], provider_ids=STRONG)
    await _actor(repo, "测试乙", ["B-1"], provider_ids=STRONG)
    await sign(sources, "B-1", ["测试乙"], site="local_nfo")
    # 多人片: 去掉男优后只剩乙一个人 -> 算
    await sign(sources, "B-1", ["测试甲", ("某男优", "male")], site="javbus")
    assert (await _run(repo, sources, dry_run=True, cross=False)).strong == 1
    # 同样 10 人 (去掉男优后也只剩甲), 但是 javlibrary 的名单恰好是它的展示上限 (被截断): 不算
    crowd = ["测试甲", *[(f"男优{n}", "male") for n in range(9)]]
    await sign(sources, "B-1", crowd, site="javlibrary")
    await sign(sources, "B-1", ["测试乙"], site="javbus")
    assert (await _run(repo, sources, dry_run=True, cross=False)).strong == 0
    await sign(sources, "B-1", crowd, site="javbus")
    assert (await _run(repo, sources, dry_run=True, cross=False)).strong == 1


async def test_dry_run_reports_credits_checked(repo: Repository, sources: SourcesStore) -> None:
    await _actor(repo, "测试甲", ["A-1"], provider_ids=STRONG)
    await _actor(repo, "测试乙", ["B-1"], provider_ids=STRONG)
    result = await _run(repo, sources, dry_run=True, cross=False)
    assert result.credits_checked and result.groups[0].reasons == ["没有交叉署名佐证"]


async def test_real_run_records_clear_different_people_as_declined_and_logs_it(
    repo: Repository, sources: SourcesStore
) -> None:
    """两个独立站点组 (minnano、javdb) 的 id 都不同、没有任何一个一致: 记为「不是同一人」(以后不再提), 写重审日志可撤销."""
    ids_a = {"minnano": "https://www.minnano-av.com/actress1.html", "javdb": "AAAA"}
    ids_b = {"minnano": "https://www.minnano-av.com/actress2.html", "javdb": "BBBB"}
    img = "https://github.com/gfriends/gfriends/blob/master/Content/2-X/%E6%9C%89%E6%9C%AC.jpg"
    for name, number, ids in (("测试乙", "B-1", ids_b), ("测试甲", "A-1", ids_a)):  # 同一个头像文件: 候选, 没有别名互提
        actor_id = await _actor(repo, name, [number], provider_ids=ids)
        await repo.update_actor(actor_id, source_urls={"gfriends": img})
    dry = await _run(repo, sources, dry_run=True)
    assert dry.auto_declined == 1 and dry.groups[0].action == "decline"
    result = await _run(repo, sources, dry_run=False)
    assert result.groups[0].outcome == "auto_declined" and result.auto_declined == 1 and result.pending_added == 0
    [review] = (await repo.list_facet_dedup_reviews())[0]
    assert review.status is FacetDedupStatus.REJECTED and "不是同一人" in review.reason
    [entry] = (await repo.list_rejudge_log(kind="facet_dedup"))[0]
    assert entry.outcome == "auto"
    again = await _run(repo, sources, dry_run=False)  # 以后不再提
    assert again.groups[0].outcome == "declined"


async def test_real_run_settles_an_existing_pending_row_for_different_people(
    repo: Repository, sources: SourcesStore
) -> None:
    ids_a = {"minnano": "https://www.minnano-av.com/actress1.html", "javdb": "AAAA"}
    ids_b = {"minnano": "https://www.minnano-av.com/actress2.html", "javdb": "BBBB"}
    img = "https://github.com/gfriends/gfriends/blob/master/Content/2-X/%E6%9C%89%E6%9C%AC.jpg"
    for name, number, ids in (("测试乙", "B-1", ids_b), ("测试甲", "A-1", ids_a)):  # 同一个头像文件: 候选, 没有别名互提
        actor_id = await _actor(repo, name, [number], provider_ids=ids)
        await repo.update_actor(actor_id, source_urls={"gfriends": img})
    pending = await repo.add_pending_facet_dedup(
        FacetGroupDraft(
            kind=FacetKind.ACTOR,
            names=["测试甲", "测试乙"],
            suggested_canonical="测试甲",
            reason="旧",
            source=FacetDedupSource.SITE_ID,
        )
    )
    assert pending is not None
    await _run(repo, sources, dry_run=False)
    rows = (await repo.list_facet_dedup_reviews())[0]
    assert len(rows) == 1 and rows[0].id == pending.id and rows[0].status is FacetDedupStatus.REJECTED


async def test_real_run_withdraws_avatar_only_candidates_without_adding_pending(
    repo: Repository, sources: SourcesStore
) -> None:
    url = "https://github.com/gfriends/gfriends/blob/master/Content/2-X/%E6%9C%89%E6%9C%AC.jpg"
    for name, number in (("测试甲", "A-1"), ("测试乙", "B-1")):
        actor_id = await _actor(repo, name, [number])
        await repo.update_actor(actor_id, source_urls={"gfriends": url})
    result = await _run(repo, sources, dry_run=False)
    assert result.withdrawn == 1 and result.groups[0].action == "withdraw" and result.pending_added == 0
    assert (await repo.list_facet_dedup_reviews())[1] == 0


async def test_real_run_keeps_two_merges_pending_when_the_other_two_conflict(
    repo: Repository, sources: SourcesStore
) -> None:
    """同一个演员 (甲) 在两个要合并的组里 (别名互提, 两个站点组页面互列): 乙丙生日不同, 合并后会变成同一人 -> 两组都转待审."""
    from amane.db.repos import ActorIdentityDraft

    pages = {
        site: {"name": "测试甲", "aliases": ["测试乙", "测试丙"], "provider_ids": {site: "x1"}}
        for site in ("minnano", "javdb")
    }
    b = await _actor(repo, "测试乙", ["B-1"], birthday="1990-01-01")
    c = await _actor(repo, "测试丙", ["C-1"], birthday="1991-02-02")
    a = await _actor(repo, "测试甲", ["A-1", "A-2", "A-3"], aliases=["测试乙", "测试丙"], raw=pages)
    await repo.replace_actor_identity_records(
        a, [ActorIdentityDraft(site, "confirmed", "accepted", 1, 5, "测试", {}, None) for site in pages]
    )
    result = await _run(repo, sources, dry_run=False)
    assert result.merged_groups == 0 and result.pending_added == 2
    assert all(g.action == "pending" and any("多个要合并的组" in r for r in g.reasons) for g in result.groups)
    assert await _exists(repo, a) and await _exists(repo, b) and await _exists(repo, c)


_NAMESAKES = ("虚原那りく", "虚原奈りく")


async def _solo_votes(repo: Repository) -> None:
    """甲的单人片 ``ZZK-061`` 里两个来源把她署成乙. 直接写来源快照: 走名单写入会按快照把片改挂到别名主人上."""
    credit: dict[str, object] = {"actors": [{"name": _NAMESAKES[1], "gender": "female"}]}
    async with repo._write_session() as session:
        film = (await session.exec(select(Metadata).where(Metadata.number == "ZZK-061"))).one()
        film.raw = {"avbase": credit, "avwiki": credit}
        session.add(film)
        await session.commit()
    assert await votes_between(repo, _NAMESAKES)


async def _waiting(repo: Repository, source: FacetDedupSource) -> int:
    row = await repo.add_pending_facet_dedup(
        FacetGroupDraft(
            kind=FacetKind.ACTOR,
            names=list(_NAMESAKES),
            suggested_canonical=_NAMESAKES[0],
            reason="旧",
            source=source,
            namesake=source is FacetDedupSource.CAST_NAME,
        )
    )
    assert row is not None and row.id is not None
    return row.id


@pytest.mark.parametrize("voted", [True, False])
async def test_solo_credit_votes_keep_a_pending_row_from_being_withdrawn(
    repo: Repository, sources: SourcesStore, voted: bool
) -> None:
    """(fork) 两人在 avbase、javstash 各有一页、胸围差很大 (资料上不构成同一人的证据): 有单人片署名票的待审不撤, 没票的照旧撤."""
    for index, (name, number, bust) in enumerate(zip(_NAMESAKES, ("ZZK-061", "ZZK-062"), (80, 90), strict=True)):
        pages: dict[str, dict[str, object]] = {
            site: {"name": name, "provider_ids": {site: str(index + 1)}, "bust": bust}
            for site in ("avbase", "javstash")
        }
        actor_id = await _actor(repo, name, [number], aliases=[_NAMESAKES[0]] if index else None, raw=pages)
        await repo.update_actor(actor_id, bust=bust)
        await repo.replace_actor_identity_records(
            actor_id, [ActorIdentityDraft(site, "none", "accepted", 0, 0, "", {}, None) for site in pages]
        )
    if voted:
        await _solo_votes(repo)
    await _waiting(repo, FacetDedupSource.CAST_NAME)
    result = await _run(repo, sources, dry_run=False, cross=False)
    assert result.groups[0].outcome == ("nothing" if voted else "withdrawn")
    [review] = (await repo.list_facet_dedup_reviews())[0]
    assert review.status is (FacetDedupStatus.PENDING if voted else FacetDedupStatus.WITHDRAWN)


@pytest.mark.parametrize("dmm_apart", [False, True])
async def test_solo_credit_votes_outweigh_different_site_ids_but_not_different_dmm_ids(
    repo: Repository, sources: SourcesStore, dmm_apart: bool
) -> None:
    img = "https://github.com/gfriends/gfriends/blob/master/Content/2-X/%E6%9C%89%E6%9C%AC.jpg"
    for index, (name, number) in enumerate(zip(_NAMESAKES, ("ZZK-061", "ZZK-062"), strict=True)):
        ids = {"minnano": f"https://www.minnano-av.com/actress{index + 1}.html", "javdb": f"ID{index}"}
        raw: dict[str, dict[str, object]] = (
            {"dmm": {"name": name, "provider_ids": {"dmm": str(index + 1)}}} if dmm_apart else {}
        )
        actor_id = await _actor(repo, name, [number], provider_ids=ids, raw=raw)
        await repo.update_actor(actor_id, source_urls={"gfriends": img})
    await _solo_votes(repo)
    row_id = await _waiting(repo, FacetDedupSource.SITE_ID)
    judged = outcome_of(await preview(repo, RejudgeKind.FACET_DEDUP, HotSettings()), row_id)
    assert judged is (RejudgeOutcome.AUTO if dmm_apart else RejudgeOutcome.KEEP)
    result = await _run(repo, sources, dry_run=False, cross=False)
    assert result.groups[0].outcome == ("auto_declined" if dmm_apart else "nothing")
    [review] = (await repo.list_facet_dedup_reviews())[0]
    assert review.status is (FacetDedupStatus.REJECTED if dmm_apart else FacetDedupStatus.PENDING)


async def test_q561_similar_names_with_page_id_and_birthday_merge(repo: Repository, sources: SourcesStore) -> None:
    """(fork, Q561, 用户 12-31) 名字相近的一对另有名字以外的证据 (同一资料页编号 + 同一生日): 自动合并并留依据."""
    page = {"minnano": "https://www.minnano-av.com/actress9.html"}
    a = await _actor(repo, "白石 美咲", ["E-1", "E-2"], provider_ids=page, birthday="1999-01-01")
    b = await _actor(repo, "海野 美咲", ["F-1"], provider_ids=page, birthday="1999-01-01")
    await repo.update_actor(a, field_sources={"birthday": "minnano"})
    await repo.update_actor(b, field_sources={"birthday": "wikipedia"})  # 另一个来源写的同一天: 第二样证据
    result = await _run(repo, sources, dry_run=False)
    assert result.merged_groups == 1
    assert await _exists(repo, a) and not await _exists(repo, b)
    reviews, _ = await repo.list_facet_dedup_reviews()
    [review] = reviews
    assert review.status is FacetDedupStatus.AUTO_MERGED and "1999-01-01" in review.reason


@pytest.mark.parametrize("origin", ["minnano", None])
async def test_q561_a_birthday_from_the_shared_page_is_not_a_second_proof(
    repo: Repository, sources: SourcesStore, origin: str | None
) -> None:
    """(fork, Q561) 两人挂同一个资料页, 生日也都出自这一页 (或说不出出处): 只有一个来源, 不自动合并."""
    page = {"minnano": "https://www.minnano-av.com/actress9.html"}
    a = await _actor(repo, "白石 美咲", ["E-1", "E-2"], provider_ids=page, birthday="1999-01-01")
    b = await _actor(repo, "海野 美咲", ["F-1"], provider_ids=page, birthday="1999-01-01")
    for actor_id in (a, b):
        await repo.update_actor(actor_id, field_sources={"birthday": origin} if origin else {})
    result = await _run(repo, sources, dry_run=False)
    assert result.merged_groups == 0
    assert await _exists(repo, a) and await _exists(repo, b)


async def test_q562_alias_only_pair_queues_a_profile_lookup_before_waiting(
    repo: Repository, sources: SourcesStore
) -> None:
    """(fork, Q562, 用户 12-31) 只靠别名对上、没有共同作品: 两人先排演员资料刮削补查, 待审里写明."""
    b = await _actor(repo, "赤西涼", ["H-1"])
    a = await _actor(repo, "川瀬さやか", ["G-1"], aliases=["赤西涼"])
    result = await _run(repo, sources, dry_run=False)
    assert result.pending_added == 1
    queued = await repo.active_actor_ids()
    assert {a, b} <= queued
    [review] = (await repo.list_facet_dedup_reviews())[0]
    assert "补查" in review.reason
