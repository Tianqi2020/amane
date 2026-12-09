"""NFO 里的外部 ID 与图片 / 预告片元素: 不写网址形态的 ID, 不写内部接口地址."""

import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from amane.db.models import Metadata
from amane.media import write_nfo
from amane.media.nfo import first_external_url, nfo_external_id


@pytest.mark.parametrize(
    ("source", "value", "expected"),
    [
        # 真实库里的样例
        ("dmm", "https://video.dmm.co.jp/av/content/?id=ylwn00247&i3_ref=search&dmmref=ylwn00247", "ylwn00247"),
        ("dmm", "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=1stars160/", "1stars160"),
        ("dmm", "https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=h_1234abc00001/?i3_ref=x", "h_1234abc00001"),
        ("dmm", "https://video.dmm.co.jp/av/content/?cid=ssis00001", "ssis00001"),
        ("dmm", "https://tv.dmm.co.jp/vod/playback/?season=s1&content=cont123", "cont123"),
        ("dmm:ja", "https://video.dmm.co.jp/av/content/?id=ylwn00247", "ylwn00247"),
        ("javbus", "https://www.javbus.com/YLWN-247", "YLWN-247"),
        ("javbus", "https://www.javbus.com/ja/YLWN-247/", "YLWN-247"),
        ("javbus", "https://www.javbus.com/en", None),
        ("javbus", "https://www.javbus.com/zh/", None),
        ("javbus", "https://www.javbus.com/ko/YLWN-247", "YLWN-247"),
        ("javdb", "https://javdb.com/v/V4B4DQ", "V4B4DQ"),
        ("mgstage", "https://www.mgstage.com/product/product_detail/223WSA-001/", "223WSA-001"),
        ("fc2", "https://adult.contents.fc2.com/article/1234567/", "1234567"),
        # 本来就是 ID 的原样返回 (r18dev / prestige)
        ("r18dev", "ssis00001", "ssis00001"),
        ("prestige", "ABF-100", "ABF-100"),
        # 取不出 ID
        ("dmm", "https://tv.dmm.com/vod/detail/?season=abc", None),
        ("dmm", "https://www.dmm.co.jp/", None),
        ("javbus", "https://www.javbus.com/", None),
        ("javdb", "https://javdb.com/search?q=x", None),
        ("mgstage", "https://www.mgstage.com/", None),
        ("fc2", "https://adult.contents.fc2.com/", None),
        ("somesite", "https://example.com/x/1", None),
        ("dmm", "", None),
        ("dmm", "  ", None),
        ("dmm", "not/a/url", None),
    ],
)
def test_nfo_external_id(source: str, value: str, expected: str | None) -> None:
    assert nfo_external_id(source, value) == expected


def test_first_external_url_skips_internal() -> None:
    assert first_external_url(["/api/resources/abcdef0123456789", "derived:x:crop:0.7", "https://a/p.jpg"]) == (
        "https://a/p.jpg"
    )
    assert first_external_url(["/api/resources/abcdef0123456789"]) is None
    assert first_external_url([]) is None


async def _write(tmp_path: Path, meta: Metadata) -> ET.Element:
    nfo = tmp_path / "x.nfo"
    assert await write_nfo(meta, nfo) is True
    return ET.fromstring(nfo.read_text(encoding="utf-8"))


@pytest.mark.asyncio
async def test_nfo_writes_ids_not_urls(tmp_path: Path) -> None:
    meta = Metadata(
        number="YLWN-247",
        title="T",
        external_ids={
            "dmm": "https://video.dmm.co.jp/av/content/?id=ylwn00247&i3_ref=search",
            "javbus": "https://www.javbus.com/YLWN-247",
            "javdb": "https://javdb.com/v/V4B4DQ",
            "mgstage": "https://www.mgstage.com/product/product_detail/223WSA-001/",
            "fc2": "https://adult.contents.fc2.com/article/42/",
            "r18dev": "ylwn00247",
            "unknown": "https://example.com/p/1",
        },
    )
    root = await _write(tmp_path, meta)
    got = {e.tag: e.text for e in root if e.tag.endswith("id")}
    assert got == {
        "dmmid": "ylwn00247",
        "javbusid": "YLWN-247",
        "javdbid": "V4B4DQ",
        "mgstageid": "223WSA-001",
        "fc2id": "42",
        "r18devid": "ylwn00247",
    }


@pytest.mark.asyncio
async def test_nfo_omits_id_element_when_unparseable(tmp_path: Path) -> None:
    root = await _write(tmp_path, Metadata(number="A-1", external_ids={"javdb": "https://javdb.com/"}))
    assert root.find("javdbid") is None


@pytest.mark.asyncio
async def test_nfo_never_writes_internal_urls(tmp_path: Path) -> None:
    meta = Metadata(
        number="A-1",
        poster_urls=["/api/resources/0123456789abcdef", "https://pics/p.jpg"],
        thumb_urls=["/api/resources/fedcba9876543210"],
        trailer_urls=["/api/resources/1111111111111111", "https://v/t.mp4"],
    )
    root = await _write(tmp_path, meta)
    # 内部地址换成同一列表里的外部网址; 没有外部网址就不写
    assert root.findtext("poster") == "https://pics/p.jpg"
    assert root.find("cover") is None
    assert root.findtext("trailer") == "https://v/t.mp4"
    text = (tmp_path / "x.nfo").read_text(encoding="utf-8")
    assert "/api/resources" not in text


@pytest.mark.asyncio
async def test_nfo_keeps_external_image_urls(tmp_path: Path) -> None:
    meta = Metadata(number="A-1", poster_urls=["https://pics/p.jpg"], thumb_urls=["https://pics/t.jpg"])
    root = await _write(tmp_path, meta)
    assert root.findtext("poster") == "https://pics/p.jpg"
    assert root.findtext("cover") == "https://pics/t.jpg"
