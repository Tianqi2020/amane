"""重新开始: 清掉一定会重新读旧 NFO 的重刮范围内上一轮的字段审核并解锁, 身份待审与人工结论保留."""

from pathlib import Path

import pytest

from amane.app import resume
from amane.app.resume import restart_unfinished, snapshot_unfinished
from amane.db.models import (
    IdentityResolution,
    IdentityReviewStatus,
    IdentityVerdict,
    MediaFileStatus,
    MetadataField,
    NfoFieldReview,
    NfoReviewChoice,
    NfoReviewStatus,
    TaskStatus,
    TaskType,
)
from amane.db.repo_types import WriteMode
from amane.db.repository import Repository
from amane.handlers.identity import identity_gate
from amane.scheduler.worker import AsyncWorker
from tests.api.test_task_resume import _restarted


@pytest.fixture(autouse=True)
def _no_claiming(monkeypatch: pytest.MonkeyPatch) -> None:
    """worker 不开认领循环: 否则排队的刮削会真的去联网."""
    monkeypatch.setattr(AsyncWorker, "start", lambda self: None)


def _review(
    field: MetadataField, status: NfoReviewStatus, choice: NfoReviewChoice | None = None, **values: str
) -> NfoFieldReview:
    return NfoFieldReview(
        metadata_id=0,
        field=field,
        status=status,
        choice=choice,
        nfo_value=values.get("nfo", "a"),
        online_value=values.get("online", "b"),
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


async def _seed_movie(repo: Repository, lib_id: int, root: Path, key: str, *, title: str = "a") -> tuple[int, int]:
    """一部带审核的片: title 待审 (沿用旧 NFO, 锁 + 来源旧 NFO), plot 大模型选网上 (锁), studio 人工 (锁); 身份待审."""
    number = f"{key.upper()}-001"
    meta = await repo.upsert_metadata(number, raw={"nfo": {"title": "旧"}})
    assert meta.id is not None
    await repo.update_metadata(
        meta.id,
        mode=WriteMode.MANUAL,
        title=title,
        plot="b",
        studio="s",
        user_rating=8.0,
        field_sources={"title": "local_nfo"},
    )
    media = await repo.create_media_file(lib_id, path=str(root / f"{number}.mp4"))
    assert media.id is not None
    await repo.update_media_file(media.id, metadata_id=meta.id)
    await repo.replace_nfo_reviews(
        meta.id,
        [
            _review(MetadataField.TITLE, NfoReviewStatus.PENDING),
            _review(MetadataField.PLOT, NfoReviewStatus.LLM, NfoReviewChoice.ONLINE),
            _review(MetadataField.STUDIO, NfoReviewStatus.MANUAL, NfoReviewChoice.NFO),
        ],
    )
    await _hold(repo, media.id, meta.id)
    return media.id, meta.id


def _id(task) -> int:
    assert task.id is not None
    return task.id


async def _statuses(repo: Repository, meta_id: int) -> set[NfoReviewStatus]:
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta_id, limit=50)
    return {row.review.status for row in rows}


async def _restart(repo: Repository, **kwargs: bool) -> resume.ResumeOutcome:
    return await restart_unfinished(repo, await snapshot_unfinished(repo), **kwargs)


async def _locked(repo: Repository, meta_id: int) -> list[str]:
    meta = await repo.get_metadata(meta_id)
    assert meta is not None
    return list(meta.locked_fields)


