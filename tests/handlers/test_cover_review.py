"""封面核对 (落盘前确认): 各站封面差别太大、低清、与已有本地图片不同."""

import random
from pathlib import Path

import pytest
from PIL import Image

from amane.db.models import ImageReviewKind
from amane.handlers.cover_review import check_covers


def _picture(seed: int, size: tuple[int, int] = (800, 538)) -> Image.Image:
    rng = random.Random(seed)
    image = Image.new("RGB", size)
    for x in range(0, size[0], 16):
        for y in range(0, size[1], 16):
            image.paste((rng.randrange(256), rng.randrange(256), rng.randrange(256)), (x, y, x + 16, y + 16))
    return image


class _Fetcher:
    """按网址给本地文件的假下载: 网址 -> 图片 (None 表示下载失败)."""

    def __init__(self, tmp_path: Path, pictures: dict[str, Image.Image | None]) -> None:
        self._dir = tmp_path
        self._pictures = pictures
        self.calls: list[str] = []

    async def __call__(self, url: str) -> Path | None:
        self.calls.append(url)
        picture = self._pictures.get(url)
        if picture is None:
            return None
        path = self._dir / f"{abs(hash(url))}.jpg"
        picture.save(path, "JPEG", quality=92)
        return path


def _kinds(check) -> set[ImageReviewKind]:
    return {f.kind for f in check.findings}


@pytest.mark.asyncio
async def test_agreeing_covers_have_no_findings(tmp_path: Path) -> None:
    base = _picture(1)
    fetch = _Fetcher(tmp_path, {"a": base, "b": base.resize((640, 430))})
    check = await check_covers(["a", "b"], {"a": "dmm", "b": "javdb"}, fetch)
    assert check.findings == []
    assert check.checked == {*ImageReviewKind}


@pytest.mark.asyncio
async def test_primary_differing_from_every_other_site_is_a_mismatch(tmp_path: Path) -> None:
    fetch = _Fetcher(tmp_path, {"a": _picture(1), "b": _picture(2), "c": _picture(3)})
    check = await check_covers(["a", "b", "c"], {"a": "dmm", "b": "javdb", "c": "javbus"}, fetch)
    assert _kinds(check) == {ImageReviewKind.COVER_MISMATCH}
    finding = check.findings[0]
    assert [c["role"] for c in finding.candidates] == ["primary", "other", "other"]
    assert {c["site"] for c in finding.candidates} == {"dmm", "javdb", "javbus"}


@pytest.mark.asyncio
async def test_one_agreeing_site_is_enough(tmp_path: Path) -> None:
    base = _picture(1)
    fetch = _Fetcher(tmp_path, {"a": base, "b": _picture(2), "c": base})
    check = await check_covers(["a", "b", "c"], {"a": "dmm", "b": "javdb", "c": "javbus"}, fetch)
    assert check.findings == []


@pytest.mark.asyncio
async def test_single_site_is_not_compared(tmp_path: Path) -> None:
    fetch = _Fetcher(tmp_path, {"a": _picture(1), "b": _picture(2)})
    # 两个网址同一个站: 只有一个站给了封面, 不比.
    check = await check_covers(["a", "b"], {"a": "dmm", "b": "dmm"}, fetch)
    # 没有别的站给封面, 无从比对: 没有发现, 旧的「差别太大」待审随之结案 (COVER_MISMATCH 在已核对之列).
    assert check.findings == [] and ImageReviewKind.COVER_MISMATCH in check.checked
    assert fetch.calls == ["a"]


@pytest.mark.asyncio
async def test_low_resolution_primary(tmp_path: Path) -> None:
    fetch = _Fetcher(tmp_path, {"a": _picture(1, (320, 200))})
    check = await check_covers(["a"], {"a": "dmm"}, fetch)
    assert _kinds(check) == {ImageReviewKind.LOW_RESOLUTION}
    assert (check.findings[0].candidates[0]["width"], check.findings[0].candidates[0]["height"]) == (320, 200)


