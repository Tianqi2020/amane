"""(fork) 版本识别与来源追溯共用的读库部分: 用户文件的事实."""

from collections.abc import Collection
from pathlib import PurePath

from ..db.models import IdentityReviewKind, IdentityReviewStatus, MediaFile
from ..db.repository import Repository
from .detect import FileFacts


async def load_file_facts(repo: Repository, metadata_id: int) -> FileFacts:
    """影片绑定的第一个读得到时长的文件 (多段取整份合计, 同 ``copy_duration``); 都读不到时长时取第一个文件的分辨率与文件名."""
    first: FileFacts | None = None
    for media in await repo.get_media_by_metadata_id(metadata_id):
        if media.id is None:
            continue
        facts = _facts(media, await repo.copy_duration(media.id))
        if facts.seconds:
            return facts
        first = first or facts
    return first or FileFacts()


async def load_file_facts_many(repo: Repository, metadata_ids: Collection[int]) -> dict[int, FileFacts]:
    """``load_file_facts`` 的批量版 (一批影片只查一次库); 没有绑定文件的影片不出现."""
    out: dict[int, FileFacts] = {}
    for metadata_id, rows in (await repo.bound_media_durations(metadata_ids)).items():
        facts = [_facts(media, seconds) for media, seconds in rows]
        out[metadata_id] = next((f for f in facts if f.seconds), facts[0])
    return out


def _facts(media: MediaFile, seconds: float | None) -> FileFacts:
    name = PurePath(media.path).name if media.path else None
    return FileFacts(seconds=seconds or None, height=media.video_height, name=name)


async def pending_duration_review(repo: Repository, metadata_id: int) -> bool:
    """这部片有没有待处理的「片长不符」审核: 有的话版次冲突不另建待审 (同一件事不问两遍)."""
    return any(
        r.kind == IdentityReviewKind.DURATION and r.status == IdentityReviewStatus.PENDING
        for r in await repo.list_identity_reviews_of_metadata(metadata_id)
    )


async def edition_conflict_answered(repo: Repository, metadata_id: int) -> bool:
    """版次冲突待审不用建: 用户手动选过版本, 或已有待处理的「片长不符」审核."""
    if await repo.get_release_version_choice(metadata_id) is not None:
        return True
    return await pending_duration_review(repo, metadata_id)
