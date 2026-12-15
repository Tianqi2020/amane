"""视频身份待审重审: 片长 / 旧 NFO 部分 (演员库别名放行) / 站级需重刮; 不排整理."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings
from amane.db.models import (
    IdentityResolution,
    IdentityReviewKind,
    IdentityReviewStatus,
    IdentityVerdict,
)
from amane.reviews.rejudge.protocol import RejudgeKind, RejudgeOutcome

from .helpers import assert_no_forbidden_tasks, outcome_of, preview, run

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio


async def _file(repo: Repository, number: str, *, runtime: int | None, duration: float | None) -> tuple[int, int]:
    meta = await repo.upsert_metadata(number, title="标题", runtime=runtime)
    assert meta.id is not None
    library = await repo.create_library(name=f"lib-{number}", path=f"/lib-{number}")
    assert library.id is not None
    media = await repo.create_media_file(
        library_id=library.id, path=f"/lib-{number}/{number}.mp4", metadata_id=meta.id, duration=duration
    )
    assert media.id is not None
    return media.id, meta.id


async def _duration_review(repo: Repository, media_id: int, meta_id: int, *, nfo: int, actual: int) -> int:
    """按当时的标称片长 ``nfo`` 走真实路径建出片长待审 (之后测试再改影片的标称片长)."""
    await repo.upsert_metadata(await _number(repo, meta_id), runtime=nfo)
    await repo.sync_duration_review(meta_id, tolerance_percent=10.0, tolerance_minutes=5.0)
    review = await repo.get_identity_review_by_media(media_id, IdentityReviewKind.DURATION)
    assert review is not None and review.id is not None
    return review.id


async def _number(repo: Repository, meta_id: int) -> str:
    meta = await repo.get_metadata(meta_id)
    assert meta is not None
    return meta.number


async def test_duration_rejudge_withdraws_matching_and_keeps_mismatch(repo: Repository) -> None:
    hot = HotSettings()
    # 现在标称 120 分钟, 文件 119 分钟: 相符 -> 撤回
    ok_media, ok_meta = await _file(repo, "DUR-1", runtime=120, duration=119 * 60.0)
    ok = await _duration_review(repo, ok_media, ok_meta, nfo=90, actual=119)
    await repo.upsert_metadata("DUR-1", runtime=120)  # 标称后来改成 120: 现在相符
    # 标称 60, 文件 120: 仍不符, 且与记录一致 -> 保持
    bad_media, bad_meta = await _file(repo, "DUR-2", runtime=60, duration=120 * 60.0)
    bad = await _duration_review(repo, bad_media, bad_meta, nfo=60, actual=120)
    # 标称缺失 (后来被清空): 判不了 -> 保持
    na_media, na_meta = await _file(repo, "DUR-3", runtime=None, duration=120 * 60.0)
    na = await _duration_review(repo, na_media, na_meta, nfo=60, actual=120)
    await repo.upsert_metadata("DUR-3", runtime=0)  # 标称后来缺失: 判不了
    # 数字变了 (标称 60 -> 70, 记录写的是 60): 改写
    chg_media, chg_meta = await _file(repo, "DUR-4", runtime=70, duration=200 * 60.0)
    chg = await _duration_review(repo, chg_media, chg_meta, nfo=60, actual=200)
    await repo.upsert_metadata("DUR-4", runtime=70)  # 标称改成 70: 数字变了

    p = await preview(repo, RejudgeKind.IDENTITY, hot)
    assert outcome_of(p, ok) is RejudgeOutcome.WITHDRAW
    assert outcome_of(p, bad) is RejudgeOutcome.KEEP
    assert outcome_of(p, na) is RejudgeOutcome.KEEP
    assert outcome_of(p, chg) is RejudgeOutcome.RETAG
    assert (await repo.get_identity_review(ok)).status is IdentityReviewStatus.PENDING  # type: ignore[union-attr]

    result = await run(repo, RejudgeKind.IDENTITY, hot, token=p.token)
    assert result.applied == {"withdraw": 1, "retag": 1}
    done = await repo.get_identity_review(ok)
    assert done is not None
    assert (done.status, done.resolution, done.verdict) == (
        IdentityReviewStatus.RESOLVED,
        IdentityResolution.RECHECKED,
        None,
    )
    assert done.prior_findings and done.prior_findings[0]["verdict"] == "duration"  # 旧结论进 prior_findings
    changed = await repo.get_identity_review(chg)
    assert changed is not None
    assert changed.status is IdentityReviewStatus.PENDING and "70" in changed.reason
    await assert_no_forbidden_tasks(repo)

    # 撤销 -> 回到待审并恢复旧结论
    [entry] = [e for e in (await repo.list_rejudge_log(kind="identity"))[0] if e.row_id == ok]
    await repo.undo_rejudge_columns(entry.id)  # type: ignore[arg-type]
    back = await repo.get_identity_review(ok)
    assert back is not None
    assert back.status is IdentityReviewStatus.PENDING and back.verdict is IdentityVerdict.DURATION
    assert "标称 90" in back.reason  # 旧结论原样恢复


async def _nfo_review(
    repo: Repository, media_id: int, meta_id: int, *, reasons: list[str], differences: list[dict[str, object]]
) -> int:
    review = await repo.hold_identity(
        media_id,
        meta_id,
        verdict=IdentityVerdict.UNAVAILABLE,
        confidence=None,
        reason="没有大模型",
        file_duration=None,
        difference_reasons=reasons,
        differences=differences,
    )
    assert review.id is not None
    return review.id


def _context(field: str, value: object) -> dict[str, object]:
    return {"field": field, "nfo": value, "online": value, "context": True}


async def test_nfo_part_cleared_when_actor_library_now_links_the_names(repo: Repository) -> None:
    hot = HotSettings()
    media, meta = await _file(repo, "NFO-1", runtime=120, duration=None)
    # 旧 NFO 写旧艺名, 网上写新艺名; 日期 / 时长 / 片商一致. 演员库里旧艺名现在是新艺名的别名.
    await repo.upsert_metadata("SEED-1", actors=["新艺名"])
    [actor] = await repo.get_actors_by_names(["新艺名"])
    assert actor.id is not None
    await repo.add_actor_alias(actor.id, "旧艺名")
    differences = [
        {"field": "actors", "nfo": ["旧艺名"], "online": ["新艺名"]},
        _context("title", "标题"),
        _context("release", "2020-01-01"),
        _context("runtime", 120),
        _context("studio", "片商"),
        _context("publisher", "发行"),
    ]
    review = await _nfo_review(repo, media, meta, reasons=["actors_disjoint"], differences=differences)
    # 差别仍然很大 (演员库里没有别名): 另一部 -> 要大模型
    media2, meta2 = await _file(repo, "NFO-2", runtime=120, duration=None)
    still = await _nfo_review(
        repo,
        media2,
        meta2,
        reasons=["actors_disjoint"],
        differences=[{"field": "actors", "nfo": ["甲"], "online": ["乙"]}, *differences[1:]],
    )
    p = await preview(repo, RejudgeKind.IDENTITY, hot)
    assert outcome_of(p, review) is RejudgeOutcome.AUTO
    assert outcome_of(p, still) is RejudgeOutcome.NEEDS_MODEL
    result = await run(repo, RejudgeKind.IDENTITY, hot)
    assert result.applied == {"auto": 1}
    done = await repo.get_identity_review(review)
    assert done is not None and done.resolution is IdentityResolution.RECHECKED
    await assert_no_forbidden_tasks(repo)


async def test_site_level_and_incomplete_rows_need_rescrape(repo: Repository) -> None:
    media, meta = await _file(repo, "SITE-1", runtime=120, duration=None)
    site_row = await repo.hold_identity(
        media,
        meta,
        verdict=IdentityVerdict.UNDECIDED,
        confidence=None,
        reason="站级",
        file_duration=None,
        difference_reasons=["source_conflict"],
        differences=[{"field": "release", "site": "dmm", "nfo": None, "online": "2020-01-01"}],
    )
    media2, meta2 = await _file(repo, "SITE-2", runtime=120, duration=None)
    old = await _nfo_review(
        repo, media2, meta2, reasons=["multiple_fields"], differences=[{"field": "release", "nfo": "a", "online": "b"}]
    )
    assert site_row.id is not None
    p = await preview(repo, RejudgeKind.IDENTITY)
    assert outcome_of(p, site_row.id) is RejudgeOutcome.NEEDS_RESCRAPE
    assert outcome_of(p, old) is RejudgeOutcome.NEEDS_RESCRAPE
    # 默认不排重刮; 勾选后排 (不整理)
    result = await run(repo, RejudgeKind.IDENTITY)
    assert result.follow_up_task_ids == [] and not result.applied
    result = await run(repo, RejudgeKind.IDENTITY, rescrape_needed=True)
    assert len(result.follow_up_task_ids) == 2
    await assert_no_forbidden_tasks(repo)