@pytest.mark.asyncio
async def test_unreachable_primary_checks_nothing(tmp_path: Path) -> None:
    fetch = _Fetcher(tmp_path, {"a": None, "b": _picture(2)})
    check = await check_covers(["a", "b"], {"a": "dmm", "b": "javdb"}, fetch)
    assert check.findings == [] and check.checked == set()


@pytest.mark.asyncio
async def test_local_cover_differs_only_when_keep_existing_is_off(tmp_path: Path) -> None:
    fetch = _Fetcher(tmp_path, {"a": _picture(1)})
    local = tmp_path / "fanart.jpg"
    _picture(2).save(local, "JPEG")
    off = await check_covers(["a"], {"a": "dmm"}, fetch, local_cover=local, keep_existing=False)
    assert _kinds(off) == {ImageReviewKind.LOCAL_DIFFERS}
    assert [c["role"] for c in off.findings[0].candidates] == ["primary", "local"]
    kept = await check_covers(["a"], {"a": "dmm"}, fetch, local_cover=local, keep_existing=True)
    # 「保留已有图片」开着: 没有这个问题, 已核对 (旧待审结案) 但不产生新发现.
    assert kept.findings == [] and ImageReviewKind.LOCAL_DIFFERS in kept.checked
    same = tmp_path / "same.jpg"
    _picture(1).save(same, "JPEG")
    assert (await check_covers(["a"], {"a": "dmm"}, fetch, local_cover=same, keep_existing=False)).findings == []


