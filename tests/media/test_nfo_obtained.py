"""写进媒体库的 NFO 副本里图片 / 预告片网址的取舍 (``localized_names.nfo.nfo_view`` + ``media/nfo_obtained.py``):
复制进库路径的种类不写网址, 只下载的种类只写拿到的."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings
from amane.db.models import Resource
from amane.enums import DownloadableResource
from amane.localized_names.nfo import nfo_view
from amane.media.nfo import basis_field_values

if TYPE_CHECKING:
    from amane.db.repository import Repository

LIVE = "https://img.test/live.jpg"
DEAD = "https://img.test/dead.jpg"
PLACEHOLDER = "https://img.test/now-printing.jpg"
CROPPED = "/api/resources/0123abcd"
TRAILER = "https://video.test/sample.mp4"
ALL_KINDS = tuple(DownloadableResource)


async def _rows(repo: Repository, rows: dict[str, dict[str, object]]) -> None:
    async with repo._session() as session:
        for index, (url, meta) in enumerate(rows.items()):
            session.add(Resource(url=url, file_path=f"aa/{index:04d}.jpg", meta=dict(meta)))
        await session.commit()


NONE: tuple[DownloadableResource, ...] = ()
TRAILER_ONLY = (DownloadableResource.trailer,)


@pytest.mark.parametrize(
    ("desc", "fields", "rows", "kinds", "local", "expected"),
    [
        (
            "只下载不复制: 没下到的网址去掉, 下到的留着; 内部地址 (裁出的海报) 原样留着",
            {"poster_urls": [CROPPED, DEAD], "thumb_urls": [DEAD, LIVE]},
            {LIVE: {}},
            ALL_KINDS,
            NONE,
            {"poster_urls": [CROPPED], "thumb_urls": [LIVE]},
        ),
        (
            "认成占位图的资源行不算拿到",
            {"thumb_urls": [PLACEHOLDER, LIVE]},
            {PLACEHOLDER: {"placeholder": {"rule": "hash"}}, LIVE: {}},
            ALL_KINDS,
            NONE,
            {"thumb_urls": [LIVE]},
        ),
        (
            "一张都没下到: 列表为空, NFO 不写这一项",
            {"thumb_urls": [DEAD], "trailer_urls": [TRAILER]},
            {},
            ALL_KINDS,
            NONE,
            {"thumb_urls": [], "trailer_urls": []},
        ),
        (
            "复制进库路径的种类: 下到了也不写网址 (文件就在 NFO 旁边), 内部地址照留",
            {"poster_urls": [CROPPED, LIVE], "thumb_urls": [LIVE], "trailer_urls": [TRAILER]},
            {LIVE: {}, TRAILER: {}},
            ALL_KINDS,
            ALL_KINDS,
            {"poster_urls": [CROPPED], "thumb_urls": [], "trailer_urls": []},
        ),
        (
            "只复制预告片: 预告片不写网址, 封面按拿到的写",
            {"thumb_urls": [DEAD, LIVE], "trailer_urls": [TRAILER]},
            {LIVE: {}, TRAILER: {}},
            ALL_KINDS,
            TRAILER_ONLY,
            {"thumb_urls": [LIVE], "trailer_urls": []},
        ),
        (
            "复制但设置里不下载 (整理时现场取): 同样不写网址",
            {"trailer_urls": [TRAILER]},
            {},
            NONE,
            TRAILER_ONLY,
            {"trailer_urls": []},
        ),
        (
            "既不下载也不复制的种类: 地址本身就是成果, 照写",
            {"thumb_urls": [DEAD], "trailer_urls": [TRAILER]},
            {},
            (DownloadableResource.poster,),
            NONE,
            {"thumb_urls": [DEAD], "trailer_urls": [TRAILER]},
        ),
        (
            "都没传 (旧调用): 副本与库里一致",
            {"thumb_urls": [DEAD]},
            {},
            NONE,
            NONE,
            {"thumb_urls": [DEAD]},
        ),
    ],
)
@pytest.mark.asyncio
async def test_nfo_view_url_choice(
    repo: Repository,
    desc: str,
    fields: dict[str, list[str]],
    rows: dict[str, dict[str, object]],
    kinds: tuple[DownloadableResource, ...],
    local: tuple[DownloadableResource, ...],
    expected: dict[str, list[str]],
) -> None:
    meta = await repo.upsert_metadata("ABC-001", title="タイトル", **fields)  # type: ignore[arg-type]
    await _rows(repo, rows)
    view = await nfo_view(repo, HotSettings().name_zh, meta, None, kinds, local)
    for column, urls in expected.items():
        assert list(getattr(view.metadata, column) or []) == urls, desc
    # 库里那一行不变 (数据层留着全部地址).
    for column, urls in fields.items():
        assert list(getattr(meta, column) or []) == urls, desc
    unchanged = all(list(getattr(meta, c) or []) == u for c, u in expected.items())
    assert (view.metadata is meta) is unchanged, desc


@pytest.mark.asyncio
async def test_basis_follows_the_obtained_copy(repo: Repository) -> None:
    """NFO 依据与过期检查用同一份副本: 写出的 <cover> / <trailer> 与依据一致, 没下到的、复制进库路径的都不计."""
    meta = await repo.upsert_metadata("ABC-002", title="タイトル", thumb_urls=[DEAD, LIVE], trailer_urls=[TRAILER])
    await _rows(repo, {LIVE: {}, TRAILER: {}})
    view = await nfo_view(repo, HotSettings().name_zh, meta, None, ALL_KINDS, TRAILER_ONLY)
    assert basis_field_values(view.metadata)["thumb_urls"] == LIVE
    assert basis_field_values(view.metadata)["trailer_urls"] is None
    assert basis_field_values(meta)["thumb_urls"] == DEAD
