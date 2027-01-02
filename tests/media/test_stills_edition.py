"""(fork) 版次不同的剧照组让不让位、DVD 封套优先于配信版、同一画面的现用封面留用、缓存里能断定不换的高清候选. 假网络, 编造的番号."""

from __future__ import annotations

import random
from io import BytesIO
from pathlib import Path
from typing import cast
from unittest.mock import patch

import pytest
from PIL import Image, ImageDraw

from amane.aggregate.models import AggregatedMetadata
from amane.config.manager import HotSettings, ScrapingConfig
from amane.db.models import Metadata
from amane.lineage.image_drift import Materialized, image_drift, inputs_digest, outputs_digest
from amane.media import ResourceStore, cover_orient, materialize_images
from amane.media.cover_orient import hd_first, settled_hd_covers
from amane.media.still_choice import EditionCompare, needs_better, pick_still_set
from amane.net.http import WebClient
from amane.parsing import ContentType

from .test_cover_orient import HD_J, JACKET, _PictureClient

_AWS = "https://awsimgsrc.dmm.co.jp/pics_dig"
_PICS = "https://pics.dmm.co.jp"
DIGITAL = f"{_AWS}/digital/video/abc00001/abc00001pl.jpg"
MONO = f"{_PICS}/mono/movie/abc001/abc001pl.jpg"
MONO_HD = f"{_AWS}/mono/movie/abc001/abc001pl.jpg"


def _scene(seed: int, size: tuple[int, int] = (800, 450)) -> Image.Image:
    rng = random.Random(seed)
    base = Image.new("L", (320, 180), 128)
    draw = ImageDraw.Draw(base)
    for _ in range(40):
        x, y = rng.randrange(300), rng.randrange(160)
        draw.rectangle((x, y, x + rng.randrange(20, 80), y + rng.randrange(20, 60)), fill=rng.randrange(256))
    return base.resize(size)


class _Stills:
    """本机缓存里的剧照: 网址 -> 文件; ``download`` 当作都下到."""

    def __init__(self, root: Path, pictures: dict[str, Image.Image]) -> None:
        self.paths: dict[str, Path] = {}
        for index, (url, image) in enumerate(pictures.items()):
            path = root / f"{index}.jpg"
            image.save(path, quality=92)
            self.paths[url] = path

    async def download(self, _site: str, urls: list[str]) -> tuple[list[Path], bool]:
        paths = [self.paths[u] for u in urls if u in self.paths]
        return paths, len(paths) == len(urls)

    async def known_path(self, url: str) -> Path | None:
        return self.paths.get(url)


def _group(site: str, count: int = 4) -> list[str]:
    return [f"https://{site}.example.com/s/{i}.jpg" for i in range(count)]


async def _pick(tmp_path: Path, scenes: list[int], compare: EditionCompare, *, cached: bool = True) -> str | None:
    """文件是特典版: ``prestige`` (版次不同, 大图) 与 ``mgstage`` (同版次, 小图); ``scenes`` 是 prestige 组各张的画."""
    dvd, mgs = _group("prestige", len(scenes)), _group("mgstage")
    pictures = {url: _scene(i, (840, 472)) for i, url in enumerate(mgs)}
    pictures |= {url: _scene(seed, (1024, 576)) for url, seed in zip(dvd, scenes, strict=True)}
    store = _Stills(tmp_path, pictures if cached else {})
    if not cached:
        later = _Stills(tmp_path, pictures)
        store.download = later.download  # ty: ignore[invalid-assignment]
    winner, _ = await pick_still_set(
        {"prestige": dvd, "mgstage": mgs},
        ["mgstage", "prestige"],
        store.download,
        store.known_path,
        other_edition={"prestige"},
        compare=compare,
    )
    return winner


