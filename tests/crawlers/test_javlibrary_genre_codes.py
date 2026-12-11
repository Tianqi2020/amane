"""JavLibrary 作品页: 类别链接的代码与名字只进 raw 的 ``genre_codes``."""

from typing import Any, cast

import pytest

from amane.crawlers.sites.javlibrary import JavLibraryCrawler

pytestmark = pytest.mark.asyncio

PAGE = """<html><body>
<h3 class="post-title text"><a href="?v=javx">TEST-001 标题</a></h3>
<div id="video_id"><table><tr><td class="text">TEST-001</td></tr></table></div>
<div id="video_genres"><table><tr><td class="text">
<span class="genre"><a href="vl_genre.php?g=abcd" rel="category tag">巨乳</a></span>
<span class="genre"><a href="vl_genre.php?g=zzqq" rel="category tag">测试隐藏类别</a></span>
<span class="genre"><a href="vl_genre.php?g=zzqq" rel="category tag">测试隐藏类别</a></span>
</td></tr></table></div></body></html>"""


class _Client:
    async def get_html(self, url: str) -> str:
        return PAGE


async def test_genre_codes_parsed_into_raw_only_field() -> None:
    crawler = JavLibraryCrawler(cast("Any", _Client()))
    meta = await crawler._scrape("https://www.javlibrary.com/cn/?v=javx")
    assert meta is not None
    assert meta.tags == ["巨乳", "测试隐藏类别", "测试隐藏类别"]
    assert meta.genre_codes == [["abcd", "巨乳"], ["zzqq", "测试隐藏类别"]]
    assert meta.model_dump()["genre_codes"] == [["abcd", "巨乳"], ["zzqq", "测试隐藏类别"]]
