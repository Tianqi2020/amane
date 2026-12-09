"""重新开始: 清掉本次重刮范围内上一轮的字段 / 身份审核, 保留人工结论与其余数据."""

from pathlib import Path

import pytest
from sqlmodel import col, select

from amane.app.resume import restart_unfinished, snapshot_unfinished
from amane.db.models import (
    IdentityResolution,
    IdentityReview,
    IdentityReviewStatus,
    IdentityVerdict,
    MetadataField,
    NfoFieldReview,
    NfoReviewChoice,
    NfoReviewStatus,
    TaskType,
)
from amane.db.repo_types import WriteMode
from amane.db.repository import Repository
from amane.scheduler.worker import AsyncWorker
from tests.api.test_task_resume import _restarted


@pytest.fixture(autouse=True)
def _no_claiming(monkeypatch: pytest.MonkeyPatch) -> None:
    """worker 不开认领循环: 否则排队的刮削会真的去联网."""
    monkeypatch.setattr(AsyncWorker, "start", lambda self: None)


def _field_review(field: MetadataField, status: NfoReviewStatus) -> NfoFieldReview:
    return NfoFieldReview(
        metadata_id=0,
        field=field,
        status=status,
        choice=NfoReviewChoice.NFO if status is NfoReviewStatus.MANUAL else None,
        nfo_value="a",
        online_value="b",
    )


async def _hold(repo: Repository, media_id: int, meta_id: int) -> None:
    await repo.hold_identity(
        media_id,
        meta_id,
        verdict=IdentityVerdict.NO,
        confidence=0.9,
        reason="r",
        file_duration=None,
        difference_reasons=[],
        differences=[{"field": "actors", "nfo": ["甲"], "online": ["乙"]}],
    )


async def _seed_reviews(repo: Repository, root: Path) -> dict[str, int]:
    """in: 有排队刮削的影片; out: 没有排队刮削的影片. 两边都有待审 / 大模型 / 人工字段审核与身份待审."""
    lib = await repo.create_library(name="rc", path=str(root))
    assert lib.id is not None
    ids: dict[str, int] = {}
    for key in ("in", "out", "confirmed"):
        number = f"{key.upper()}-001"
        meta = await repo.upsert_metadata(number, title="标题", raw={"nfo": {"title": "旧"}})
        assert meta.id is not None
        await repo.update_metadata(meta.id, mode=WriteMode.MANUAL, user_rating=8.0)
        media = await repo.create_media_file(lib.id, path=str(root / f"{number}.mp4"))
        assert media.id is not None
        await repo.update_media_file(media.id, metadata_id=meta.id)
        await repo.replace_nfo_reviews(
            meta.id,
            [
                _field_review(MetadataField.TITLE, NfoReviewStatus.PENDING),
                _field_review(MetadataField.PLOT, NfoReviewStatus.LLM),
                _field_review(MetadataField.STUDIO, NfoReviewStatus.MANUAL),
            ],
        )
        await _hold(repo, media.id, meta.id)
        ids[f"{key}_media"], ids[f"{key}_meta"] = media.id, meta.id
    review = await repo.get_identity_review_by_media(ids["confirmed_media"])
    assert review is not None and review.id is not None
    await repo.resolve_identity(review.id, IdentityResolution.CONFIRMED)
    for key in ("in", "confirmed"):
        await repo.create_task(TaskType.SCRAPE, {"number": f"{key.upper()}-001", "media_file_id": ids[f"{key}_media"]})
    return ids


async def _mark_pending(app) -> None:
    """播种发生在启动之后: 把现有排队任务收进快照并进入「等待决定」."""
    runtime = app.state.runtime
    runtime.resume_scope = await snapshot_unfinished(runtime.repo)
    runtime.resume_pending = True


async def _statuses(repo: Repository, meta_id: int) -> set[NfoReviewStatus]:
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta_id, limit=50)
    return {row.review.status for row in rows}


class TestRestartClearsReviews:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_clears_only_scope_and_keeps_manual(self, tmp_path: Path):
        async with _restarted(tmp_path, "ask", seed=False) as (app, _client, _):
            repo: Repository = app.state.runtime.repo
            ids = await _seed_reviews(repo, tmp_path / "files")
            scope = await snapshot_unfinished(repo)
            outcome = await restart_unfinished(repo, scope)
            # 范围内: in + confirmed 各 2 条 (待审 + 大模型); 人工的保留.
            assert outcome.cleared_field_reviews == 4
            assert outcome.cleared_identity_reviews == 1  # in 的待审; confirmed 已处理, 保留
            assert await _statuses(repo, ids["in_meta"]) == {NfoReviewStatus.MANUAL}
            assert await _statuses(repo, ids["confirmed_meta"]) == {NfoReviewStatus.MANUAL}
            # 范围外: 原样.
            assert await _statuses(repo, ids["out_meta"]) == {
                NfoReviewStatus.PENDING,
                NfoReviewStatus.LLM,
                NfoReviewStatus.MANUAL,
            }
            out_review = await repo.get_identity_review_by_media(ids["out_media"])
            assert out_review is not None and out_review.status is IdentityReviewStatus.PENDING
            confirmed = await repo.get_identity_review_by_media(ids["confirmed_media"])
            assert confirmed is not None and confirmed.resolution is IdentityResolution.CONFIRMED

    @pytest.mark.asyncio(loop_scope="function")
    async def test_identity_hold_is_lifted_and_data_untouched(self, tmp_path: Path):
        from amane.handlers.identity import identity_gate

        async with _restarted(tmp_path, "ask", seed=False) as (app, _client, _):
            repo: Repository = app.state.runtime.repo
            ids = await _seed_reviews(repo, tmp_path / "files")
            media = (await repo.list_media_files(ids=[ids["in_media"]], limit=None))[0]
            assert await identity_gate(repo, media) is not None
            await restart_unfinished(repo, await snapshot_unfinished(repo))
            assert await identity_gate(repo, media) is None  # 删掉待审即解除暂扣
            meta = await repo.get_metadata(ids["in_meta"])
            assert meta is not None
            assert meta.raw == {"nfo": {"title": "旧"}}
            assert meta.user_rating == 8.0
            assert meta.title == "标题"

    @pytest.mark.asyncio(loop_scope="function")
    async def test_api_continue_clears_nothing(self, tmp_path: Path):
        async with _restarted(tmp_path, "ask", seed=False) as (app, client, _):
            repo: Repository = app.state.runtime.repo
            ids = await _seed_reviews(repo, tmp_path / "files")
            await _mark_pending(app)
            resp = await client.post("tasks/resume", json={"action": "continue"})
            assert resp.status_code == 200
            assert resp.json()["cleared_field_reviews"] == 0
            assert resp.json()["cleared_identity_reviews"] == 0
            assert len(await _statuses(repo, ids["in_meta"])) == 3

    @pytest.mark.asyncio(loop_scope="function")
    async def test_api_restart_reports_counts(self, tmp_path: Path):
        async with _restarted(tmp_path, "ask", seed=False) as (app, client, _):
            repo: Repository = app.state.runtime.repo
            ids = await _seed_reviews(repo, tmp_path / "files")
            await _mark_pending(app)
            resp = await client.post("tasks/resume", json={"action": "restart"})
            assert resp.status_code == 200
            body = resp.json()
            assert body["cleared_field_reviews"] == 4
            assert body["cleared_identity_reviews"] == 1
            async with repo._session() as session:
                left = (await session.exec(select(IdentityReview).where(col(IdentityReview.status) == "pending"))).all()
            assert [r.media_file_id for r in left] == [ids["out_media"]]
