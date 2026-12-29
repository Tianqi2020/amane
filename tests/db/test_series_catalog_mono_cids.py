"""(fork) 系列清单里可直接开 DVD 页的商品编号: 只认本体行、DMM 列出的通販商品."""

import pytest

from amane.crawlers.models import SeriesWork
from amane.db.models import SeriesWorkKind
from amane.db.repository import Repository

from .test_series_catalogs import _link

_DVD_COVER = "https://pics.dmm.co.jp/mono/movie/adult/24vdd001/24vdd001pl.jpg"
_RENTAL_COVER = "https://pics.dmm.co.jp/mono/movie/24vdd004r/24vdd004rpl.jpg"
_DIGITAL_COVER = "https://pics.dmm.co.jp/digital/video/24vdd00003/24vdd00003pl.jpg"


@pytest.mark.asyncio
async def test_only_original_dvd_rows_are_used(repo: Repository) -> None:
    _, catalog_id = await _link(repo, "系列甲")
    await repo.apply_series_works(
        catalog_id,
        [
            SeriesWork(number="VDD-001", content_id="24vdd001", cover_url=_DVD_COVER),
            SeriesWork(number="VDD-002", content_id="24vdd002dod", cover_url=_DVD_COVER),
            SeriesWork(number="VDD-003", content_id="24vdd00003", cover_url=_DIGITAL_COVER),
            SeriesWork(number="VDD-004", content_id="24vdd004r", cover_url=_RENTAL_COVER),
            SeriesWork(number="VDD-005", content_id="24vdd005r", cover_url=_DVD_COVER),
        ],
    )
    for row in await repo.list_series_catalog_works(catalog_id):
        if row.number == "VDD-002":
            assert row.id is not None
            await repo.set_series_work_kind(row.id, SeriesWorkKind.EDITION)
    assert await repo.catalog_mono_content_ids("vdd-001") == ["24vdd001"]
    assert await repo.catalog_mono_content_ids("VDD-002") == []
    assert await repo.catalog_mono_content_ids("VDD-003") == []
    assert await repo.catalog_mono_content_ids("VDD-004") == []
    assert await repo.catalog_mono_content_ids("VDD-005") == []
    assert await repo.catalog_mono_content_ids("VDD-999") == []
