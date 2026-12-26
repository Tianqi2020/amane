"""(整批审查 建议改 10) 中字判定规则升版后, 启动时对存量字幕排一次只读重判: 读字幕正文、写库, 不动媒体库, 不排「更新文件标记」."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings
from amane.db.models import TaskStatus, TaskType
from amane.handlers._common import register_media_file
from amane.handlers.models import VideoInfoBackfillPayload
from amane.handlers.video_info_backfill import VideoInfoBackfillHandler, queue_subtitle_rejudge
from amane.parsing.subtitle_language import SUBTITLE_RULE_VERSION

if TYPE_CHECKING:
    from amane.db.models import MediaFile
    from amane.db.repository import Repository

_CHINESE = "\n".join(
    f"{i}\n00:00:{i:02d},000 --> 00:00:{i:02d},900\n你们这样说让她还没什么办法吗\n" for i in range(1, 30)
)


async def _media(repo: Repository, root: Path, name: str, *, subtitle: bool = True, version: int = 5) -> MediaFile:
    """登记一个视频, 再把它的判定记录改成旧规则版本判的「不是中文」."""
    library = await repo.create_library(name=name, path=str(root / name), subtitle_extensions=[".srt"])
    video = root / name / f"{name}.mp4"
    video.parent.mkdir(parents=True)
    video.write_bytes(b"x")
    if subtitle:
        video.with_suffix(".srt").write_text(_CHINESE, encoding="utf-8")
    assert library.id is not None
    media = await register_media_file(repo, library.id, video, library=library)
    assert media.id is not None and media.subtitle_judgement is not None
    old = {**media.subtitle_judgement, "rule_version": version, "outcome": "other", "chinese": False}
    if not subtitle:
        old["outcome"] = "none"
        del old["match_version"]
    updated = await repo.update_media_file(media.id, chinese_subtitle=False, subtitle_judgement=old)
    assert updated is not None
    return updated


@pytest.mark.asyncio
async def test_old_verdicts_are_judged_again_without_touching_the_library(repo: Repository, tmp_path: Path) -> None:
    media = await _media(repo, tmp_path, "AAA-001")
    await _media(repo, tmp_path, "AAA-002", subtitle=False)  # 没有字幕: 关联规则放宽过, 再找一遍
    before = {p: p.stat().st_mtime_ns for p in (tmp_path / "AAA-001").rglob("*")}

    task = await queue_subtitle_rejudge(repo)
    assert task is not None and task.priority == -1
    payload = VideoInfoBackfillPayload.model_validate(task.payload)
    assert payload.subtitles_only is True
    assert await queue_subtitle_rejudge(repo) is None  # 已在排队

    done = await VideoInfoBackfillHandler(repo, HotSettings()).handle(payload)
    assert done.success and done.result is not None
    assert (done.result.total, done.result.subtitles_judged, done.result.subtitles_changed) == (2, 1, 1)
    assert media.id is not None
    after = await repo.get_media_file(media.id)
    assert after is not None and after.has_subtitle is True and after.subtitle_judgement is not None
    assert after.subtitle_judgement["rule_version"] == SUBTITLE_RULE_VERSION
    assert {p: p.stat().st_mtime_ns for p in (tmp_path / "AAA-001").rglob("*")} == before
    assert await repo.count_tasks(task_types=[TaskType.FILE_MARKS, TaskType.NFO_FIELD_SYNC, TaskType.ORGANIZE]) == 0

    assert task.id is not None
    await repo.fail_task(task.id, error="x")
    assert await queue_subtitle_rejudge(repo) is None  # 都是现行版本判的: 不再排


@pytest.mark.asyncio
async def test_unreachable_subtitles_keep_the_old_verdict(repo: Repository, tmp_path: Path) -> None:
    """网络盘没连上时字幕看着像「没了」: 不改库里的结论, 下次启动再试 (真删了的由扫描媒体库更新)."""
    media = await _media(repo, tmp_path, "AAA-001")
    (tmp_path / "AAA-001").rename(tmp_path / "offline")
    done = await VideoInfoBackfillHandler(repo, HotSettings()).handle(VideoInfoBackfillPayload(subtitles_only=True))
    assert done.success and done.result is not None and done.result.unreadable == 1
    assert media.id is not None
    after = await repo.get_media_file(media.id)
    assert after is not None and after.subtitle_judgement == media.subtitle_judgement
    assert await queue_subtitle_rejudge(repo) is not None
    assert await repo.count_tasks(task_types=[TaskType.VIDEO_INFO_BACKFILL], statuses=[TaskStatus.QUEUED]) == 1


@pytest.mark.asyncio
async def test_subtitle_with_maker_prefix_is_found_again(repo: Repository, tmp_path: Path) -> None:
    """旧规则记成没有字幕的: 文件夹里只有这一部正片, 字幕名只多了厂商数字前缀."""
    media = await _media(repo, tmp_path, "AIAV-579", subtitle=False)
    (tmp_path / "AIAV-579" / "36AIAV-579.srt").write_text(_CHINESE, encoding="utf-8")

    done = await VideoInfoBackfillHandler(repo, HotSettings()).handle(VideoInfoBackfillPayload(subtitles_only=True))

    assert done.result is not None and done.result.subtitles_changed == 1
    assert media.id is not None
    after = await repo.get_media_file(media.id)
    assert after is not None and after.has_external_subtitle and after.has_subtitle
    assert await queue_subtitle_rejudge(repo) is None
