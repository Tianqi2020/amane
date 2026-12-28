"""(fork) 整理时把「两个都留」的第二份改成多版本名 (见 ``organize/multi_version.py``). 只读库与路径写法."""

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from ..db.models import DuplicateResolution
from ..organize.misfit import is_misfit
from ..organize.multi_version import VERSION_SEPARATOR, is_version_of, version_label
from ..organize.path_templates import resolve_companion_paths, resolve_paths
from ..parsing import media_file_info
from ..utils.path import path_key

if TYPE_CHECKING:
    from collections.abc import Sequence

    from ..db.models import Library, MediaFile, Metadata
    from ..db.repository import Repository
    from ..enums import ActorGender
    from ..organize.path_templates import ResolvedPaths
    from ..parsing import FileInfo


@dataclass(frozen=True)
class SecondCopy:
    paths: ResolvedPaths
    shares_nfo: bool
    """NFO 名不跟着视频走时, 第二份用的就是第一份那一个, 不改写."""


async def keep_both_approved(repo: Repository, media: MediaFile, other: MediaFile) -> bool:
    """两份里任一份在重复审核里对另一份选过「两个都留」."""
    assert media.id is not None and other.id is not None
    for blocked, kept in ((media.id, other.id), (other.id, media.id)):
        review = await repo.get_duplicate_review_by_media(blocked)
        if (
            review is not None
            and review.resolution is DuplicateResolution.KEEP_BOTH
            and kept in (review.approved_other_ids or [])
        ):
            return True
    return False


async def second_copy_paths(
    repo: Repository,
    media: MediaFile,
    metadata: Metadata,
    library: Library,
    paths: ResolvedPaths,
    *,
    file_info: FileInfo,
    safe_dirs: Sequence[Path] | None,
    actor_genders: dict[str, ActorGender],
) -> SecondCopy | None:
    """目标名字已经归同一部片的另一份文件时, 返回改用版本名的路径; 不适用返回 None (照原路径走, 撞名照旧记冲突).

    带链接模板的库不处理 (链接另有一套路径)."""
    if metadata.id is None or library.link_template:
        return None
    target = paths.video
    folder = path_key(target.parent)
    stem = target.stem
    siblings = [
        other
        for other in await repo.get_media_by_metadata_id(metadata.id)
        if other.id != media.id and path_key(Path(other.path).parent) == folder
    ]
    occupants = [o for o in siblings if Path(o.path).stem.casefold() == stem.casefold()]
    if not occupants:
        return None
    first = occupants[0]
    source = Path(media.path)
    if path_key(source.parent) == folder and is_version_of(source.stem, stem):
        name = source.stem  # 已经是版本名: 再整理时不改名
    else:
        approved = [await keep_both_approved(repo, media, o) for o in occupants]
        if not all(approved):
            return None
        taken = [
            Path(o.path).stem[len(stem) + len(VERSION_SEPARATOR) :]
            for o in siblings
            if is_version_of(Path(o.path).stem, stem)
        ]
        name = f"{stem}{VERSION_SEPARATOR}{version_label(media, first, taken, content_type=metadata.content_type)}"
    video = target.with_name(f"{name}{target.suffix}")
    renamed = resolve_companion_paths(
        library,
        metadata,
        video,
        file_info=file_info,
        safe_dirs=safe_dirs,
        actor_genders=actor_genders,
    )
    return SecondCopy(renamed, shares_nfo=renamed.nfo == paths.nfo)


def looks_same_file(media: MediaFile, other: MediaFile) -> bool:
    """大小一字节不差且时长一致 (1 秒内): 两份多半是同一个文件. 只看库里记的值, 不读盘."""
    if not media.size or media.size != other.size:
        return False
    return media.duration is not None and other.duration is not None and abs(media.duration - other.duration) <= 1


async def planned_video(repo: Repository, media: MediaFile, metadata: Metadata) -> Path | None:
    """整理这份文件时视频的目标路径 (与整理同一套去向与模板), 渲染不出返回 None."""
    library = await repo.get_library(media.library_id)
    if library is None or library.link_template:
        return None
    misfit = await repo.get_library(library.misfit_target_id) if library.misfit_target_id else None
    if misfit is not None and is_misfit(
        library.series_kind, metadata.series, active=await repo.series_active(metadata.series)
    ):
        target = misfit
    else:
        organize = await repo.get_library(library.organize_target_id) if library.organize_target_id else None
        target = organize or library
    source = Path(media.path)
    try:
        paths = resolve_paths(
            target,
            metadata,
            ext=source.suffix.lstrip("."),
            file_info=media_file_info(
                media.path, has_subtitle=media.has_subtitle, mosaic=media.mosaic, content_type=metadata.content_type
            ),
            source_path=source,
            safe_dirs=None,
            actor_genders=await repo.get_film_actor_genders(metadata),
        )
    except ValueError:
        return None
    return paths.video.with_name(f"{paths.video.stem}{source.suffix}")


async def keep_both_names(
    repo: Repository, media: MediaFile, other: MediaFile, metadata: Metadata
) -> tuple[str, str] | None:
    """选「两个都留」后两份各叫什么: (用原名的, 用版本名的). 两份去向不是同一个文件夹的同一个名字时返回 None (不会撞名).

    已经在目标位置的那份用原名; 都还没整理时, 放行的 ``media`` 会先整理、用原名.
    """
    mine = await planned_video(repo, media, metadata)
    theirs = await planned_video(repo, other, metadata)
    if mine is None or theirs is None:
        return None
    if path_key(mine.parent) != path_key(theirs.parent) or mine.stem.casefold() != theirs.stem.casefold():
        return None
    there = path_key(Path(other.path).parent) == path_key(theirs.parent) and (
        Path(other.path).stem.casefold() == theirs.stem.casefold()
    )
    first, second = (other, media) if there else (media, other)
    first_name, second_path = (theirs, mine) if there else (mine, theirs)
    label = version_label(second, first, content_type=metadata.content_type)
    return first_name.name, f"{second_path.stem}{VERSION_SEPARATOR}{label}{second_path.suffix}"
