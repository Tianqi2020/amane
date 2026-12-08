"""整理前的系列文件夹校验: 「系列 / 番号 / 视频」布局下, 文件夹名与条目系列不一致时暂不整理."""

from pathlib import Path
from typing import TYPE_CHECKING

from ..db.models import Metadata, SeriesFolderResolution, SeriesFolderReviewStatus
from ..organize.series_folder import folder_key, folder_matches, is_exempt_folder, series_folder_of
from ..organize.template import UNKNOWN_FIELD

if TYPE_CHECKING:
    from ..db.models import MediaFile
    from ..db.repository import Repository


def folder_name_for(metadata: Metadata) -> str | None:
    """条目对应的系列文件夹名: 系列, 制作商, 发行商里第一个非空值; 都为空返回 None."""
    for value in (metadata.series, metadata.studio, metadata.publisher):
        if value is not None and value.strip():
            return value.strip()
    return None


def mismatched_folder(video: Path, metadata: Metadata, library_root: Path) -> str | None:
    """不一致时返回系列文件夹名; 不适用校验 / 豁免 / 一致时返回 None. 不看已批准的记录.

    系列为空时, 整理模板会把系列写成 ``UNKNOWN_FIELD``, 同名文件夹也算一致.
    """
    folder = series_folder_of(video, metadata.number, library_root)
    if folder is None or is_exempt_folder(folder):
        return None
    candidates = [metadata.series, metadata.studio, metadata.publisher]
    if not (metadata.series or "").strip():
        candidates.append(UNKNOWN_FIELD)
    if folder_matches(folder, candidates):
        return None
    return folder


async def series_folder_gate(repo: Repository, media_file: MediaFile, metadata: Metadata, library_root: Path) -> bool:
    """True 表示可以整理. 不一致且未获批准时记下待确认项并返回 False.

    之前拦下的文件在系列改对后再整理, 记录随之记为 ``SOURCE_CHANGED``;
    「以新系列为准」只对批准时的 ``folder_name_for`` 值有效, 它再变就重新拦下.
    """
    assert media_file.id is not None and metadata.id is not None
    folder = mismatched_folder(Path(media_file.path), metadata, library_root)
    review = await repo.get_series_folder_review_by_media(media_file.id)
    if folder is None:
        if review is not None and review.status is SeriesFolderReviewStatus.PENDING:
            assert review.id is not None
            await repo.resolve_series_folder(review.id, SeriesFolderResolution.SOURCE_CHANGED)
        return True
    name = folder_name_for(metadata)
    if (
        review is not None
        and review.status is SeriesFolderReviewStatus.RESOLVED
        and review.resolution is SeriesFolderResolution.ACCEPT_NEW
        and review.approved_series is not None
        and name is not None
        and folder_key(review.approved_series) == folder_key(name)
    ):
        return True
    await repo.hold_series_folder(
        media_file.id, metadata.id, folder, metadata.series, metadata.studio, metadata.publisher
    )
    return False