@pytest.mark.parametrize(("scenes", "expected"), [([0, 1, 2, 3], "prestige"), ([10, 11, 12, 13], "mgstage")])
@pytest.mark.asyncio
async def test_another_edition_gives_way_only_for_different_pictures(
    tmp_path: Path, scenes: list[int], expected: str
) -> None:
    # 同一批画面: 不让位, 大图那组胜出; 画面不同: 让位 (与版次种类无关)
    assert await _pick(tmp_path, scenes, EditionCompare(redrawn=())) == expected


@pytest.mark.parametrize(("redrawn", "expected"), [((), "prestige"), (("prestige",), "mgstage")])
@pytest.mark.asyncio
async def test_without_cached_pictures_only_redrawn_editions_give_way(
    tmp_path: Path, redrawn: tuple[str, ...], expected: str
) -> None:
    # 版次不同那组张数更多: 画面不改的版次照常比张数胜出, 重制版让位
    assert await _pick(tmp_path, [0, 1, 2, 3, 4], EditionCompare(redrawn=redrawn), cached=False) == expected


@pytest.mark.parametrize(("distance", "expected"), [(10, "mgstage"), (64, "prestige")])
@pytest.mark.asyncio
async def test_distance_setting_decides(tmp_path: Path, distance: int, expected: str) -> None:
    # 门槛放到最大时不同的画面也算同一批
    assert await _pick(tmp_path, [10, 11, 12, 13], EditionCompare(redrawn=(), distance=distance)) == expected


@pytest.mark.parametrize(("count", "expected"), [(1, "prestige"), (3, "mgstage")])
@pytest.mark.asyncio
async def test_compare_count_setting_decides(tmp_path: Path, count: int, expected: str) -> None:
    # 只有第一张相同: 拿 1 张比算同一批, 拿 3 张比不过半
    assert await _pick(tmp_path, [0, 11, 12, 13], EditionCompare(redrawn=(), count=count)) == expected


