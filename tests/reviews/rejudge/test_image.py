"""封面待审重审: 阈值 / 保留已有图片 / 主选网址变了 / 撤销."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings
from amane.db.models import (
    ImageReviewKind,
    ImageReviewResolution,
    ImageReviewStatus,
)
from amane.db.repos import ImageFinding, RejudgeUndoConflict
from amane.reviews.rejudge.protocol import RejudgeKind, RejudgeOutcome

from .helpers import assert_no_forbidden_tasks, outcome_of, preview, run

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio


def _cand(url: str, role: str, w: int, h: int, dist: int | None) -> dict[str, object]:
    return {"url": url, "site": "s", "role": role, "width": w, "height": h, "distance": dist}


async def _film(repo: Repository, number: str, thumbs: list[str]) -> int:
    meta = await repo.upsert_metadata(number, thumb_urls=thumbs)
    assert meta.id is not None
    return meta.id


async def _row(repo: Repository, meta_id: int, kind: ImageReviewKind, candidates: list[dict[str, object]]) -> int:
    await repo.replace_image_reviews(meta_id, [ImageFinding(kind, "原理由", candidates)], checked=[kind])
    rows, _ = await repo.page_image_reviews(metadata_id=meta_id)
    row = next(r for r in rows if r.review.kind is kind)
    assert row.review.id is not None
    return row.review.id


async def test_image_rejudge_outcomes_and_undo(repo: Repository) -> None:
    hot = HotSettings()
    hot.scraping.keep_existing_images = False  # 用户有意关着: 按现配置判
    # 低清: 现行阈值 300, 记的尺寸 800x500 已达标 -> 撤回
    a = await _film(repo, "IMG-1", ["http://x/a.jpg"])
    low_ok = await _row(repo, a, ImageReviewKind.LOW_RESOLUTION, [_cand("http://x/a.jpg", "primary", 800, 500, 0)])
    # 低清仍低 -> 保持
    b = await _film(repo, "IMG-2", ["http://x/b.jpg"])
    low_still = await _row(repo, b, ImageReviewKind.LOW_RESOLUTION, [_cand("http://x/b.jpg", "primary", 200, 300, 0)])
    # 主选网址变了 -> 需重刮
    c = await _film(repo, "IMG-3", ["http://x/new.jpg"])
    moved = await _row(repo, c, ImageReviewKind.LOW_RESOLUTION, [_cand("http://x/old.jpg", "primary", 100, 100, 0)])
    # 各站差别: 有一站距离 < 16 -> 撤回; 全部 >= 16 -> 保持
    d = await _film(repo, "IMG-4", ["http://x/d.jpg"])
    mism_ok = await _row(
        repo,
        d,
        ImageReviewKind.COVER_MISMATCH,
        [_cand("http://x/d.jpg", "primary", 800, 600, 0), _cand("http://x/d2.jpg", "other", 800, 600, 5)],
    )
    e = await _film(repo, "IMG-5", ["http://x/e.jpg"])
    mism_still = await _row(
        repo,
        e,
        ImageReviewKind.COVER_MISMATCH,
        [_cand("http://x/e.jpg", "primary", 800, 600, 0), _cand("http://x/e2.jpg", "other", 800, 600, 30)],
    )
    # 本地图不同: 保留已有图片关着且距离仍大 -> 保持
    f = await _film(repo, "IMG-6", ["http://x/f.jpg"])
    local_still = await _row(
        repo,
        f,
        ImageReviewKind.LOCAL_DIFFERS,
        [_cand("http://x/f.jpg", "primary", 800, 600, 40), _cand("/lib/f.jpg", "local", 800, 600, 40)],
    )

    p = await preview(repo, RejudgeKind.IMAGE, hot)
    assert p.total == 6
    assert outcome_of(p, low_ok) is RejudgeOutcome.WITHDRAW
    assert outcome_of(p, low_still) is RejudgeOutcome.KEEP
    assert outcome_of(p, moved) is RejudgeOutcome.NEEDS_RESCRAPE
    assert outcome_of(p, mism_ok) is RejudgeOutcome.WITHDRAW
    assert outcome_of(p, mism_still) is RejudgeOutcome.KEEP
    assert outcome_of(p, local_still) is RejudgeOutcome.KEEP
    # 预估不写库
    assert all(r.review.status is ImageReviewStatus.PENDING for r in (await repo.page_image_reviews())[0])

    # 打开「保留已有图片」: 本地图不同的那条撤回
    hot.scraping.keep_existing_images = True
    assert outcome_of(await preview(repo, RejudgeKind.IMAGE, hot), local_still) is RejudgeOutcome.WITHDRAW
    hot.scraping.keep_existing_images = False

    result = await run(repo, RejudgeKind.IMAGE, hot, token=p.token)
    assert result.applied == {"withdraw": 2}
    assert result.counts["needs_rescrape"] == 1 and result.follow_up_task_ids == []
    row = await repo.get_image_review(low_ok)
    assert row is not None
    assert (row.status, row.resolution) == (ImageReviewStatus.RESOLVED, ImageReviewResolution.CLEARED)
    assert row.note.startswith("重审撤回")
    still = await repo.get_image_review(low_still)
    assert still is not None and still.status is ImageReviewStatus.PENDING  # 撤回不删行, 保持的不动
    await assert_no_forbidden_tasks(repo)

    # 日志 + 撤销
    entries, total = await repo.list_rejudge_log(kind="image")
    assert total == 2
    entry = next(e for e in entries if e.row_id == low_ok)
    assert entry.outcome == "withdraw" and entry.before["status"] == "pending"
    undone = await repo.undo_rejudge_columns(entry.id)  # type: ignore[arg-type]
    assert undone.undone_at is not None
    restored = await repo.get_image_review(low_ok)
    assert restored is not None and restored.status is ImageReviewStatus.PENDING and restored.resolution is None
    # 已撤销再撤销 -> 报错; 撤销前行被人改过 -> 冲突
    with pytest.raises(ValueError):
        await repo.undo_rejudge_columns(entry.id)  # type: ignore[arg-type]
    other = next(e for e in entries if e.row_id == mism_ok)
    await repo.reopen_image_review(mism_ok)  # 重审之后审核行又被改动过
    with pytest.raises(RejudgeUndoConflict):
        await repo.undo_rejudge_columns(other.id)  # type: ignore[arg-type]


async def test_stale_token_is_rejected_and_changed_rows_are_skipped(repo: Repository) -> None:
    hot = HotSettings()
    a = await _film(repo, "IMG-1", ["http://x/a.jpg"])
    row = await _row(repo, a, ImageReviewKind.LOW_RESOLUTION, [_cand("http://x/a.jpg", "primary", 800, 500, 0)])
    p = await preview(repo, RejudgeKind.IMAGE, hot)
    await repo.settle_image_review(row, ImageReviewResolution.KEPT)  # 预估之后行被人处理
    with pytest.raises(ValueError, match="预估已过期"):
        await run(repo, RejudgeKind.IMAGE, hot, token=p.token)
    assert await repo.list_rejudge_log() == ([], 0)


async def test_row_changed_between_judge_and_apply_is_skipped(repo: Repository) -> None:
    from amane.reviews.rejudge import service
    from amane.reviews.rejudge.protocol import RejudgeContext, RejudgeScope
    from amane.reviews.rejudge.registry import build_rejudger

    hot = HotSettings()
    a = await _film(repo, "IMG-1", ["http://x/a.jpg"])
    row = await _row(repo, a, ImageReviewKind.LOW_RESOLUTION, [_cand("http://x/a.jpg", "primary", 800, 500, 0)])
    rejudger = build_rejudger(RejudgeKind.IMAGE, repo, hot)
    assert rejudger is not None
    [verdict] = await service.judge_scope(rejudger, RejudgeScope())
    await repo.settle_image_review(row, ImageReviewResolution.KEPT)  # 判完到落库之间行变了
    applied = await rejudger.apply(verdict, RejudgeContext(repo=repo, hot=hot))
    assert not applied.applied
    kept = await repo.get_image_review(row)
    assert kept is not None and kept.resolution is ImageReviewResolution.KEPT


async def test_self_identifying_primary_withdraws_mismatch_and_local_differs(repo: Repository) -> None:
    hot = HotSettings()
    hot.scraping.keep_existing_images = False
    url = "https://pics.dmm.co.jp/mono/movie/adult/1stars813/1stars813pl.jpg"
    a = await _film(repo, "STARS-813", [url])
    mism = await _row(
        repo,
        a,
        ImageReviewKind.COVER_MISMATCH,
        [_cand(url, "primary", 800, 600, 0), _cand("http://x/o.jpg", "other", 800, 600, 30)],
    )
    local = await _row(
        repo,
        a,
        ImageReviewKind.LOCAL_DIFFERS,
        [_cand(url, "primary", 800, 600, 30), _cand("/lib/f.jpg", "local", 800, 600, 30)],
    )
    # 同样的待审, 主选网址不带本片番号: 保持
    other_url = "https://x.example/cover/abc.jpg"
    b = await _film(repo, "STARS-814", [other_url])
    keep = await _row(
        repo,
        b,
        ImageReviewKind.COVER_MISMATCH,
        [_cand(other_url, "primary", 800, 600, 0), _cand("http://x/o.jpg", "other", 800, 600, 30)],
    )
    p = await preview(repo, RejudgeKind.IMAGE, hot)
    assert outcome_of(p, mism) is RejudgeOutcome.WITHDRAW
    assert outcome_of(p, local) is RejudgeOutcome.WITHDRAW
    assert outcome_of(p, keep) is RejudgeOutcome.KEEP
