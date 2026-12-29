"""浏览器测试用的待处理数据: 冲突审核页各分页各一条, 外加论坛链接与追踪. 由 ``scripts/e2e/seed.py`` 调用.

每条都挂在合成影片上, 番号见 ``REVIEWS``; 期望清单 (``manifest.json`` 的 ``reviews``) 与这里同源.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from sqlmodel import SQLModel, col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from amane.aggregate.unmask import UnmaskSpan, UnmaskStatus, original_sha256
from amane.db.forum_models import ForumLink, ForumResource, ForumTracking
from amane.db.models import (
    CostarRecord,
    CostarStatus,
    DuplicateReview,
    DuplicateReviewStatus,
    FacetDedupReview,
    FacetDedupSource,
    FacetDedupStatus,
    FacetKind,
    IdentityReview,
    IdentityReviewKind,
    IdentityReviewStatus,
    IdentityVerdict,
    ImageReview,
    ImageReviewKind,
    ImageReviewStatus,
    Library,
    MediaFile,
    Metadata,
    NfoFieldReview,
    NfoReviewStatus,
    SeriesFolderReview,
    SeriesFolderReviewStatus,
    UnmaskRecord,
)
from amane.enums import ForumSource, MetadataField
from amane.utils.path import path_key

#: 冲突审核页的分页 (地址里的 ``tab``) → 该分页待处理的番号; 系列、重复、身份三类挂在媒体库文件上. 分类重名不挂影片, 见 ``DEDUP_NAMES``.
REVIEWS: dict[str, str] = {
    "nfo": "ABC-002",
    "series": "XYZ-002",
    "duplicates": "XYZ-004",
    "identity": "XYZ-007",
    "costars": "ABC-009",
    "unmask": "ABC-010",
    "images": "ABC-011",
}
#: 分类重名待审的一组写法; 都是合成影片用到的制作商.
DEDUP_NAMES: tuple[str, str] = ("制作商 1", "制作商 2")
#: 论坛链接清单与追踪里的番号; 追踪的这部库里没有.
FORUM_NUMBER = "ABC-012"
TRACKED_NUMBER = "ABC-090"

_MASKED_TITLE = "催●の部屋"
_SERIES_FOLDER = "别的系列"


@dataclass(frozen=True)
class _Film:
    id: int
    file: MediaFile | None
    thumb: str


async def _films(session: AsyncSession, metadata_ids: dict[str, int]) -> dict[str, _Film]:
    out: dict[str, _Film] = {}
    for tab, number in REVIEWS.items():
        row = await session.get(Metadata, metadata_ids[number])
        file = (
            await session.exec(
                select(MediaFile).where(MediaFile.metadata_id == metadata_ids[number]).order_by(col(MediaFile.id))
            )
        ).first()
        if row is None or row.id is None:
            raise RuntimeError(f"影片未写入: {number}")
        out[tab] = _Film(id=row.id, file=file, thumb=row.thumb_urls[0] if row.thumb_urls else "")
    return out


def _file(film: _Film) -> tuple[int, MediaFile]:
    if film.file is None or film.file.id is None:
        raise RuntimeError(f"这类待处理要挂在有文件的影片上: {film.id}")
    return film.file.id, film.file


async def _place_series_file(session: AsyncSession, film: _Film) -> None:
    """按「系列 / 番号 / 视频」放这份文件: 处理时会重新核对它确实在名字对不上的系列文件夹里."""
    _, file = _file(film)
    library = await session.get(Library, file.library_id)
    if library is None:
        raise RuntimeError(f"文件没有所属的媒体库: {file.path}")
    source = Path(file.path)
    file.path = str(Path(library.path) / _SERIES_FOLDER / REVIEWS["series"] / source.name)
    file.path_key = path_key(file.path)
    session.add(file)


async def _place_duplicate(session: AsyncSession, film: _Film, media_dir: Path) -> MediaFile:
    """在磁盘上放好互为重复的两份文件: 处理时会核对两份都还在. 返回库里已有的那份."""
    _, file = _file(film)
    paths = [media_dir / name / f"{REVIEWS['duplicates']}.mp4" for name in ("新的", "已有")]
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"e2e")
    file.path = str(paths[0])
    file.path_key = path_key(file.path)
    other = MediaFile(
        library_id=file.library_id,
        path=str(paths[1]),
        path_key=path_key(paths[1]),
        metadata_id=film.id,
        status=file.status,
        number=file.number,
        size=file.size,
        duration=file.duration,
    )
    session.add_all([file, other])
    await session.flush()
    return other


def _review_rows(films: dict[str, _Film], existing: MediaFile) -> list[SQLModel]:
    series_file, _ = _file(films["series"])
    duplicate_file, duplicate = _file(films["duplicates"])
    identity_file, _ = _file(films["identity"])
    span = UnmaskSpan(
        start=1,
        end=2,
        masked="●",
        context=_MASKED_TITLE,
        status=UnmaskStatus.REVIEW,
        options=["眠", "淫"],
        scores={"眠": 0.86, "淫": 0.83},
    )
    return [
        NfoFieldReview(
            metadata_id=films["nfo"].id,
            field=MetadataField.TITLE,
            status=NfoReviewStatus.PENDING,
            nfo_value="旧 NFO 里的标题",
            online_value="网上的标题",
            evidence={"dmm": "网上的标题"},
            reason="两边写法不同",
        ),
        SeriesFolderReview(
            media_file_id=series_file,
            metadata_id=films["series"].id,
            folder_name=_SERIES_FOLDER,
            series="系列 1",
            studio="制作商 1",
            publisher="发行商 1",
            status=SeriesFolderReviewStatus.PENDING,
        ),
        DuplicateReview(
            media_file_id=duplicate_file,
            metadata_id=films["duplicates"].id,
            other_media_file_id=existing.id,
            path=duplicate.path,
            other_path=existing.path,
            status=DuplicateReviewStatus.PENDING,
        ),
        IdentityReview(
            media_file_id=identity_file,
            kind=IdentityReviewKind.DURATION,
            metadata_id=films["identity"].id,
            verdict=IdentityVerdict.DURATION,
            reason="实际片长与标称片长相差过大",
            file_duration=1800.0,
            status=IdentityReviewStatus.PENDING,
        ),
        FacetDedupReview(
            kind=FacetKind.STUDIO,
            names=list(DEDUP_NAMES),
            counts=dict.fromkeys(DEDUP_NAMES, 5),
            suggested_canonical=DEDUP_NAMES[0],
            confidence=0.6,
            reason="写法相近",
            source=FacetDedupSource.RULE,
            status=FacetDedupStatus.PENDING,
        ),
        CostarRecord(
            metadata_id=films["costars"].id,
            name="演员 Z",
            status=CostarStatus.PENDING,
            reason="single_source",
            sources=["javdb"],
            groups=["javdb"],
            written={"javdb": "演员 Z"},
        ),
        UnmaskRecord(
            metadata_id=films["unmask"].id,
            field=MetadataField.TITLE,
            original=_MASKED_TITLE,
            original_hash=original_sha256(_MASKED_TITLE)[:16],
            restored=_MASKED_TITLE,
            spans=[span.model_dump(mode="json")],
            pending=1,
        ),
        ImageReview(
            metadata_id=films["images"].id,
            kind=ImageReviewKind.COVER_MISMATCH,
            status=ImageReviewStatus.PENDING,
            candidates=[
                {"url": films["images"].thumb, "site": site, "role": role, "width": 800, "height": 538, "distance": 0}
                for site, role in (("dmm", "primary"), ("javdb", "other"))
            ],
            fingerprint="e2e",
            reason="各站封面差别太大",
        ),
    ]


def _forum_rows(now: datetime) -> list[SQLModel]:
    return [
        ForumResource(
            resource_id="e2e-1", number=FORUM_NUMBER, board_name="版块 1", title=f"{FORUM_NUMBER} 帖子", found_at=now
        ),
        ForumLink(
            number=FORUM_NUMBER,
            resource_id="e2e-1",
            source=ForumSource.ED2K_115_VIDEO.value,
            value=f"ed2k://|file|{FORUM_NUMBER}.mp4|1024|0123456789ABCDEF0123456789ABCDEF|/",
        ),
        ForumTracking(
            number=TRACKED_NUMBER,
            origin="manual",
            release_date=date(2024, 3, 1),
            added_at=now,
            next_search_at=now + timedelta(days=7),
            stop_after=now + timedelta(days=90),
        ),
    ]


async def add_reviews(session: AsyncSession, metadata_ids: dict[str, int], media_dir: Path) -> None:
    """``media_dir``: 放真实文件的目录 (重复影片一类要核对文件还在)."""
    films = await _films(session, metadata_ids)
    await _place_series_file(session, films["series"])
    existing = await _place_duplicate(session, films["duplicates"], media_dir)
    session.add_all([*_review_rows(films, existing), *_forum_rows(datetime.now(UTC))])
