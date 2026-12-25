"""(fork) 预告片按清晰度从高到低取 (用户 12-09: 取最高码率)."""

from unittest.mock import AsyncMock

import pytest

from amane.crawlers.http import HttpClient
from amane.crawlers.r18dev.repository import R18Repository
from amane.crawlers.sites.d2pass import D2PassSample, trailer_urls
from amane.crawlers.sites.dmm import DmmCrawler
from amane.utils.trailer_quality import best_first, trailer_quality

_BASE = "https://cc.example/litevideo/freepv/a/abc/abc00001/abc00001"


@pytest.mark.parametrize(
    ("low", "high"),
    [
        ("_sm_w.mp4", "_dm_w.mp4"),
        ("_dm_w.mp4", "_dmb_w.mp4"),
        ("_dmb_s.mp4", "_mhb_w.mp4"),
        ("_mhb_w.mp4", "hhb.mp4"),
        ("hhb.mp4", "hhbs.mp4"),
        ("hhbs.mp4", "4k.mp4"),
        ("4k.mp4", "4ks.mp4"),
        ("/480p.mp4", "/1080p.mp4"),
    ],
)
def test_tiers_are_ordered(low: str, high: str) -> None:
    assert best_first([_BASE + low, _BASE + high]) == [_BASE + high, _BASE + low]


def test_unknown_urls_sit_between_high_and_low_tiers_in_original_order() -> None:
    urls = ["https://a.example/b.mp4", _BASE + "_sm_w.mp4", "https://a.example/a.mp4", _BASE + "_mhb_w.mp4"]
    assert best_first(urls) == [urls[3], urls[0], urls[2], urls[1]]
    # 都看不出的原样返回; 片名里的字母不当档位.
    plain = ["https://a.example/wisdom.mp4", "https://a.example/trailer.mp4"]
    assert best_first(plain) == plain
    assert [trailer_quality(url) for url in plain] == [None, None]


@pytest.mark.asyncio
async def test_fanza_tv_lists_every_tier_highest_first() -> None:
    client = AsyncMock(spec=HttpClient)
    hls = "https://cc.example/hlsvideo/freepv/a/abc/abc00001/playlist.m3u8"
    client.post_json.return_value = {"data": {"fanzaTvPlus": {"content": {"title": "T", "sampleMovie": {"url": hls}}}}}
    metadata = await DmmCrawler(client)._scrape("https://tv.dmm.co.jp/detail/?content=abc00001")
    assert metadata is not None
    assert metadata.trailer_urls == [_BASE + f"_{tier}_w.mp4" for tier in ("mhb", "dmb", "dm", "sm")]


def test_d2pass_takes_1080p_before_720p() -> None:
    samples = [D2PassSample(FileName=name, URL=f"https://d.example/{name}") for name in ("480p.mp4", "720p.mp4")]
    samples.append(D2PassSample(FileName="1080p.mp4", URL="https://d.example/1080p.mp4"))
    assert trailer_urls(samples) == [f"https://d.example/{n}.mp4" for n in ("1080p", "720p", "480p")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rows", "expected"),
    [([_BASE + "_sm_w.mp4", _BASE + "_mhb_w.mp4", _BASE + "_dm_w.mp4"], _BASE + "_mhb_w.mp4"), ([], None)],
)
async def test_r18_mirror_picks_highest_row(rows: list[str], expected: str | None) -> None:
    session = AsyncMock()
    session.execute.return_value.all = lambda: [(url,) for url in rows]
    repo = R18Repository.__new__(R18Repository)
    repo.session = session
    assert await repo._trailer("abc00001") == expected
