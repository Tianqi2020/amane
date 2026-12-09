"""重新开始: 重提的刮削带 reimport_reset 标记, 本身不删审核行 (清行与解锁在刮削里, 见 tests/handlers/test_reimport_reset.py)."""

from pathlib import Path

import pytest

from amane.app.resume import restart_unfinished, snapshot_unfinished
from amane.db.models import (
    IdentityReviewStatus,
    IdentityVerdict,
    MetadataField,
    NfoFieldReview,
    NfoReviewStatus,
    TaskType,
)
from amane.db.repo_types import WriteMode
from amane.db.repository import Repository
from amane.handlers import ScrapePayload
from amane.scheduler.worker import AsyncWorker
from tests.api.test_task_resume import _restarted


@pytest.fixture(autouse=True)
def _no_claiming(monkeypatch: pytest.MonkeyPatch) -> None:
    """worker 不开认领循环: 否则排队的刮削会真的去联网."""
    monkeypatch.setattr(AsyncWorker, "start", lambda self: None)


async def _seed(repo: Repository, root: Path) -> tuple[int, int]:
    meta = await repo.upsert_metadata("IN-001")
    assert meta.id is not None
    await repo.update_metadata(meta.id, mode=WriteMode.MANUAL, title="a")
    lib = await repo.create_library(name="rc", path=str(root))
    assert lib.id is not None
    media = await repo.create_media_file(lib.id, path=str(root / "IN-001.mp4"))
    assert media.id is not None
    await repo.update_media_file(media.id, metadata_id=meta.id)
    await repo.replace_nfo_reviews(
        meta.id,
        [NfoFieldReview(metadata_id=0, field=MetadataField.TITLE, status=NfoReviewStatus.PENDING, nfo_value="a")],
    )
    await repo.hold_identity(
        media.id,
        meta.id,
        verdict=IdentityVerdict.NO,
        confidence=0.9,
        reason="r",
        file_duration=None,
        difference_reasons=[],
        differences=[],
    )
    await repo.create_task(TaskType.SCRAPE, {"number": "IN-001", "media_file_id": media.id, "legacy_nfo": True})
    return media.id, meta.id


async def _mark_pending(app) -> None:
    runtime = app.state.runtime
    runtime.resume_scope = await snapshot_unfinished(runtime.repo)
    runtime.resume_pending = True


def test_payload_flag_defaults_off_and_is_not_serialized() -> None:
    assert ScrapePayload.model_validate({"number": "A-1"}).reimport_reset is False
    assert "reimport_reset" not in ScrapePayload(number="A-1").model_dump(mode="json")
    assert ScrapePayload(number="A-1", reimport_reset=True).model_dump(mode="json")["reimport_reset"] is True


class TestRestartMarksScrapes:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_restart_flags_new_scrapes_and_deletes_no_review(self, tmp_path: Path):
        async with _restarted(tmp_path, "ask", seed=False) as (app, _client, _):
            repo: Repository = app.state.runtime.repo
            media_id, meta_id = await _seed(repo, tmp_path / "files")
            scope = await snapshot_unfinished(repo)
            outcome = await restart_unfinished(repo, scope)
            assert outcome.resubmitted_scrapes == 1
            assert "cleared_field_reviews" not in outcome.model_dump()
            new = [t for t in await repo.find_tasks() if (t.id or 0) > max(scope) and t.type is TaskType.SCRAPE]
            assert [t.payload["reimport_reset"] for t in new] == [True]
            assert new[0].payload["legacy_nfo"] is True
            # 审核行与身份待审原样, 清行是刮削的事.
            rows, _ = await repo.list_nfo_reviews(metadata_id=meta_id, limit=10)
            assert [row.review.status for row in rows] == [NfoReviewStatus.PENDING]
            review = await repo.get_identity_review_by_media(media_id)
            assert review is not None and review.status is IdentityReviewStatus.PENDING

    @pytest.mark.asyncio(loop_scope="function")
    async def test_api_restart_response_and_continue_carry_no_flag(self, tmp_path: Path):
        async with _restarted(tmp_path, "ask", seed=False) as (app, client, _):
            repo: Repository = app.state.runtime.repo
            await _seed(repo, tmp_path / "files")
            await _mark_pending(app)
            before = [t.payload for t in await repo.find_tasks()]
            resp = await client.post("tasks/resume", json={"action": "continue"})
            assert resp.status_code == 200
            assert "cleared_field_reviews" not in resp.json()
            assert [t.payload for t in await repo.find_tasks()] == before
            assert all("reimport_reset" not in payload for payload in before)
            await _mark_pending(app)
            resp = await client.post("tasks/resume", json={"action": "restart"})
            assert resp.status_code == 200
            assert "cleared_field_reviews" not in resp.json()
            flagged = [t for t in await repo.find_tasks() if (t.payload or {}).get("reimport_reset")]
            assert len(flagged) == 1
