"""(fork, Q625) 封套扫描图只在 DMM 剧照首张时: 借它当封套 (``cover_orient.sample_jacket``)."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

import pytest
from PIL import Image

from amane.config import HotSettings
from amane.media import materialize_images
from amane.parsing import ContentType

from .test_cover_orient import _picture
from .test_pipeline import FakeClient

if TYPE_CHECKING:
    from pathlib import Path

    from amane.media import ResourceStore
    from amane.net.http import WebClient

PORTRAIT_URL = "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/tst001/tst001pl.jpg"
STILL = "https://pics.dmm.co.jp/digital/video/tst001/tst001jp-1.jpg"
OTHER_SITE_STILL = "https://img.example.test/tst001/1.jpg"
LANDSCAPE = "https://cover.example.test/tst001.jpg"
PORTRAIT = (1537, 2184)
SCAN = (800, 537)


class _FrontClient(FakeClient):
    """竖图是整幅画右侧的正面, 其余是整幅画; ``other`` 里的网址是另一幅画."""

    def __init__(self, sizes: dict[str, tuple[int, int]], other: frozenset[str] = frozenset()) -> None:
        super().__init__(sizes)
        self.other = other

    async def download(self, url: str, dest: Path, **kwargs) -> bool:
        ok = await super().download(url, dest, **kwargs)
        size = self._sizes.get(url)
        if not ok or size is None:
            return ok
        picture = _picture()
        if url in self.other:
            picture = picture.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
        if size[0] < size[1]:
            width = round(picture.height * size[0] / size[1])
            picture = picture.crop((picture.width - width, 0, picture.width, picture.height))
        picture.resize(size).save(dest, quality=92)
        return ok


@pytest.mark.parametrize(
    ("still_size", "other", "extra_thumbs", "expected"),
    [
        pytest.param(SCAN, frozenset(), {}, STILL, id="首张是本片封套"),
        pytest.param(SCAN, frozenset({STILL}), {}, None, id="比例相符但是另一幅画"),
        pytest.param((800, 450), frozenset(), {}, None, id="截图比例"),
        pytest.param(SCAN, frozenset(), {LANDSCAPE: (840, 472)}, LANDSCAPE, id="有横版候选不借"),
    ],
)
@pytest.mark.asyncio
async def test_still_is_used_as_the_jacket(
    resource_store: ResourceStore,
    tmp_path: Path,
    still_size: tuple[int, int],
    other: frozenset[str],
    extra_thumbs: dict[str, tuple[int, int]],
    expected: str | None,
) -> None:
    sizes = {PORTRAIT_URL: PORTRAIT, STILL: still_size, OTHER_SITE_STILL: SCAN, **extra_thumbs}
    out = await materialize_images(
        [PORTRAIT_URL], [PORTRAIT_URL, *extra_thumbs], [], resource_store,
        cast("WebClient", _FrontClient(sizes, other)), HotSettings(), tmp_path, content_type=ContentType.CENSORED,
        extrafanart_urls={"javbus": [OTHER_SITE_STILL], "dmm": [STILL]},
    )  # fmt: skip
    assert out.thumb_urls[:1] == ([expected] if expected else [])
    assert out.cover_missing is (expected is None)
    assert out.borrowed_thumbs == ({STILL: "dmm"} if expected == STILL else {})
    assert out.poster_urls[0] == PORTRAIT_URL