@pytest.mark.parametrize(("other_side", "expected"), [(800, "mgstage"), (840, "mgstage"), (1024, "prestige")])
@pytest.mark.asyncio
async def test_same_pictures_still_give_way_to_a_set_that_loses_nothing(
    tmp_path: Path, other_side: int, expected: str
) -> None:
    # 张数一样: 别版次那组长边大到 1.2 倍才胜出; 一样大或更小时用文件版次的组
    dvd, mgs = _group("prestige"), _group("mgstage")
    pictures = {url: _scene(i, (840, 472)) for i, url in enumerate(mgs)}
    pictures |= {url: _scene(i, (other_side, other_side * 9 // 16)) for i, url in enumerate(dvd)}
    store = _Stills(tmp_path, pictures)
    winner, _ = await pick_still_set(
        {"prestige": dvd, "mgstage": mgs}, ["prestige", "mgstage"], store.download, store.known_path,
        other_edition={"prestige"}, compare=EditionCompare(redrawn=()),
    )  # fmt: skip
    assert winner == expected


@pytest.mark.asyncio
async def test_a_smaller_set_of_another_edition_does_not_win_after_one_is_replaced(tmp_path: Path) -> None:
    listing, maker, mgs = _group("dmm", 5), _group("prestige", 4), _group("mgstage", 5)
    pictures = {url: _scene(i, (800, 450)) for i, url in enumerate(listing)}
    pictures |= {url: _scene(i, (1024, 576)) for i, url in enumerate(maker)}
    pictures |= {url: _scene(i, (840, 472)) for i, url in enumerate(mgs)}
    store = _Stills(tmp_path, pictures)
    winner, _ = await pick_still_set(
        {"dmm": listing, "prestige": maker, "mgstage": mgs}, ["dmm", "prestige", "mgstage"], store.download,
        store.known_path, other_edition={"dmm", "prestige"}, compare=EditionCompare(redrawn=()),
    )  # fmt: skip
    assert winner == "mgstage"


def test_settings_defaults_match_the_comparison() -> None:
    scraping = ScrapingConfig()
    compare = EditionCompare()
    assert (scraping.stills_same_picture_distance, scraping.stills_compare_count) == (compare.distance, compare.count)


def test_needs_better_counts_an_unchanged_edition_that_was_obtained() -> None:
    groups = {"prestige": _group("prestige"), "mgstage": _group("mgstage")}
    have = set(groups["prestige"])
    assert not needs_better(groups, have, {"prestige"}, redrawn=())
    assert needs_better(groups, have, {"prestige"}, redrawn={"prestige"})


@pytest.mark.parametrize(
    ("sizes", "same", "expected"),
    [
        ({DIGITAL: HD_J, MONO: JACKET}, False, MONO),
        ({DIGITAL: HD_J, MONO: JACKET, MONO_HD: JACKET}, False, MONO_HD),  # 一样大时高清的在前
        ({DIGITAL: HD_J, MONO: JACKET}, True, DIGITAL),  # 正面相同: 配信版只是它的大图
    ],
)
def test_dvd_jacket_before_digital(sizes: dict[str, tuple[int, int]], same: bool, expected: str) -> None:
    assert hd_first(list(sizes), sizes, same_picture=lambda *_: same)[0] == expected


async def _materialize(
    store: ResourceStore,
    tmp_path: Path,
    thumbs: list[str],
    sizes: dict[str, tuple[int, int]],
    other: frozenset[str] = frozenset(),
    current: str | None = None,
):
    return await materialize_images(
        [], thumbs, [], store, cast("WebClient", _PictureClient(dict(sizes), other)), HotSettings(), tmp_path,
        content_type=ContentType.CENSORED, current_cover=current,
    )  # fmt: skip


@pytest.mark.parametrize("mono", [MONO, MONO_HD])
@pytest.mark.asyncio
async def test_pipeline_takes_the_dvd_jacket_over_a_different_digital_cover(
    resource_store: ResourceStore, tmp_path: Path, mono: str
) -> None:
    sizes = {DIGITAL: HD_J, mono: JACKET}
    out = await _materialize(resource_store, tmp_path, list(sizes), sizes, other=frozenset({mono}))
    assert out.thumb_urls[0] == mono


CURRENT = "https://maker.example.com/current.jpg"
NEW = "https://other.example.com/new.jpg"


@pytest.mark.parametrize(
    ("current_size", "new_size", "other", "kept"),
    [
        (JACKET, JACKET, False, True),  # 同一画面一样大: 不换网址
        ((800, 539), (840, 566), False, True),  # 大不到门槛: 不换
        (JACKET, (1000, 673), False, False),  # 明显更大: 换
        (JACKET, JACKET, True, False),  # 画面不同: 换
        ((1000, 673), JACKET, False, True),  # 不换上更小的
    ],
)
@pytest.mark.asyncio
async def test_pipeline_keeps_the_current_cover_for_the_same_picture(
    resource_store: ResourceStore,
    tmp_path: Path,
    current_size: tuple[int, int],
    new_size: tuple[int, int],
    other: bool,
    kept: bool,
) -> None:
    sizes = {NEW: new_size, CURRENT: current_size}
    out = await _materialize(
        resource_store, tmp_path, [NEW, CURRENT], sizes, other=frozenset({CURRENT}) if other else frozenset(),
        current=CURRENT,
    )  # fmt: skip
    assert out.thumb_urls[0] == (CURRENT if kept else NEW)
    assert sorted(out.thumb_urls) == sorted(sizes)


@pytest.mark.parametrize(
    ("new_size", "other", "kept"),
    [((840, 566), False, True), ((1000, 673), False, False), ((840, 566), True, False)],
)
@pytest.mark.asyncio
async def test_pipeline_keeps_a_current_cover_that_left_the_candidates(
    resource_store: ResourceStore, tmp_path: Path, new_size: tuple[int, int], other: bool, kept: bool
) -> None:
    """现用网址掉出候选而本地文件还在 (ABP-471: 只剩大 5% 的带角标同图): 照样留用, 且不再请求现用网址."""
    sizes = {NEW: new_size, CURRENT: (800, 539)}
    flipped = frozenset({CURRENT}) if other else frozenset()
    client = _PictureClient(dict(sizes), flipped)
    assert await resource_store.acquire(CURRENT, cast("WebClient", client), kind="cover") is not None
    client.downloaded.clear()
    out = await materialize_images(
        [], [NEW], [], resource_store, cast("WebClient", client), HotSettings(), tmp_path,
        content_type=ContentType.CENSORED, current_cover=CURRENT,
    )  # fmt: skip
    assert out.thumb_urls == ([CURRENT, NEW] if kept else [NEW])
    assert CURRENT not in client.downloaded


@pytest.mark.parametrize(("size", "settled"), [(HD_J, True), ((3000, 2010), False)])
@pytest.mark.asyncio
async def test_hd_candidate_of_the_same_picture_and_not_clearly_larger_is_settled(
    resource_store: ResourceStore, size: tuple[int, int], settled: bool
) -> None:
    """现用是高清图, 同一画面的另一个高清地址不明显更大: 换上也会留用现用, 不用重做."""
    normal = f"{_PICS}/digital/video/abc00001/abc00001pl.jpg"  # 有同档 DMM 普通图可比时高清图才可能被提前
    client = _PictureClient({MONO_HD: HD_J, DIGITAL: size, normal: JACKET})
    for url in (MONO_HD, DIGITAL, normal):
        assert await resource_store.acquire(url, cast("WebClient", client), kind="cover") is not None
    got = await settled_hd_covers(
        resource_store, MONO_HD, [MONO_HD, DIGITAL, normal], front_ratio=HotSettings().scraping.poster_ratio,
        tolerance=HotSettings().scraping.cover_ratio_tolerance,
    )  # fmt: skip
    assert (DIGITAL in got) is settled


async def _store_image(store: ResourceStore, url: str, size: tuple[int, int]) -> None:
    buffer = BytesIO()
    _scene(1, size).save(buffer, "JPEG")

    class Web:
        async def head_info(self, _url: str, **_kw: object) -> None:
            return None

        async def download(self, _url: str, dest: Path, **_kw: object) -> bool:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(buffer.getvalue())
            return True

    assert await store.acquire(url, cast("WebClient", Web()), kind="cover") is not None


@pytest.mark.asyncio
async def test_hd_candidates_known_not_to_be_larger_are_settled(resource_store: ResourceStore) -> None:
    normal = f"{_PICS}/digital/video/abc00001/abc00001pl.jpg"
    unknown = f"{_AWS}/digital/video/abc00001/unknown.jpg"
    await _store_image(resource_store, normal, JACKET)
    await _store_image(resource_store, MONO_HD, JACKET)
    await _store_image(resource_store, DIGITAL, HD_J)
    ratio = HotSettings().scraping.poster_ratio
    urls = [normal, MONO_HD, DIGITAL, unknown]
    settled = await settled_hd_covers(
        resource_store, normal, urls, front_ratio=ratio, tolerance=HotSettings().scraping.cover_ratio_tolerance
    )
    assert settled == {MONO_HD}


def test_settled_candidates_are_not_drift_and_a_matched_record_only_reports_the_cover() -> None:
    normal = f"{_PICS}/digital/video/abc00001/abc00001pl.jpg"
    old_still, new_still = "https://a.example.com/1.jpg", "https://b.example.com/1.jpg"
    stored = Metadata(number="ABC-001", thumb_urls=[normal], extrafanart_urls={"a": [old_still]})
    candidate = AggregatedMetadata(
        number="ABC-001", thumb_urls=[normal, MONO_HD], extrafanart_urls={"b": [new_still], "a": [old_still]}
    )
    record = Materialized(inputs=inputs_digest(candidate), outputs=outputs_digest(stored))
    assert list(image_drift(stored, candidate, materialized=record)) == ["thumb_urls"]
    assert image_drift(stored, candidate, materialized=record, settled_hd={MONO_HD}) == {}
    assert list(image_drift(stored, candidate)) == ["thumb_urls", "extrafanart_urls"]


def test_a_digital_cover_with_dvd_candidates_is_weighed_once() -> None:
    stored = Metadata(number="ABC-001", thumb_urls=[DIGITAL])
    candidate = AggregatedMetadata(number="ABC-001", thumb_urls=[DIGITAL, MONO])
    record = Materialized(inputs=inputs_digest(candidate), outputs=outputs_digest(stored))
    assert image_drift(stored, candidate, materialized=record) == {"thumb_urls": {"stored": DIGITAL, "candidate": MONO}}
    assert image_drift(stored, candidate, materialized=record, settled_hd={MONO}) == {}


@pytest.mark.parametrize(("flipped", "settled"), [(False, {MONO}), (True, set())])
@pytest.mark.asyncio
async def test_dvd_jacket_is_settled_only_when_its_front_matches_the_digital_cover(
    resource_store: ResourceStore, tmp_path: Path, flipped: bool, settled: set[str]
) -> None:
    sizes = {DIGITAL: HD_J, MONO: JACKET}
    client = _PictureClient(sizes, frozenset({MONO}) if flipped else frozenset())
    for url in sizes:
        assert await resource_store.acquire(url, cast("WebClient", client), kind="cover") is not None
    got = await settled_hd_covers(
        resource_store,
        DIGITAL,
        [DIGITAL, MONO],
        front_ratio=HotSettings().scraping.poster_ratio,
        tolerance=HotSettings().scraping.cover_ratio_tolerance,
    )
    assert got - {DIGITAL} == settled


async def _keep(
    tmp_path: Path,
    current: tuple[str, int, int],
    other: tuple[str, int, int],
    *,
    other_edition: tuple[str, ...] = (),
    redrawn: tuple[str, ...] = (),
    seeds: int = 0,
) -> str | None:
    """现用组 ``current`` 与另一组 (站, 张数, 宽); ``seeds`` 非零时另一组是别的画面."""
    groups = {site: _group(site, count) for site, count, _ in (current, other)}
    pictures = {u: _scene(i, (current[2], current[2] * 9 // 16)) for i, u in enumerate(groups[current[0]])}
    pictures |= {u: _scene(i + seeds, (other[2], other[2] * 9 // 16)) for i, u in enumerate(groups[other[0]])}
    store = _Stills(tmp_path, pictures)
    winner, _ = await pick_still_set(
        groups, [other[0], current[0]], store.download, store.known_path, other_edition=set(other_edition),
        compare=EditionCompare(redrawn=redrawn), current=groups[current[0]],
    )  # fmt: skip
    return winner


@pytest.mark.parametrize(
    ("current", "other", "expected"),
    [
        (("r18dev", 4, 800), ("dmm", 4, 800), "r18dev"),  # 只换主机: 留用
        (("faleno", 4, 900), ("dmm", 4, 800), "faleno"),  # 非官方站的大图, 官方小图同一批画面: 留用
        (("prestige", 4, 800), ("mgstage", 4, 840), "prestige"),  # 只大 5%: 留用
        (("prestige", 4, 800), ("mgstage", 4, 1024), "mgstage"),  # 长边 1.2 倍以上: 换
        (("official", 3, 800), ("dmm", 4, 800), "dmm"),  # 张数更多: 换
    ],
)
@pytest.mark.asyncio
async def test_current_stills_are_kept_unless_clearly_better(
    tmp_path: Path, current: tuple[str, int, int], other: tuple[str, int, int], expected: str
) -> None:
    assert await _keep(tmp_path, current, other) == expected


@pytest.mark.asyncio
async def test_current_stills_of_different_pictures_are_replaced(tmp_path: Path) -> None:
    # AI 重制版换回原版: 画面不同, 图变小也换
    got = await _keep(tmp_path, ("dmm", 4, 800), ("r18dev", 4, 720), other_edition=("dmm",), redrawn=("dmm",), seeds=10)
    assert got == "r18dev"


@pytest.mark.asyncio
async def test_a_tie_goes_to_the_edition_of_the_file(tmp_path: Path) -> None:
    dvd, own = _group("mousouzoku"), _group("dmm")
    pictures = {u: _scene(i, (800, 450)) for urls in (dvd, own) for i, u in enumerate(urls)}
    store = _Stills(tmp_path, pictures)
    winner, _ = await pick_still_set(
        {"mousouzoku": dvd, "dmm": own}, ["mousouzoku", "dmm"], store.download, store.known_path,
        other_edition={"mousouzoku"}, compare=EditionCompare(redrawn=()),
    )  # fmt: skip
    assert winner == "dmm"


@pytest.mark.parametrize(("best_site", "expected"), [("r18dev:zh_cn", "r18dev:zh_cn"), ("mgstage", "r18dev:zh_cn")])
@pytest.mark.asyncio
async def test_current_stills_shared_by_several_groups_stay_with_the_edition_of_the_file(
    tmp_path: Path, best_site: str, expected: str
) -> None:
    """NSPS-018: 别版次 (排前)、现用的文件版次组、非官方组地址完全相同; 现用不能认成别版次那组."""
    shared = _group("dmm")
    groups = {"dmm": shared, "r18dev:zh_cn": shared, "javbus": shared}
    pictures = {u: _scene(i, (800, 450)) for i, u in enumerate(shared)}
    if best_site == "mgstage":  # 挑出的是别的地址: 现用组在地址相同的两组里认文件版次那组
        groups["mgstage"] = _group("mgstage")
        pictures |= {u: _scene(i, (840, 472)) for i, u in enumerate(groups["mgstage"])}
    store = _Stills(tmp_path, pictures)
    winner, _ = await pick_still_set(
        groups, list(groups), store.download, store.known_path, other_edition={"dmm"},
        compare=EditionCompare(redrawn=()), current=shared,
    )  # fmt: skip
    assert winner == expected


@pytest.mark.asyncio
async def test_fallback_sites_keep_their_order_across_editions(tmp_path: Path) -> None:
    # 「平手时文件版次在前」只用于官方组: 排在前面的别版次 8 张不被后面的文件版次 6 张顶掉
    groups = {"javbus": _group("javbus", 8), "missav": _group("missav", 6)}
    pictures = {u: _scene(i, (800, 450)) for urls in groups.values() for i, u in enumerate(urls)}
    store = _Stills(tmp_path, pictures)
    winner, _ = await pick_still_set(
        groups, ["javbus", "missav"], store.download, store.known_path, other_edition={"javbus"},
        compare=EditionCompare(redrawn=()),
    )  # fmt: skip
    assert winner == "javbus"


@pytest.mark.asyncio
async def test_official_set_shorter_than_listed_takes_dmm_large_stills_from_a_fallback(tmp_path: Path) -> None:
    """(fork, Q537) 官网只有几张、官方站另列着更多 (只有小样) 时, 改用别的站列的同一商品的 DMM 大图."""
    dmm = "https://pics.dmm.co.jp/digital/video/24abc00001/24abc00001"
    urls = {
        "maker": [f"https://maker.example/{i}.jpg" for i in range(3)],
        "r18dev": [f"{dmm}-{i}.jpg" for i in range(1, 9)],
        "javbus": [f"{dmm}jp-{i}.jpg" for i in range(1, 9)],
    }
    pictures = {url: _scene(i, (600, 400)) for i, url in enumerate(urls["maker"])}
    pictures |= {url: _scene(i, (120, 90)) for i, url in enumerate(urls["r18dev"])}
    pictures |= {url: _scene(i) for i, url in enumerate(urls["javbus"])}
    pool = _Stills(tmp_path, pictures)

    async def pick(listed: dict[str, list[str]]) -> str | None:
        got = await pick_still_set(listed, list(listed), pool.download, pool.known_path)
        return got[0]

    with patch("amane.media.still_choice.is_official", lambda key: key != "javbus"):
        assert await pick(urls) == "javbus"
        other = [url.replace("24abc00001", "24zzz00009") for url in urls["javbus"]]
        assert await pick(urls | {"javbus": other}) == "maker"


@pytest.mark.asyncio
async def test_drift_never_flags_a_cover_that_the_rerun_would_not_pick(
    resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(fork, Q543) 合同: 判成「高清图没取舍过」的片一定在重做挑选范围里 (同一处 ``hd_cover_group``)."""
    normal = f"{_PICS}/digital/video/abc00001/abc00001pl.jpg"
    second = f"{_AWS}/digital/video/abc00001/other.jpg"
    duga = "https://pic.duga.jp/unsecure/a/0001/noauth/jacket.jpg"
    pool = [normal, MONO, MONO_HD, DIGITAL, second, duga]
    rng = random.Random(543)
    flagged = skipped = 0
    for _ in range(400):
        urls = rng.sample(pool, rng.randint(2, len(pool)))
        current, cached = urls[0], set(rng.sample(urls, rng.randint(0, len(urls))))

        async def sizes(
            _store: object, asked: list[str], cached: set[str] = cached
        ) -> dict[str, tuple[int, int] | None]:
            return {u: (HD_J if u in cached else None) for u in asked}

        async def none_kept(*_args: object, **_kw: object) -> set[str]:
            return set()

        monkeypatch.setattr(cover_orient, "cached_sizes", sizes)
        monkeypatch.setattr(cover_orient, "_kept_over", none_kept)
        monkeypatch.setattr(cover_orient, "same_front", lambda *_a, **_k: False)
        settled = await settled_hd_covers(resource_store, current, urls, front_ratio=0.7, tolerance=0.1)
        stored = Metadata(number="ABC-001", thumb_urls=[current])
        candidate = AggregatedMetadata(number="ABC-001", thumb_urls=urls)
        record = Materialized(inputs=inputs_digest(candidate), outputs=outputs_digest(stored))
        group = cover_orient.hd_cover_group(urls, cached)
        if image_drift(stored, candidate, materialized=record, settled_hd=settled):
            flagged += 1
            assert group is not None, (urls, cached)
        skipped += group is None
    assert flagged and skipped


def test_hd_cover_on_screen_with_uncached_hd_alternatives_is_left_alone() -> None:
    second = f"{_AWS}/digital/video/abc00001/other.jpg"
    normal = f"{_PICS}/digital/video/abc00001/abc00001pl.jpg"
    assert cover_orient.hd_cover_group([MONO_HD, second, normal], {MONO_HD}) is None
    assert cover_orient.hd_cover_group([MONO_HD, second, normal], {MONO_HD, second}) == "offline"
    assert cover_orient.hd_cover_group([normal, MONO_HD], set()) == "download"


@pytest.mark.asyncio
async def test_downloaded_but_unreadable_hd_counts_as_cached_like_the_redo_picker(
    resource_store: ResourceStore,
) -> None:
    """(fork, Q543) 判「已取舍」与挑重做对象同一口径: 缓存里有文件就算下过, 读不出尺寸的不因此被当成没下过而放过."""
    normal = f"{_PICS}/digital/video/abc00001/abc00001pl.jpg"
    broken = f"{_AWS}/digital/video/abc00001/broken.jpg"
    await _store_image(resource_store, normal, JACKET)
    await _store_image(resource_store, MONO_HD, JACKET)
    await _store_image(resource_store, broken, JACKET)
    path = await resource_store.resolve(broken)
    assert path is not None
    path.write_bytes(b"not an image")
    hot = HotSettings().scraping

    settled = await settled_hd_covers(
        resource_store,
        MONO_HD,
        [MONO_HD, normal, broken],
        front_ratio=hot.poster_ratio,
        tolerance=hot.cover_ratio_tolerance,
    )

    assert broken not in settled


@pytest.mark.parametrize("cached", [True, False])
@pytest.mark.asyncio
async def test_a_redrawn_official_set_gives_way_to_the_original_even_with_the_same_pictures(
    tmp_path: Path, cached: bool
) -> None:
    """(fork, Q306) AI 重制版与本体画面相同: 官方站的重制版整套 (更大) 仍不能顶掉非官方站的本体剧照."""
    remaster, original = _group("dmm"), _group("javbus")
    pictures = {url: _scene(i, (1280, 720)) for i, url in enumerate(remaster)}
    pictures |= {url: _scene(i, (800, 450)) for i, url in enumerate(original)}
    store = _Stills(tmp_path, pictures if cached else {})
    store.download = _Stills(tmp_path, pictures).download  # ty: ignore[invalid-assignment]
    winner, _ = await pick_still_set(
        {"dmm": remaster, "javbus": original}, ["dmm", "javbus"], store.download, store.known_path,
        other_edition={"dmm"}, compare=EditionCompare(redrawn={"dmm"}),
    )  # fmt: skip
    assert winner == "javbus"


@pytest.mark.asyncio
async def test_a_redrawn_set_on_screen_is_not_kept_over_the_original(tmp_path: Path) -> None:
    """(fork, Q306) 现用的是重制版那套: 重挑时换回本体, 不按「同一批画面」留用."""
    remaster, original = _group("dmm"), _group("javbus")
    pictures = {url: _scene(i, (1280, 720)) for i, url in enumerate(remaster)}
    pictures |= {url: _scene(i, (800, 450)) for i, url in enumerate(original)}
    store = _Stills(tmp_path, pictures)
    winner, _ = await pick_still_set(
        {"dmm": remaster, "javbus": original}, ["dmm", "javbus"], store.download, store.known_path,
        other_edition={"dmm"}, compare=EditionCompare(redrawn={"dmm"}), current=remaster,
    )  # fmt: skip
    assert winner == "javbus"


@pytest.mark.asyncio
async def test_a_redrawn_set_is_used_when_the_original_cannot_be_downloaded(tmp_path: Path) -> None:
    remaster, original = _group("dmm"), _group("javbus")
    store = _Stills(tmp_path, {url: _scene(i) for i, url in enumerate(remaster)})
    winner, _ = await pick_still_set(
        {"dmm": remaster, "javbus": original}, ["dmm", "javbus"], store.download, store.known_path,
        other_edition={"dmm"}, compare=EditionCompare(redrawn={"dmm"}),
    )  # fmt: skip
    assert winner == "dmm"


@pytest.mark.parametrize("other_layout", [True, False])
@pytest.mark.asyncio
async def test_hd_cover_with_another_front_than_the_standard_jacket_is_settled(
    resource_store: ResourceStore, other_layout: bool
) -> None:
    """(fork, Q326) 现用是标准封套、高清图正面另排版: 重做也不会换, 不算「没取舍过」."""
    normal = f"{_PICS}/digital/video/abc00001/abc00001pl.jpg"
    client = _PictureClient({normal: JACKET, DIGITAL: HD_J}, frozenset({DIGITAL}) if other_layout else frozenset())
    for url in (normal, DIGITAL):
        assert await resource_store.acquire(url, cast("WebClient", client), kind="cover") is not None
    got = await settled_hd_covers(
        resource_store,
        normal,
        [normal, DIGITAL],
        front_ratio=HotSettings().scraping.poster_ratio,
        tolerance=HotSettings().scraping.cover_ratio_tolerance,
    )
    assert got == ({DIGITAL} if other_layout else set())