@pytest.mark.asyncio
async def test_low_resolution_lists_other_sites_with_unscaled_sizes(tmp_path: Path) -> None:
    fetch = _Fetcher(tmp_path, {"a": _picture(1, (320, 200)), "b": _picture(1, (800, 538))})
    seen: list[str] = []

    async def unscaled(url: str, path: Path, facts) -> tuple[int, int]:
        seen.append(url)
        return (facts.width // 2, facts.height // 2) if url == "b" else (facts.width, facts.height)

    check = await check_covers(["a", "b"], {"a": "dmm", "b": "javdb"}, fetch, unscaled=unscaled)
    low = next(f for f in check.findings if f.kind is ImageReviewKind.LOW_RESOLUTION)
    sizes = {c["site"]: (c["width"], c["height"]) for c in low.candidates}
    assert sizes == {"dmm": (320, 200), "javdb": (400, 269)}  # 别的站的尺寸取超分之前的
    assert "别的站" in low.reason
    assert set(seen) == {"a", "b"}


@pytest.mark.asyncio
async def test_other_sites_use_their_own_fetcher(tmp_path: Path) -> None:
    primary = _Fetcher(tmp_path, {"a": _picture(1)})
    other = _Fetcher(tmp_path, {"b": _picture(1)})
    await check_covers(["a", "b"], {"a": "dmm", "b": "javdb"}, primary, fetch_other=other)
    assert (primary.calls, other.calls) == (["a"], ["b"])


@pytest.mark.asyncio
async def test_self_identifying_primary_skips_mismatch_and_local_differs(tmp_path: Path) -> None:
    """主选封面网址带本片番号 (商品图): 别的站对不上是版本不同, 换成新图正是设置的意图."""
    url = "https://pics.dmm.co.jp/mono/movie/adult/1stars813/1stars813pl.jpg"
    fetch = _Fetcher(tmp_path, {url: _picture(1), "b": _picture(2), "c": _picture(3)})
    local = tmp_path / "fanart.jpg"
    _picture(4).save(local, "JPEG")
    args = ([url, "b", "c"], {url: "dmm", "b": "javdb", "c": "javbus"}, fetch)
    check = await check_covers(*args, local_cover=local, keep_existing=False, number="STARS-813")
    assert check.findings == []
    assert {ImageReviewKind.COVER_MISMATCH, ImageReviewKind.LOCAL_DIFFERS} <= check.checked
    assert "商品图" in check.notes[ImageReviewKind.COVER_MISMATCH]
    # 番号对不上 / 没给番号: 维持原判
    for number in ("STARS-814", None):
        check = await check_covers(*args, local_cover=local, keep_existing=False, number=number)
        assert _kinds(check) == {ImageReviewKind.COVER_MISMATCH, ImageReviewKind.LOCAL_DIFFERS}
        assert check.notes == {}


@pytest.mark.asyncio
async def test_self_identifying_primary_still_reports_low_resolution(tmp_path: Path) -> None:
    url = "https://x.example/stars813pl.jpg"
    fetch = _Fetcher(tmp_path, {url: _picture(1, (320, 200))})
    check = await check_covers([url], {url: "dmm"}, fetch, number="STARS-813")
    assert _kinds(check) == {ImageReviewKind.LOW_RESOLUTION}


@pytest.mark.asyncio
async def test_only_same_orientation_covers_are_compared(tmp_path: Path) -> None:
    """DTSL-001 的形态: 竖图主选对谁都对不上, 但横竖不同本来就不比; 同类的不够两站不报."""
    wide = _picture(1, (1920, 1080))
    fetch = _Fetcher(
        tmp_path,
        {"p": _picture(9, (423, 600)), "w": wide, "w2": wide.resize((800, 450)), "sq": _picture(5, (1000, 1000))},
    )
    sources = {"p": "javbus", "w": "dmm", "w2": "r18dev", "sq": "waap"}
    # 主选是竖图: 别站全是横图 / 方图, 不同类, 不比
    check = await check_covers(["p", "w", "w2", "sq"], sources, fetch)
    assert check.findings == []
    assert ImageReviewKind.COVER_MISMATCH in check.checked  # 无从比对: 旧待审结案
    assert "同类" in check.notes[ImageReviewKind.COVER_MISMATCH]


@pytest.mark.asyncio
async def test_mismatch_counts_only_same_orientation_and_lists_all_candidates(tmp_path: Path) -> None:
    fetch = _Fetcher(
        tmp_path,
        {"a": _picture(1), "b": _picture(2), "p": _picture(1, (423, 600))},  # 竖图那张与主选同图案也不算
    )
    check = await check_covers(["a", "p", "b"], {"a": "dmm", "p": "javbus", "b": "javdb"}, fetch)
    assert _kinds(check) == {ImageReviewKind.COVER_MISMATCH}
    by_site = {c["site"]: c for c in check.findings[0].candidates}
    assert by_site["javbus"]["distance"] is None  # 不同类: 不计距离, 但仍列出
    assert by_site["javdb"]["distance"] is not None
    # 同类只剩一个相符的 (另一个竖图不算): 不报
    same = _Fetcher(tmp_path, {"a": _picture(1), "b": _picture(1).resize((640, 430)), "p": _picture(7, (423, 600))})
    assert (await check_covers(["a", "p", "b"], {"a": "dmm", "p": "javbus", "b": "javdb"}, same)).findings == []


@pytest.mark.asyncio
async def test_local_cover_of_other_orientation_is_not_compared(tmp_path: Path) -> None:
    fetch = _Fetcher(tmp_path, {"a": _picture(1)})
    portrait = tmp_path / "poster_like.jpg"
    _picture(2, (423, 600)).save(portrait, "JPEG")
    check = await check_covers(["a"], {"a": "dmm"}, fetch, local_cover=portrait, keep_existing=False)
    assert check.findings == [] and ImageReviewKind.LOCAL_DIFFERS in check.checked


@pytest.mark.asyncio
async def test_low_resolution_poster_source_is_reported_when_primary_is_fine(tmp_path: Path) -> None:
    """主选提成横图之后, 海报的裁切来源 (竖图) 低清也要报."""
    fetch = _Fetcher(tmp_path, {"wide": _picture(1, (1920, 1080)), "front": _picture(2, (200, 284))})
    check = await check_covers(["wide", "front"], {"wide": "dmm", "front": "javbus"}, fetch, poster_source="front")
    low = next(f for f in check.findings if f.kind is ImageReviewKind.LOW_RESOLUTION)
    assert "海报的裁切来源图" in low.reason and "主选封面" not in low.reason
    assert low.candidates[0]["poster_source_low"]["url"] == "front"  # 结构化标记, 重审靠它识别
    ok = await check_covers(["wide", "front"], {"wide": "dmm", "front": "javbus"}, fetch)
    assert ImageReviewKind.LOW_RESOLUTION not in _kinds(ok)  # 没给海报来源就只查主选


PLACEHOLDER = "https://c0.jdbstatic.com/images/noimage_600x404.jpg"


@pytest.mark.asyncio
async def test_placeholder_cover_is_not_a_comparison_candidate(tmp_path: Path) -> None:
    """javdb 的「没有图」占位图不是别站的封面: 不下载、不比对、不进候选, 因此不会凭它报「各站封面差别太大」."""
    fetch = _Fetcher(tmp_path, {"a": _picture(1), PLACEHOLDER: _picture(2)})
    check = await check_covers(["a", PLACEHOLDER], {"a": "javbus", PLACEHOLDER: "javdb"}, fetch)
    assert check.findings == []
    assert PLACEHOLDER not in fetch.calls
    assert ImageReviewKind.COVER_MISMATCH in check.checked  # 没有别站可比: 旧待审会结案


@pytest.mark.asyncio
async def test_placeholder_does_not_use_up_the_site_slot(tmp_path: Path) -> None:
    """同一站先给占位图、后给真封面: 真封面照常参与比对."""
    fetch = _Fetcher(
        tmp_path, {"a": _picture(1), PLACEHOLDER: _picture(2), "https://c0.jdbstatic.com/covers/x.jpg": _picture(3)}
    )
    urls = ["a", PLACEHOLDER, "https://c0.jdbstatic.com/covers/x.jpg"]
    check = await check_covers(urls, {"a": "javbus", urls[1]: "javdb", urls[2]: "javdb"}, fetch)
    assert [c["url"] for f in check.findings for c in f.candidates if c["role"] == "other"] == [urls[2]]


@pytest.mark.asyncio
async def test_local_cover_that_is_a_watermarked_javdb_copy_is_replaced_without_review(tmp_path: Path) -> None:
    """本地图是带水印的 javdb 图, 新主选是干净的另一张图: 整理换掉它是想要的, 不出待审 (旧待审带原因结案)."""
    from PIL import ImageDraw

    marked = _picture(7, (800, 565))
    draw = ImageDraw.Draw(marked)
    for i in range(6):
        draw.rectangle((250 + i * 50, 262, 262 + i * 50, 312), fill=(255, 255, 255))
    jdb = "https://c0.jdbstatic.com/covers/eb/Ebb419.jpg"
    clean_same = _picture(7, (800, 565))  # 另一站给的同一张图 (干净), 用来对照确认 javdb 那张真有水印
    fetch = _Fetcher(tmp_path, {"a": _picture(1, (800, 565)), jdb: marked, "c": clean_same})
    local = tmp_path / "fanart.jpg"
    marked.save(local, "JPEG", quality=92)
    check = await check_covers(
        ["a", jdb, "c"], {"a": "dmm", jdb: "javdb", "c": "javbus"}, fetch, local_cover=local, keep_existing=False
    )
    assert ImageReviewKind.LOCAL_DIFFERS not in _kinds(check)
    assert ImageReviewKind.LOCAL_DIFFERS in check.notes and "javdb" in check.notes[ImageReviewKind.LOCAL_DIFFERS]
    # 本地图是干净版 (只是缺水印): 不是副本, 与新图不同照旧出待审
    clean = tmp_path / "clean.jpg"
    _picture(7, (800, 565)).save(clean, "JPEG", quality=92)
    again = await check_covers(
        ["a", jdb, "c"], {"a": "dmm", jdb: "javdb", "c": "javbus"}, fetch, local_cover=clean, keep_existing=False
    )
    assert ImageReviewKind.LOCAL_DIFFERS in _kinds(again)
    # javdb 那张没有水印 (与干净对照图一样): 本地副本不算带水印的图, 照旧出待审
    plain = _Fetcher(tmp_path, {"a": _picture(1, (800, 565)), jdb: _picture(7, (800, 565)), "c": clean_same})
    unmarked = await check_covers(
        ["a", jdb, "c"], {"a": "dmm", jdb: "javdb", "c": "javbus"}, plain, local_cover=clean, keep_existing=False
    )
    assert ImageReviewKind.LOCAL_DIFFERS in _kinds(unmarked)


@pytest.mark.asyncio
async def test_edition_product_image_of_a_special_edition_self_identifies(tmp_path: Path) -> None:
    """特典版 (SDDE-733-V) 的主选是它自己的商品图 (1sdde733v): 自证身份, 别站 (普通版封面) 对不上不报."""
    primary = "https://awsimgsrc.dmm.co.jp/pics_dig/mono/movie/1sdde733v/1sdde733vpl.jpg"
    fetch = _Fetcher(tmp_path, {primary: _picture(1), "other": _picture(2)})
    sources = {primary: "r18dev:zh_cn", "other": "javbus"}
    plain = await check_covers([primary, "other"], sources, fetch, number="SDDE-733")
    assert ImageReviewKind.COVER_MISMATCH in _kinds(plain)  # 没给版次: 带后缀的商品图不算自证 (原有口径)
    special = await check_covers([primary, "other"], sources, fetch, number="SDDE-733", edition_suffix="v")
    assert _kinds(special) == set()
    standard = await check_covers([primary, "other"], sources, fetch, number="SDDE-733", edition_suffix="")
    assert ImageReviewKind.COVER_MISMATCH in _kinds(standard)  # 版次是普通版: 特典版的图不是它的商品图


@pytest.mark.asyncio
async def test_rule_guessed_primary_does_not_self_identify(tmp_path: Path) -> None:
    """只靠同厂牌规律拼出的 cid (``unverified_cids``) 不能自证身份: 与别站的图对不上照常出 COVER_MISMATCH / LOCAL_DIFFERS."""
    url = "https://awsimgsrc.dmm.co.jp/pics_dig/mono/movie/1sdde733/1sdde733pl.jpg"
    fetch = _Fetcher(tmp_path, {url: _picture(1), "b": _picture(2), "c": _picture(3)})
    local = tmp_path / "fanart.jpg"
    _picture(4).save(local, "JPEG")
    args = ([url, "b", "c"], {url: "dmm_probed", "b": "javdb", "c": "javbus"}, fetch)
    verified = await check_covers(*args, local_cover=local, keep_existing=False, number="SDDE-733")
    assert verified.findings == []
    guessed = await check_covers(
        *args, local_cover=local, keep_existing=False, number="SDDE-733", unverified_cids={"1sdde733"}
    )
    assert _kinds(guessed) == {ImageReviewKind.COVER_MISMATCH, ImageReviewKind.LOCAL_DIFFERS}


@pytest.mark.asyncio
async def test_unverified_primary_is_flagged_on_the_candidate(tmp_path: Path) -> None:
    url = "https://awsimgsrc.dmm.co.jp/pics_dig/mono/movie/1sdde733/1sdde733pl.jpg"
    fetch = _Fetcher(tmp_path, {url: _picture(1), "b": _picture(2)})
    check = await check_covers(
        [url, "b"], {url: "dmm_probed", "b": "javbus"}, fetch, number="SDDE-733", unverified_cids={"1sdde733"}
    )
    primary = next(c for f in check.findings for c in f.candidates if c["role"] == "primary")
    assert primary["unverified"] is True
