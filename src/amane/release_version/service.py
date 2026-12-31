"""(fork) 版本识别与来源追溯共用的读库部分: 用户文件的事实."""

from collections.abc import Collection
from pathlib import PurePath

from ..db.models import MediaFile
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
