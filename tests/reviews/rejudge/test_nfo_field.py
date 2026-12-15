"""NFO 字段冲突待审重审: 规则能定的自动处理 (可撤销, 不排整理 / NFO 同步)、要大模型的只计数、用户锁着的不动."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings, NfoImportConfig
from amane.db.models import NfoFieldReview, NfoReviewChoice, NfoReviewStatus
from amane.enums import MetadataField
from amane.handlers.legacy_nfo import NFO_SOURCE
from amane.reviews.rejudge.protocol import RejudgeKind, RejudgeOutcome

from .helpers import assert_no_forbidden_tasks, outcome_of, preview, run

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio

F = MetadataField


def _hot() -> HotSettings:
    return HotSettings(nfo_import=NfoImportConfig(order_fields=[]))


async def _seed(repo: Repository) -> tuple[int, dict[MetadataField, int]]:
    meta = await repo.upsert_metadata(
        "NFO-1",
        title="旧标题",
        actors=["旧艺名"],
        runtime=120,
        field_sources={"title": NFO_SOURCE, "actors": NFO_SOURCE},
    )
    assert meta.id is not None
    [actor] = await repo.get_actors_by_names(["旧艺名"])
    await repo.save_actor(actor, aliases=["新艺名"])  # 演员库: 新艺名是旧艺名这个人的别名
    await repo.replace_nfo_reviews(
        meta.id,
        [
            # 演员: 旧 NFO 写旧艺名, 网上写新艺名, 演员库认作同一人 -> 规则 1 (别名归一后相同) 能定
            NfoFieldReview(
                metadata_id=0,
                field=F.ACTORS,
                status=NfoReviewStatus.PENDING,
                nfo_value=["旧艺名"],
                online_value=["新艺名"],
                evidence={"dmm": ["新艺名"]},
            ),
            # 标题完全不同: 规则定不下 -> 要大模型
            NfoFieldReview(
                metadata_id=0,
                field=F.TITLE,
                status=NfoReviewStatus.PENDING,
                nfo_value="旧标题",
                online_value="完全不同的标题",
                evidence={"dmm": "完全不同的标题"},
            ),
        ],
    )
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id, limit=10)
    return meta.id, {r.review.field: r.review.id for r in rows if r.review.id is not None}


async def test_rule_decidable_fields_are_auto_and_undoable(repo: Repository) -> None:
    hot = _hot()
    meta_id, ids = await _seed(repo)
    p = await preview(repo, RejudgeKind.NFO_FIELD, hot)
    assert p.total == 2
    assert outcome_of(p, ids[F.ACTORS]) is RejudgeOutcome.AUTO
    assert outcome_of(p, ids[F.TITLE]) is RejudgeOutcome.NEEDS_MODEL
    [row] = [
        r.review for r in (await repo.list_nfo_reviews(metadata_id=meta_id, limit=10))[0] if r.review.field is F.ACTORS
    ]
    assert row.status is NfoReviewStatus.PENDING  # 预估不写库

    before_meta = await repo.get_metadata(meta_id)
    assert before_meta is not None
    rating_before, sources_before, locks_before = (
        before_meta.rating,
        dict(before_meta.field_sources),
        list(before_meta.locked_fields),
    )
    result = await run(repo, RejudgeKind.NFO_FIELD, hot, token=p.token)
    assert result.applied == {"auto": 1}
    rows = {r.review.field: r.review for r in (await repo.list_nfo_reviews(metadata_id=meta_id, limit=10))[0]}
    assert rows[F.ACTORS].status is NfoReviewStatus.LLM and rows[F.ACTORS].choice is not None
    assert rows[F.ACTORS].reason  # 规则理由
    assert rows[F.TITLE].status is NfoReviewStatus.PENDING  # 要大模型的不动
    await assert_no_forbidden_tasks(repo)

    [entry] = (await repo.list_rejudge_log(kind="nfo_field"))[0]
    assert entry.row_id == ids[F.ACTORS] and entry.before["status"] == "pending"
    changed_value = any(f.get("undo") == "nfo_value" for f in entry.follow_ups)
    if changed_value:
        await repo.undo_nfo_value_rejudge(entry.id)  # type: ignore[arg-type]
    else:
        await repo.undo_rejudge_columns(entry.id)  # type: ignore[arg-type]
    back = (await repo.list_nfo_reviews(metadata_id=meta_id, limit=10))[0]
    actors_back = next(r.review for r in back if r.review.field is F.ACTORS)
    assert actors_back.status is NfoReviewStatus.PENDING and actors_back.choice is None
    meta = await repo.get_metadata(meta_id)
    assert meta is not None and meta.actors == ["旧艺名"]
    assert meta.rating == rating_before and dict(meta.field_sources) == sources_before
    assert list(meta.locked_fields) == locks_before


async def test_user_locked_field_is_kept(repo: Repository) -> None:
    _meta_id, ids = await _seed(repo)
    await repo.resolve_nfo_review(ids[F.TITLE], NfoReviewChoice.NFO, {"title": "旧标题"})  # 用户人工判过标题 (锁定)
    # 另造一条同字段待审: 用户锁着的字段 -> 保持
    p = await preview(repo, RejudgeKind.NFO_FIELD, _hot())
    assert p.total == 1 and outcome_of(p, ids[F.ACTORS]) is RejudgeOutcome.AUTO
