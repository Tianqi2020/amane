"""(fork, Q625) 封套扫描图只在 DMM 剧照首张时: 借它当封套 (``cover_orient.sample_jacket``)."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

import pytest
from PIL import Image

from amane.config import HotSettings
from amane.media import cover_orient, materialize_images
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
DUGA = "https://pic.duga.jp/unsecure/tst/0001/noauth/jacket.jpg"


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
        pytest.param(SCAN, frozenset(), {LANDSCAPE: (840, 565)}, LANDSCAPE, id="有封套比例的横版候选不借"),
        pytest.param(SCAN, frozenset(), {LANDSCAPE: (840, 472)}, STILL, id="只有 16:9 候选时借"),
        pytest.param((800, 600), frozenset({STILL}), {}, None, id="4:3 正片截图"),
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


@pytest.mark.parametrize(
    ("other", "expected", "used"),
    [
        pytest.param(frozenset(), [DUGA, STILL], True, id="DUGA 同一幅画更大"),
        pytest.param(frozenset({DUGA}), [STILL], False, id="DUGA 是另一幅画"),
    ],
)
@pytest.mark.asyncio
async def test_borrowed_jacket_is_compared_with_duga(
    resource_store: ResourceStore, tmp_path: Path, other: frozenset[str], expected: list[str], used: bool
) -> None:
    client = cast("WebClient", _FrontClient({PORTRAIT_URL: PORTRAIT, STILL: SCAN, DUGA: (1000, 671)}, other))
    thumbs, posters = [PORTRAIT_URL], [PORTRAIT_URL]
    for _ in range(2):  # 第二遍拿第一遍的结果再做一次, 结果不变
        out = await materialize_images(
            thumbs, posters, [], resource_store, client, HotSettings(), tmp_path,
            content_type=ContentType.CENSORED, extrafanart_urls={"dmm": [STILL]}, duga_covers=[DUGA],
        )  # fmt: skip
        assert out.thumb_urls[: len(expected)] == expected
        thumbs, posters = out.thumb_urls, out.poster_urls
        if _ == 0:
            notes = [n for n in out.ratio_notes["thumb_urls"] if n.startswith("duga_cover:")]
            assert any(n.startswith("duga_cover:used:") for n in notes) is used
            assert len(notes) == 1  # 只留借到封套后那次比对
            assert out.borrowed_thumbs == {STILL: "dmm"}


MAKER = "https://maker.example.test/pb_tst-001.jpg"
MAKER_POSTER = "https://maker.example.test/pf_tst-001.jpg"


@pytest.mark.parametrize(
    ("official_size", "expected"),
    [
        pytest.param((2000, 2842), MAKER_POSTER, id="官网海报明显更大: 一起换"),
        pytest.param(PORTRAIT, PORTRAIT_URL, id="官网海报不更大: 留来源海报"),
    ],
)
@pytest.mark.asyncio
async def test_borrowed_jacket_upgraded_to_the_edition_cover_takes_its_poster(
    resource_store: ResourceStore, tmp_path: Path, official_size: tuple[int, int], expected: str
) -> None:
    """(fork, Q625) 借来的封套换成版次官网的同一张大图后, 海报和原来的路径一样: 来源海报明显比同一快照的官网海报小就改用官网那张."""
    sizes = {PORTRAIT_URL: PORTRAIT, STILL: SCAN, MAKER: (1600, 1074), MAKER_POSTER: official_size}
    out = await materialize_images(
        [PORTRAIT_URL], [PORTRAIT_URL], [], resource_store, cast("WebClient", _FrontClient(sizes)), HotSettings(),
        tmp_path, content_type=ContentType.CENSORED, extrafanart_urls={"dmm": [STILL]},
        edition_covers=[MAKER], edition_posters={MAKER: MAKER_POSTER},
    )  # fmt: skip
    assert out.thumb_urls[:2] == [MAKER, STILL]
    assert out.borrowed_thumbs == {STILL: "dmm"}
    assert any(n.startswith("edition_cover:used:") for n in out.ratio_notes["thumb_urls"])
    assert out.poster_urls[0] == expected


@pytest.mark.asyncio
async def test_source_of_a_shared_first_still_is_the_first_site(resource_store: ResourceStore, tmp_path: Path) -> None:
    client = cast("WebClient", _FrontClient({PORTRAIT_URL: PORTRAIT, STILL: SCAN}))
    out = await materialize_images(
        [PORTRAIT_URL], [PORTRAIT_URL], [], resource_store, client, HotSettings(), tmp_path,
        content_type=ContentType.CENSORED, extrafanart_urls={"wayback_dmm": [STILL], "dmm": [STILL]},
    )  # fmt: skip
    assert out.borrowed_thumbs == {STILL: "wayback_dmm"}


@pytest.mark.asyncio
async def test_nearly_matching_still_leaves_a_note(
    resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cover_orient, "front_correlation", lambda *_a, **_k: 0.85)
    client = cast("WebClient", _FrontClient({PORTRAIT_URL: PORTRAIT, STILL: SCAN}))
    out = await materialize_images(
        [PORTRAIT_URL], [PORTRAIT_URL], [], resource_store, client, HotSettings(), tmp_path,
        content_type=ContentType.CENSORED, extrafanart_urls={"dmm": [STILL]},
    )  # fmt: skip
    assert out.cover_missing
    assert any(n.startswith("cover_orient:sample_jacket:near:0.85:") for n in out.ratio_notes["thumb_urls"])


@pytest.mark.parametrize(
    ("first", "downloads"),
    [
        pytest.param((800, 450), 1, id="读到了是截图: 另一个图床不再下"),
        pytest.param(None, 2, id="取不到: 另一个图床照下"),
    ],
)
@pytest.mark.asyncio
async def test_the_same_dmm_still_is_fetched_once(
    resource_store: ResourceStore, tmp_path: Path, first: tuple[int, int] | None, downloads: int
) -> None:
    mirror = "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/tst001/tst001jp-1.jpg"
    sizes = {PORTRAIT_URL: PORTRAIT, STILL: SCAN, **({mirror: first} if first else {})}
    client = _FrontClient(sizes)
    asked: list[str] = []
    download = client.download

    async def counted(url: str, dest: Path, **kwargs) -> bool:
        asked.append(url)
        return await download(url, dest, **kwargs)

    client.download = counted
    await resource_store.acquire(PORTRAIT_URL, cast("WebClient", client), recheck_hours=None, kind="poster")
    await cover_orient.sample_jacket(
        resource_store, [mirror, STILL], [PORTRAIT_URL], front_ratio=0.7, client=cast("WebClient", client)
    )
    assert len({u for u in asked if u.endswith("jp-1.jpg")}) == downloads


@pytest.mark.parametrize(
    ("thumbs", "posters", "other", "filled"),
    [
        pytest.param([PORTRAIT_URL], [PORTRAIT_URL], frozenset(), True, id="只有竖图候选"),
        pytest.param([], [PORTRAIT_URL], frozenset(), True, id="没有任何封面候选"),
        pytest.param([PORTRAIT_URL], [PORTRAIT_URL], frozenset({DUGA}), False, id="DUGA 是另一幅画"),
        pytest.param([], [], frozenset(), False, id="没有竖版封面可核对"),
    ],
)
@pytest.mark.asyncio
async def test_duga_fills_an_empty_jacket_only_when_the_front_matches(
    resource_store: ResourceStore,
    tmp_path: Path,
    thumbs: list[str],
    posters: list[str],
    other: frozenset[str],
    filled: bool,
) -> None:
    """(fork, Q46) 封套空着时 DUGA 横版封套补上; 正面要与竖版封面是同一幅画 (avbase 挂的 DUGA 编号不能凭编号认)."""
    client = cast("WebClient", _FrontClient({PORTRAIT_URL: PORTRAIT, DUGA: (1000, 671)}, other))
    for _ in range(2):  # 第二遍拿第一遍的结果再做一次, 结果不变
        out = await materialize_images(
            posters, thumbs, [], resource_store, client, HotSettings(), tmp_path,
            content_type=ContentType.CENSORED, duga_covers=[DUGA],
        )  # fmt: skip
        assert (out.thumb_urls[:1] == [DUGA]) is filled
        assert out.cover_missing is (not filled)
        if _ == 0:
            assert out.borrowed_thumbs == ({DUGA: "duga"} if filled else {})
            notes = out.ratio_notes.get("thumb_urls", ())
            assert any(n.startswith("duga_cover:used:") for n in notes) is filled
        thumbs, posters = out.thumb_urls, out.poster_urls
