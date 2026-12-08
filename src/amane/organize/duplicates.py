"""重复影片的判定规则: 同一条目下, 版本相同的两个文件互为重复. 规则只在这一处."""

from collections.abc import Mapping
from pathlib import Path

from ..db.models import MediaFile
from ..parsing import ContentType, MosaicNature, mosaic_nature, parse_file_info
from ..utils.path import existing_disk_path


def _same_physical_file(left: Path, right: Path) -> bool:
    """硬链接与符号链接指向同一个文件; 任一侧读不到时按不同文件处理."""
    try:
        return (existing_disk_path(left) or left).samefile(existing_disk_path(right) or right)
    except OSError:
        return False


def file_version(
    media: MediaFile,
    content_type: ContentType | None,
    library_versions: Mapping[int, MosaicNature | None] | None = None,
) -> MosaicNature | None:
    """文件的版本 (马赛克性质): 文件自己带标记时照 ``mosaic_nature``, 否则取所在库的 ``default_mosaic``, 库也没设就自动识别."""
    if media.mosaic is None and library_versions is not None:
        library_version = library_versions.get(media.library_id)
        if library_version is not None:
            return library_version
    return mosaic_nature(media.mosaic, content_type)


def are_duplicates(
    left: MediaFile,
    right: MediaFile,
    content_type: ContentType | None,
    library_versions: Mapping[int, MosaicNature | None] | None = None,
) -> bool:
    """两个文件是否互为重复. ``content_type`` 取自它们共同绑定的条目, ``library_versions`` 是各库的本库版本.

    - 绑定同一个条目.
    - 版本相同 (``file_version``: 有码 / 无码 / 破解 / 流出各算一个版本, 两侧都为空也相同).
    - 分段相容: 分集相等, 或任一侧不分段 (整片与分段算重复, CD1 与 CD2 不算).
    - 同一物理文件 (硬链接 / 符号链接) 不算重复.

    中文字幕与分辨率不区分版本. 读取磁盘只有同一文件的判定.
    """
    if left.id == right.id or left.metadata_id is None or left.metadata_id != right.metadata_id:
        return False
    if file_version(left, content_type, library_versions) != file_version(right, content_type, library_versions):
        return False
    left_cd = parse_file_info(path=Path(left.path)).cd
    right_cd = parse_file_info(path=Path(right.path)).cd
    if left_cd is not None and right_cd is not None and left_cd != right_cd:
        return False
    return not _same_physical_file(Path(left.path), Path(right.path))
