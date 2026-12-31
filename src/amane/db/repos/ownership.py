"""(fork) 「拥有」的判定 (用户 12-28): 有在库视频 (``MediaFile`` 关联到影片), 或有资料且 115 上有视频或压缩包; 弃置的也算.

JavLibrary 同步与系列部数「N/X」的 N 共用, 只在这里写查询.

115 上的番号与片库写法不同 (多了门店码 ``24VDD-177`` 对 ``VDD-177``, 补零 ``AV-066`` 对 ``AV-66``) 时按同一部片认,
那个写法本身就是片库另一部片的除外."""

import re
from collections.abc import Collection

from sqlalchemy import and_, func, or_
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlmodel.sql.expression import SelectOfScalar

from ...crawlers.parsing import fold_number, prefix_digits
from ..cloud115_models import Cloud115File
from ..models import MediaFile, Metadata
from ..sql_casefold import folded as folded_sql  # (fork)
from .base import chunks

__all__ = ["owned_by_number", "owned_evidence"]

#: 算「115 上有云端数据」的文件类别 (值同 ``cloud115.classify.Cloud115Category``).
_CLOUD_CATEGORIES = ("video", "archive")

#: (fork, Q477) 摄像机原始文件与 AVCHD 流文件: 不算视频 (不进整理清单), 但番号取自上级文件夹时算「115 上有云端数据」;
#: 从文件名取的号不认 (``00001.MTS`` / ``175_0001`` 这类会认出不存在的番号).
_STREAM_SUFFIXES = ("%.mts", "%.m2t", "%.mxf")

#: 末尾编号的前导零.
_PADDING = re.compile(r"(?<!\d)0+(?=\d+$)")


def _unpadded(key: str) -> str:
    return _PADDING.sub("", key)


async def owned_evidence(
    session: AsyncSession,
    *,
    metadata_ids: Collection[int] | None = None,
    cloud_keys: Collection[str] | None = None,
) -> tuple[set[int], set[str]]:
    """(有在库视频的影片 id, 115 上有视频或压缩包的番号比对键). 给出 ``metadata_ids`` / ``cloud_keys`` 时只查这些 (分批), 缺省全部.

    115 侧「生效番号」即 ``match_key``; 手动认领成空串 (不是影片) 的不算. 115 上有而片库没有资料的番号不算拥有, 由调用方按片库条目取用.
    返回的键里还有写法不同但认作同一部的片库番号键 (见模块说明)."""
    videos = select(col(MediaFile.metadata_id)).where(col(MediaFile.metadata_id).is_not(None))
    cloud = select(col(Cloud115File.match_key)).where(
        col(Cloud115File.is_dir).is_(False),
        or_(
            col(Cloud115File.category).in_(_CLOUD_CATEGORIES),
            and_(
                col(Cloud115File.category) == "other",
                or_(*(col(Cloud115File.name).ilike(suffix) for suffix in _STREAM_SUFFIXES)),
                or_(
                    col(Cloud115File.number_from) == "folder", func.coalesce(col(Cloud115File.manual_number), "") != ""
                ),
            ),
        ),
        col(Cloud115File.match_key).is_not(None),
        or_(col(Cloud115File.manual_number).is_(None), col(Cloud115File.manual_number) != ""),
    )
    video_stmts = (
        [videos]
        if metadata_ids is None
        else [videos.where(col(MediaFile.metadata_id).in_(part)) for part in chunks(list(metadata_ids))]
    )
    cloud_stmts = (
        [cloud]
        if cloud_keys is None
        else [cloud.where(col(Cloud115File.match_key).in_(part)) for part in chunks(list(cloud_keys))]
    )
    with_video: set[int] = set()
    on_cloud: set[str] = set()
    for stmt in video_stmts:
        with_video.update(i for i in (await session.exec(stmt)).all() if i is not None)
    for stmt in cloud_stmts:
        on_cloud.update(k for k in (await session.exec(stmt)).all() if k)
    missing = None if cloud_keys is None else set(cloud_keys) - on_cloud
    if missing is None or missing:
        on_cloud |= await _written_differently(session, cloud, missing)
    return with_video, on_cloud


async def library_numbers(session: AsyncSession) -> dict[str, list[str]]:
    """库里的番号按 ``fold_number`` 归组 (折叠后的串 -> 库里的写法). 页面抄来的番号要和这里比:
    短横线位置可能和库里不同, 拿写法去查索引拼不全. 只读番号一列, 一次调用读一次."""
    out: dict[str, list[str]] = {}
    for number in (await session.exec(select(col(Metadata.number)))).all():
        out.setdefault(fold_number(number), []).append(number)
    return out


async def _written_differently(
    session: AsyncSession, cloud: SelectOfScalar[str | None], wanted: set[str] | None
) -> set[str]:
    """``wanted`` (缺省全部片库番号键) 里, 115 上以别的写法存在的那些."""
    from ...cloud115.classify import same_film  # classify 反过来引用本包, 顶层导入成环

    library = set(await library_numbers(session))
    buckets: dict[tuple[str, int], list[str]] = {}
    for key in set((await session.exec(cloud.distinct())).all()):
        if key and key not in library and (bucket := prefix_digits(key)) is not None:
            buckets.setdefault(bucket, []).append(_unpadded(key))
    found: set[str] = set()
    for key in library if wanted is None else wanted:
        bucket = prefix_digits(key)
        if bucket is not None and any(same_film(_unpadded(key), other) for other in buckets.get(bucket, ())):
            found.add(key)
    return found


async def owned_by_number(session: AsyncSession, folded: str) -> bool:
    """这一个番号 (``fold_key``) 现在是否拥有; 口径同 ``owned_evidence``."""
    number = func.replace(func.replace(folded_sql(col(Metadata.number), folded), "-", ""), " ", "")
    ids = [i for i in (await session.exec(select(col(Metadata.id)).where(number == folded))).all() if i is not None]
    if not ids:
        return False
    with_video, on_cloud = await owned_evidence(session, metadata_ids=ids, cloud_keys=[folded])
    return bool(with_video) or folded in on_cloud
