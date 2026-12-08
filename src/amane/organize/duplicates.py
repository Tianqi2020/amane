"""重复影片的判定规则: 同一条目下, 版本相同的两个文件互为重复. 规则只在这一处."""

from pathlib import Path

from ..db.models import MediaFile
from ..parsing import ContentType, mosaic_nature, parse_file_info
from ..utils.path import existing_disk_path


def _same_physical_file(left: Path, right: Path) -> bool:
    """硬链接与符号链接指向同一个文件; 任一侧读不到时按不同文件处理."""
    try:
        return (existing_disk_path(left) or left).samefile(existing_disk_path(right) or right)
    except OSError:
        return False


def are_duplicates(left: MediaFile, right: MediaFile, content_type: ContentType | None) -> bool:
    """两个文件是否互为重复. ``content_type`` 取自它们共同绑定的条目.

    - 绑定同一个条目.
    - 马赛克性质相同 (``mosaic_nature``: 有码 / 无码 / 破解 / 流出各算一个版本, 两侧都为空也相同).
    - 分段相容: 分集相等, 或任一侧不分段 (整片与分段算重复, CD1 与 CD2 不算).
    - 同一物理文件 (硬链接 / 符号链接) 不算重复.

    中文字幕与分辨率不区分版本. 读取磁盘只有同一文件的判定.
    """
    if left.id == right.id or left.metadata_id is None or left.metadata_id != right.metadata_id:
        return False
    if mosaic_nature(left.mosaic, content_type) != mosaic_nature(right.mosaic, content_type):
        return False
    left_cd = parse_file_info(path=Path(left.path)).cd
    right_cd = parse_file_info(path=Path(right.path)).cd
    if left_cd is not None and right_cd is not None and left_cd != right_cd:
        return False
    return not _same_physical_file(Path(left.path), Path(right.path))
