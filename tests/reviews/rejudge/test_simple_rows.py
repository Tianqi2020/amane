"""系列文件夹 / 重复影片 / 演员字段 / 落盘前确认组合重审."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings
from amane.db.models import (
    ActorFieldReviewKind,
    ActorFieldReviewStatus,
    DuplicateResolution,
    DuplicateReviewStatus,
    ImageReviewKind,
    SeriesFolderReviewStatus,
)
from amane.db.repos.actor_field_reviews import ActorFieldReviewDraft
from amane.reviews.rejudge.protocol import RejudgeKind, RejudgeOutcome

from .helpers import assert_no_forbidden_tasks, outcome_of, preview, run

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio


async def test_series_folder_withdraws_when_series_now_matches(repo: Repository, tmp_path: Path) -> None:
    meta = await repo.upsert_metadata("SF-1", title="标题", series="新系列", raw={"dmm": {"series": "新系列"}})
    assert meta.id is not None
    library = await repo.create_library(name="lib", path=str(tmp_path))
    assert library.id is not None
    media = await repo.create_media_file(library_id=library.id, path=str(tmp_path / "其他系列" / "SF-1" / "SF-1.mp4"))
    assert media.id is not None
    review = await repo.hold_series_folder(media.id, meta.id, "其他系列", "新系列", None, None)
    assert review.id is not None
    p = await preview(repo, RejudgeKind.SERIES_FOLDER)
    assert outcome_of(p, review.id) is RejudgeOutcome.KEEP
    await repo.upsert_metadata("SF-1", series="其他系列", raw={"dmm": {"series": "其他系列"}})
    p = await preview(repo, RejudgeKind.SERIES_FOLDER)
    assert outcome_of(p, review.id) is RejudgeOutcome.WITHDRAW
    await run(repo, RejudgeKind.SERIES_FOLDER, token=p.token)
    row = await repo.get_series_folder_review(review.id)
    assert row is not None and row.status is SeriesFolderReviewStatus.RESOLVED
    await assert_no_forbidden_tasks(repo)
    [entry] = (await repo.list_rejudge_log(kind="series_folder"))[0]
    await repo.undo_rejudge_columns(entry.id)  # type: ignore[arg-type]
    back = await repo.get_series_folder_review(review.id)
    assert back is not None and back.status is SeriesFolderReviewStatus.PENDING


async def test_duplicate_withdraws_when_other_file_gone(repo: Repository) -> None:
    meta = await repo.upsert_metadata("DU-1", title="标题")
    assert meta.id is not None
    library = await repo.create_library(name="lib", path="/lib-du")
    assert library.id is not None
    mine = await repo.create_media_file(library_id=library.id, path="/lib-du/in/DU-1.mp4", metadata_id=meta.id)
    other = await repo.create_media_file(library_id=library.id, path="/lib-du/DU-1.mp4", metadata_id=meta.id)
    assert mine.id is not None and other.id is not None
    review = await repo.hold_duplicate(mine.id, other.id, meta.id, mine.path, other.path)
    assert review.id is not None
    p = await preview(repo, RejudgeKind.DUPLICATE)
    assert outcome_of(p, review.id) is RejudgeOutcome.KEEP
    await repo.delete_media_file(other.id)
    p = await preview(repo, RejudgeKind.DUPLICATE)
    assert outcome_of(p, review.id) is RejudgeOutcome.WITHDRAW
    await run(repo, RejudgeKind.DUPLICATE, token=p.token)
    row = await repo.get_duplicate_review(review.id)
    assert row is not None
    assert (row.status, row.resolution) == (DuplicateReviewStatus.RESOLVED, DuplicateResolution.SOURCE_CHANGED)
    await assert_no_forbidden_tasks(repo)


async def test_actor_field_and_unresolved_combo(repo: Repository) -> None:
    await repo.upsert_metadata("AF-1", actors=["某人"])
    [actor] = await repo.get_actors_by_names(["某人"])
    assert actor.id is not None
    await repo.replace_actor_field_reviews(
        actor.id,
        [
            ActorFieldReviewDraft("source:ghost", ActorFieldReviewKind.SUSPECT, {}, None, "疑似错人"),
            ActorFieldReviewDraft(
                "birthday", ActorFieldReviewKind.CONFLICT, {"1990-01-01": ["a"], "1991-01-01": ["b"]}, None, "冲突"
            ),
        ],
    )
    # 封面待审也进组合
    meta = await repo.upsert_metadata("IMG-9", thumb_urls=["http://x/a.jpg"])
    assert meta.id is not None
    from amane.db.repos import ImageFinding

    cand = {"url": "http://x/a.jpg", "site": "s", "role": "primary", "width": 800, "height": 500, "distance": 0}
    await repo.replace_image_reviews(
        meta.id, [ImageFinding(ImageReviewKind.LOW_RESOLUTION, "r", [cand])], checked=[ImageReviewKind.LOW_RESOLUTION]
    )
    p = await preview(repo, RejudgeKind.ACTOR_FIELD)
    assert p.total == 2 and p.counts["withdraw"] == 2  # 演员资料里没有这些站的快照
    combo = await preview(repo, RejudgeKind.UNRESOLVED, HotSettings())
    assert combo.total >= 3
    result = await run(repo, RejudgeKind.UNRESOLVED, HotSettings(), token=combo.token)
    assert sum(result.applied.values()) >= 2
    rows, _ = await repo.page_image_reviews(status=None)
    assert rows
    await assert_no_forbidden_tasks(repo)
    pending = await repo.list_actor_field_reviews(status=ActorFieldReviewStatus.PENDING)
    assert pending is not None