class TestRestartClearsReviews:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_legacy_nfo_scrape_clears_unlocks_and_keeps_the_rest(self, tmp_path: Path):
        async with _restarted(tmp_path, "ask", seed=False) as (app, _client, _):
            repo: Repository = app.state.runtime.repo
            lib = await repo.create_library(name="rc", path=str(tmp_path / "files"))
            assert lib.id is not None
            media_id, meta_id = await _seed_movie(repo, lib.id, tmp_path / "files", "in")
            out_media, out_meta = await _seed_movie(repo, lib.id, tmp_path / "files", "out")
            await repo.create_task(TaskType.SCRAPE, {"number": "IN-001", "media_file_id": media_id, "legacy_nfo": True})
            outcome = await _restart(repo)
            assert outcome.cleared_field_reviews == 2  # 待审 + 大模型; 人工的保留
            assert await _statuses(repo, meta_id) == {NfoReviewStatus.MANUAL}
            # 来自导入的锁解开, 人工写入的 studio 保持锁定.
            assert await _locked(repo, meta_id) == ["studio"]
            # 身份待审不删: 暂扣保持到重新判定.
            media = (await repo.list_media_files(ids=[media_id], limit=None))[0]
            assert await identity_gate(repo, media) is not None
            meta = await repo.get_metadata(meta_id)
            assert meta is not None
            assert meta.raw == {"nfo": {"title": "旧"}}
            assert meta.user_rating == 8.0
            assert meta.title == "a"
            # 没有排队刮削的片原样.
            assert len(await _statuses(repo, out_meta)) == 3
            assert sorted(await _locked(repo, out_meta)) == ["plot", "studio", "title"]
            out_review = await repo.get_identity_review_by_media(out_media)
            assert out_review is not None and out_review.status is IdentityReviewStatus.PENDING

    @pytest.mark.asyncio(loop_scope="function")
    async def test_value_changed_after_import_stays_locked(self, tmp_path: Path):
        async with _restarted(tmp_path, "ask", seed=False) as (app, _client, _):
            repo: Repository = app.state.runtime.repo
            lib = await repo.create_library(name="rc", path=str(tmp_path / "files"))
            assert lib.id is not None
            # title 与待审记录里的旧 NFO 值不同: 导入之后被人改过, 拿不准, 保持锁定.
            media_id, meta_id = await _seed_movie(repo, lib.id, tmp_path / "files", "in", title="手改")
            await repo.create_task(TaskType.SCRAPE, {"number": "IN-001", "media_file_id": media_id, "legacy_nfo": True})
            await _restart(repo)
            assert await _statuses(repo, meta_id) == {NfoReviewStatus.MANUAL}
            assert sorted(await _locked(repo, meta_id)) == ["studio", "title"]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_scrapes_that_may_not_read_legacy_nfo_clear_nothing(self, tmp_path: Path):
        async with _restarted(tmp_path, "ask", seed=False) as (app, _client, _):
            repo: Repository = app.state.runtime.repo
            root = tmp_path / "files"
            lib = await repo.create_library(name="rc", path=str(root))
            assert lib.id is not None
            plain_media, plain_meta = await _seed_movie(repo, lib.id, root, "plain")
            number_media, number_meta = await _seed_movie(repo, lib.id, root, "number")
            refresh_media, refresh_meta = await _seed_movie(repo, lib.id, root, "refresh")
            await repo.create_task(TaskType.SCRAPE, {"number": "PLAIN-001", "media_file_id": plain_media})
            # 只按番号 (没有文件) 的刮削, 即便载荷带 legacy_nfo 也不读旧 NFO.
            await repo.create_task(TaskType.SCRAPE, {"number": "NUMBER-001"})
            # 刷新派生的刮削: 刷新覆盖该文件, 派生载荷不带 legacy_nfo.
            await repo.update_media_file(refresh_media, status=MediaFileStatus.PENDING)
            await repo.create_task(TaskType.REFRESH, {"library_id": lib.id})
            await repo.create_task(TaskType.SCRAPE, {"number": "REFRESH-001", "media_file_id": refresh_media})
            assert number_media  # 该文件没有排队刮削
            outcome = await _restart(repo)
            assert outcome.cleared_field_reviews == 0
            for meta_id in (plain_meta, number_meta, refresh_meta):
                assert len(await _statuses(repo, meta_id)) == 3
                assert sorted(await _locked(repo, meta_id)) == ["plot", "studio", "title"]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_auto_on_scrape_covers_plain_scrape_with_file(self, tmp_path: Path):
        async with _restarted(tmp_path, "ask", seed=False) as (app, _client, _):
            repo: Repository = app.state.runtime.repo
            lib = await repo.create_library(name="rc", path=str(tmp_path / "files"))
            assert lib.id is not None
            media_id, meta_id = await _seed_movie(repo, lib.id, tmp_path / "files", "in")
            await repo.create_task(TaskType.SCRAPE, {"number": "IN-001", "media_file_id": media_id})
            outcome = await _restart(repo, auto_on_scrape=True)
            assert outcome.cleared_field_reviews == 2
            assert await _statuses(repo, meta_id) == {NfoReviewStatus.MANUAL}

    @pytest.mark.asyncio(loop_scope="function")
    async def test_cancel_failure_leaves_reviews_and_old_tasks(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        async with _restarted(tmp_path, "ask", seed=False) as (app, _client, _):
            repo: Repository = app.state.runtime.repo
            lib = await repo.create_library(name="rc", path=str(tmp_path / "files"))
            assert lib.id is not None
            media_id, meta_id = await _seed_movie(repo, lib.id, tmp_path / "files", "in")
            old = await repo.create_task(
                TaskType.SCRAPE, {"number": "IN-001", "media_file_id": media_id, "legacy_nfo": True}
            )
            scope = await snapshot_unfinished(repo)
            real_cancel = resume._cancel
            calls: list[int] = []

            async def failing_cancel(repo_: Repository, tasks):
                calls.append(len(tasks))
                if len(calls) == 1:
                    raise RuntimeError("boom")
                return await real_cancel(repo_, tasks)

            monkeypatch.setattr(resume, "_cancel", failing_cancel)
            with pytest.raises(RuntimeError):
                await restart_unfinished(repo, scope)
            assert len(await _statuses(repo, meta_id)) == 3
            assert sorted(await _locked(repo, meta_id)) == ["plot", "studio", "title"]
            assert (await repo.find_tasks(task_ids=[_id(old)]))[0].status is TaskStatus.QUEUED

    @pytest.mark.asyncio(loop_scope="function")
    async def test_clearing_failure_only_warns(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        async with _restarted(tmp_path, "ask", seed=False) as (app, _client, _):
            repo: Repository = app.state.runtime.repo
            lib = await repo.create_library(name="rc", path=str(tmp_path / "files"))
            assert lib.id is not None
            media_id, meta_id = await _seed_movie(repo, lib.id, tmp_path / "files", "in")
            old = await repo.create_task(
                TaskType.SCRAPE, {"number": "IN-001", "media_file_id": media_id, "legacy_nfo": True}
            )

            async def failing(_ids):
                raise RuntimeError("boom")

            monkeypatch.setattr(repo, "clear_stale_field_reviews", failing)
            outcome = await _restart(repo)
            assert outcome.cleared_field_reviews == 0
            assert outcome.cancelled == 1 and outcome.resubmitted_scrapes == 1  # 任务照常重排
            assert (await repo.find_tasks(task_ids=[_id(old)]))[0].status is not TaskStatus.QUEUED
            assert len(await _statuses(repo, meta_id)) == 3

    @pytest.mark.asyncio(loop_scope="function")
    async def test_api_restart_reports_count_and_continue_clears_nothing(self, tmp_path: Path):
        async with _restarted(tmp_path, "ask", seed=False) as (app, client, _):
            repo: Repository = app.state.runtime.repo
            lib = await repo.create_library(name="rc", path=str(tmp_path / "files"))
            assert lib.id is not None
            media_id, meta_id = await _seed_movie(repo, lib.id, tmp_path / "files", "in")
            await repo.create_task(TaskType.SCRAPE, {"number": "IN-001", "media_file_id": media_id, "legacy_nfo": True})
            runtime = app.state.runtime
            runtime.resume_scope = await snapshot_unfinished(repo)
            runtime.resume_pending = True
            resp = await client.post("tasks/resume", json={"action": "continue"})
            assert resp.status_code == 200
            assert resp.json()["cleared_field_reviews"] == 0
            assert "cleared_identity_reviews" not in resp.json()
            assert len(await _statuses(repo, meta_id)) == 3
            runtime.resume_pending = True
            resp = await client.post("tasks/resume", json={"action": "restart"})
            assert resp.status_code == 200
            assert resp.json()["cleared_field_reviews"] == 2
            assert await _statuses(repo, meta_id) == {NfoReviewStatus.MANUAL}
            review = await repo.get_identity_review_by_media(media_id)
            assert review is not None and review.status is IdentityReviewStatus.PENDING
            assert review.resolution is not IdentityResolution.CONFIRMED
