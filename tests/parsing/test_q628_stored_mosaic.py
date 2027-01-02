"""Q628 (A-37): 记进库的马赛克标记写入时就分好, 读的一方不再改判."""

from datetime import UTC, datetime

import pytest

from amane.db.models import MediaFile
from amane.handlers import rule_targets
from amane.organize.duplicates import DuplicateVersion as V
from amane.organize.duplicates import file_version
from amane.parsing import ContentType, Mosaic, file_phase_from_path, media_file_info, summarize_file_phases


@pytest.mark.parametrize(
    ("path", "stored"),
    [
        ("/lib/ABC-123-无码.mp4", "cracked"),
        ("/lib/无码/ABC-123.mp4", "cracked"),
        ("/lib/ABC-123-无码流出.mp4", "uncensored"),
        ("/lib/无码流出/ABC-123-无码.mp4", "uncensored"),
        ("/lib/ABC-123-无码流出破解.mp4", "cracked"),
        ("/lib/HEYZO-1234-无码.mp4", "uncensored"),
    ],
)
def test_q628_ingested_mosaic_is_classified(path, stored):
    """入库路径 (不经版本文件夹的整理) 就记对."""
    assert file_phase_from_path(path)["mosaic"] == stored


def test_q628_stored_uncensored_on_censored_number_is_uncensored_leak():
    media = MediaFile(id=1, path="/lib/ABC-123.mp4", path_key="a", library_id=1, mosaic=Mosaic.UNCENSORED)
    assert file_version(media, ContentType.CENSORED, disk=False).version is V.UNCENSORED
    info = media_file_info(media.path, has_subtitle=False, mosaic=media.mosaic, content_type=ContentType.CENSORED)
    assert info.mosaic is Mosaic.UNCENSORED
    summary = summarize_file_phases(
        [{"mosaic": Mosaic.UNCENSORED, "has_subtitle": False, "definition": None}], ContentType.CENSORED
    )
    assert summary.mosaics == (Mosaic.UNCENSORED,)


class _Repo:
    def __init__(self, files: list[MediaFile]) -> None:
        self.files = files
        self.saved: dict[int, Mosaic] = {}

    async def list_media_files(self, **filters: object) -> list[MediaFile]:
        return self.files

    async def update_media_file(self, media_id: int, *, mosaic: Mosaic) -> None:
        self.saved[media_id] = mosaic


@pytest.mark.asyncio
async def test_q628_rule_rewrites_old_plain_uncensored_marks():
    """旧规则记下的有码「无码」改记破解; 路径写着无码流出的与生效后新记的不动."""
    old, new = datetime(2026, 12, 1, tzinfo=UTC), datetime(2027, 2, 1, tzinfo=UTC)
    files = [
        MediaFile(id=i, path=path, path_key=path, library_id=1, mosaic=Mosaic.UNCENSORED, created_at=at)
        for i, (path, at) in enumerate(
            [("/lib/ABC-1.mp4", old), ("/lib/无码流出/ABC-2.mp4", old), ("/lib/ABC-3.mp4", new)], 1
        )
    ]
    repo = _Repo(files)
    action = getattr(rule_targets, "ACTOR_ACTIONS", {}).get("b0102-plain-uncensored-mosaic")
    if action is not None:
        await action(repo)  # type: ignore[arg-type]
    assert repo.saved == {1: Mosaic.CRACKED}
