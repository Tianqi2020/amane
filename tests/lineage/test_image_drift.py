"""图片现值是否还在当前候选里 (离线重算算差异、离线采用排「只重做图片」共用的判据)."""

from __future__ import annotations

from typing import Any

import pytest

from amane.aggregate.models import AggregatedMetadata
from amane.db.models import Metadata
from amane.lineage.image_drift import image_drift

OLD = "https://old.invalid/a.jpg"
NEW = "https://new.invalid/a.jpg"
LOCAL = "/api/resources/0123456789abcdef"


@pytest.mark.parametrize(
    ("stored", "candidate", "locked", "expected"),
    [
        pytest.param({"thumb_urls": [OLD]}, {"thumb_urls": [NEW, OLD]}, (), {}, id="现值在候选里-不排第一也不算"),
        pytest.param(
            {"thumb_urls": [OLD, NEW]},
            {"thumb_urls": [NEW]},
            (),
            {"thumb_urls": {"stored": OLD, "candidate": NEW}},
            id="正在用的那张不在候选里",
        ),
        pytest.param(
            {"poster_urls": [OLD], "trailer_urls": [OLD]},
            {"poster_urls": [NEW], "trailer_urls": [NEW]},
            (),
            {"poster_urls": {"stored": OLD, "candidate": NEW}, "trailer_urls": {"stored": OLD, "candidate": NEW}},
            id="海报与预告片同样比",
        ),
        pytest.param({"poster_urls": [LOCAL]}, {"poster_urls": [NEW]}, (), {}, id="本地资源不比"),
        pytest.param({"thumb_urls": [OLD]}, {"thumb_urls": []}, (), {}, id="候选为空不算"),
        pytest.param({"thumb_urls": []}, {"thumb_urls": [NEW]}, (), {}, id="库里没有现值不算"),
        pytest.param({"thumb_urls": [OLD]}, {"thumb_urls": [NEW]}, ("thumb_urls",), {}, id="锁着不动"),
        pytest.param(
            {"extrafanart_urls": {"javdb": [OLD]}},
            {"extrafanart_urls": {"dmm": [NEW]}},
            (),
            {"extrafanart_urls": {"stored": OLD, "candidate": NEW}},
            id="剧照一张都不在候选里",
        ),
        pytest.param(
            {"extrafanart_urls": {"dmm": [OLD, "https://old.invalid/b.jpg"]}},
            {"extrafanart_urls": {"dmm": [NEW, OLD]}},
            (),
            {},
            id="剧照有一张还在候选里",
        ),
        pytest.param({"extrafanart_urls": {"dmm": [OLD]}}, {"extrafanart_urls": {}}, (), {}, id="剧照候选为空不算"),
        pytest.param(
            {"extrafanart_urls": {"dmm": [OLD]}},
            {"extrafanart_urls": {"dmm": [NEW]}},
            ("extrafanart",),
            {},
            id="剧照锁着",
        ),
    ],
)
def test_image_drift(
    stored: dict[str, Any], candidate: dict[str, Any], locked: tuple[str, ...], expected: dict[str, Any]
) -> None:
    meta = Metadata(number="X-1", **stored)
    cand = AggregatedMetadata(number="X-1", **candidate)
    assert image_drift(meta, cand, locked) == expected
