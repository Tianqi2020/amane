"""(fork) 版本识别与来源追溯共用的读库部分: 用户文件的事实."""

from pathlib import PurePath

from ..db.repository import Repository
from .detect import FileFacts


async def load_file_facts(repo: Repository, metadata_id: int) -> FileFacts:
    """影片绑定的第一个读得到时长的文件 (多段取整份合计, 同 ``copy_duration``); 都读不到时长时取第一个文件的分辨率与文件名."""
    first: FileFacts | None = None
    for media in await repo.get_media_by_metadata_id(metadata_id):
        if media.id is None:
            continue
        name = PurePath(media.path).name if media.path else None
        seconds = await repo.copy_duration(media.id)
        facts = FileFacts(seconds=seconds or None, height=media.video_height, name=name)
        if seconds:
            return facts
        first = first or facts
    return first or FileFacts()
