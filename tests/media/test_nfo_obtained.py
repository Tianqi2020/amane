"""写进媒体库的 NFO 副本只带真拿到的图片 / 预告片网址 (``localized_names.nfo.nfo_view`` + ``media/nfo_obtained.py``)."""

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


@pytest.mark.parametrize(
    ("desc", "fields", "rows", "kinds", "expected"),
    [
        (
            "没下到的网址去掉, 下到的留着; 内部地址 (裁出的海报) 原样留着",
            {"poster_urls": [CROPPED, DEAD], "thumb_urls": [DEAD, LIVE]},
            {LIVE: {}},
            ALL_KINDS,
            {"poster_urls": [CROPPED], "thumb_urls": [LIVE]},
        ),
        (
            "认成占位图的资源行不算拿到",
            {"thumb_urls": [PLACEHOLDER, LIVE]},
            {PLACEHOLDER: {"placeholder": {"rule": "hash"}}, LIVE: {}},
            ALL_KINDS,
            {"thumb_urls": [LIVE]},
        ),
        (
            "一张都没下到: 列表为空, NFO 不写这一项",
            {"thumb_urls": [DEAD], "trailer_urls": [TRAILER]},
            {},
            ALL_KINDS,
            {"thumb_urls": [], "trailer_urls": []},
        ),
        (
            "不下载的种类: 地址本身就是成果, 照写",
            {"thumb_urls": [DEAD], "trailer_urls": [TRAILER]},
            {},
            (DownloadableResource.poster,),
            {"thumb_urls": [DEAD], "trailer_urls": [TRAILER]},
        ),
        (
            "没传下载种类 (旧调用): 副本与库里一致",
            {"thumb_urls": [DEAD]},
            {},
            (),
            {"thumb_urls": [DEAD]},
        ),
    ],
)
@pytest.mark.asyncio
async def test_nfo_view_keeps_only_obtained_urls(
    repo: Repository,
    desc: str,
    fields: dict[str, list[str]],
    rows: dict[str, dict[str, object]],
    kinds: tuple[DownloadableResource, ...],
    expected: dict[str, list[str]],
) -> None:
    meta = await repo.upsert_metadata("ABC-001", title="タイトル", **fields)  # type: ignore[arg-type]
    await _rows(repo, rows)
    view = await nfo_view(repo, HotSettings().name_zh, meta, None, kinds)
    for column, urls in expected.items():
        assert list(getattr(view.metadata, column) or []) == urls, desc
    # 库里那一行不变 (数据层留着全部地址).
    for column, urls in fields.items():
        assert list(getattr(meta, column) or []) == urls, desc
    unchanged = all(list(getattr(meta, c) or []) == u for c, u in expected.items())
    assert (view.metadata is meta) is unchanged, desc


@pytest.mark.asyncio
async def test_basis_follows_the_obtained_copy(repo: Repository) -> None:
    """NFO 依据与过期检查用同一份副本: 写出的 <cover> 与依据里的封面网址一致, 没下到的不计."""
    meta = await repo.upsert_metadata("ABC-002", title="タイトル", thumb_urls=[DEAD, LIVE])
    await _rows(repo, {LIVE: {}})
    view = await nfo_view(repo, HotSettings().name_zh, meta, None, ALL_KINDS)
    assert basis_field_values(view.metadata)["thumb_urls"] == LIVE
    assert basis_field_values(meta)["thumb_urls"] == DEAD
