"""现用已是高清图、别的高清图没下过的片不算「没取舍过」(Q543). 只从算缓存结论与算图片差异两个入口进."""

from typing import cast

import pytest

from amane.aggregate.models import AggregatedMetadata
from amane.config.manager import HotSettings
from amane.db.models import Metadata
from amane.lineage.image_drift import Materialized, image_drift, inputs_digest, outputs_digest
from amane.media import ResourceStore
from amane.media.cover_orient import settled_hd_covers
from amane.net.http import WebClient

from .test_cover_orient import HD_J, JACKET, _PictureClient

_AWS = "https://awsimgsrc.dmm.co.jp/pics_dig"
_NORMAL = "https://pics.dmm.co.jp/digital/video/abc00001/abc00001pl.jpg"
_CURRENT = f"{_AWS}/mono/movie/abc001/abc001pl.jpg"
_OTHER_HD = f"{_AWS}/digital/video/abc00001/other.jpg"


@pytest.mark.asyncio
async def test_a_film_already_on_an_hd_cover_is_not_reported_as_different(
    resource_store: ResourceStore,
) -> None:
    """(Q543) 重做挑选本来就不挑这类片 (高清图之间不改先后), 重算也不该报图片差异."""
    client = _PictureClient({_CURRENT: HD_J, _NORMAL: JACKET})
    for url in (_CURRENT, _NORMAL):
        assert await resource_store.acquire(url, cast("WebClient", client), kind="cover") is not None
    urls = [_CURRENT, _OTHER_HD, _NORMAL]
    hot = HotSettings().scraping
    settled = await settled_hd_covers(
        resource_store, _CURRENT, urls, front_ratio=hot.poster_ratio, tolerance=hot.cover_ratio_tolerance
    )
    stored = Metadata(number="ABC-001", thumb_urls=[_CURRENT])
    candidate = AggregatedMetadata(number="ABC-001", thumb_urls=urls)
    record = Materialized(inputs=inputs_digest(candidate), outputs=outputs_digest(stored))

    assert image_drift(stored, candidate, materialized=record, settled_hd=settled) == {}
