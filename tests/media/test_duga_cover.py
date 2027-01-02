"""DUGA 大封面: 同一张图更大才换上, 盖字换字的不用, 来源单独标."""

from __future__ import annotations

import hashlib
import json
import random
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from PIL import Image, ImageDraw

from amane.aggregate.edition_decision import EditionDecision
from amane.aggregate.engine import ExecutionState, SiteExclusion, _collect_edition_covers
from amane.aggregate.models import AggregatedMetadata
from amane.crawlers.editions import EditionKind
from amane.crawlers.models import MediaMetadata
from amane.db.models import ImageReview, ImageReviewKind, ImageReviewStatus, Metadata
from amane.enums import MetadataField
from amane.handlers.cover_review import check_covers
from amane.lineage.image_drift import (
    Materialized,
    covers_digest,
    image_drift,
    inputs_digest,
    last_materialized,
    outputs_digest,
    record_materialized,
)
from amane.lineage.recorder import build_values
from amane.lineage.store import LineageStore
from amane.media.duga_cover import (
    COMPARE_VERSION,
    MAX_BLOCK_DIFF,
    RETRY_NOTE,
    CoverComparison,
    compare_covers,
    cover_identity,
    duga_covers,
    larger_cover,
)
from amane.media.stills_round import VERDICT_TRANSIENT
from amane.reviews.rejudge.image import judge_image
from amane.reviews.rejudge.protocol import RejudgeOutcome

DUGA = "https://pic.duga.jp/unsecure/maker/0001/noauth/jacket.jpg"
DMM = "https://awsimgsrc.dmm.co.jp/pics_dig/mono/movie/1abc001/1abc001pl.jpg"


def _cover(path: Path, size: tuple[int, int], *, dot: bool = False, shift: int = 0, seed: int = 0) -> Path:
    """画一张有明暗块与「字」的假封面; ``dot`` 盖一个黑圆, ``shift`` 整体平移几个像素."""
    base = Image.new("RGB", (1600, 1076), (200, 190, 180))
    draw = ImageDraw.Draw(base)
    for i in range(12):
        for j in range(8):
            tone = (i * 37 + j * 91 + seed * 53) % 200
            draw.rectangle((i * 133, j * 134, i * 133 + 110, j * 134 + 112), fill=(tone, 255 - tone, (tone * 3) % 255))
            draw.line((i * 133, j * 134, i * 133 + 110, j * 134 + 112), fill="white", width=14)
    if dot:
        draw.ellipse((900, 500, 1100, 700), fill="black")
    if shift:
        base = base.transform(base.size, Image.Transform.AFFINE, (1, 0, shift, 0, 1, shift))
    base.resize(size, Image.Resampling.LANCZOS).save(path, quality=90)
    return path


def _barcode_cover(path: Path, size: tuple[int, int], *, shrink: int = 0) -> Path:
    """右下角带条形码的假封面; ``shrink`` 把每条黑纹印细几个像素 (两家印得不一样)."""
    with Image.open(_cover(path, (1600, 1076))) as opened:
        picture = opened.convert("RGB")
    draw = ImageDraw.Draw(picture)
    draw.rectangle((1080, 800, 1520, 1010), fill="white")
    at, index = 1100, 0
    while at < 1500:
        width = 8 * (1 + index * 7 % 3)
        draw.rectangle((at, 820, at + width - 1 - shrink, 990), fill="black")
        at += width + 8 * (1 + index * 5 % 2)
        index += 1
    picture.resize(size, Image.Resampling.LANCZOS).save(path, quality=90)
    return path


def _lettered_cover(path: Path, size: tuple[int, int], *, tone: int, words: int | None = 0) -> Path:
    """底部带一行淡色小字的假封面; ``tone`` 是字的深浅, ``words`` 换一套字, ``None`` 抹掉."""
    with Image.open(_cover(path, (1600, 1076))) as opened:
        picture = opened.convert("RGB")
    draw = ImageDraw.Draw(picture)
    draw.rectangle((300, 940, 940, 1000), fill=(120, 120, 120))
    if words is not None:
        rng = random.Random(words)
        for left in range(320, 900, 44):
            corners = [(left + x, 950 + y) for x in (0, 16, 32) for y in (0, 20, 40)]
            for _ in range(5):
                draw.line(rng.sample(corners, 2), fill=(tone, tone, tone), width=3)
    picture.resize(size, Image.Resampling.LANCZOS).save(path, quality=90)
    return path


class _Store:
    def __init__(self, files: dict[str, Path | None]) -> None:
        self.files = files
        self.asked: list[str] = []
        self.verdicts: list[str] = []

    async def acquire(self, url: str, _client: object, *, verdict_out: list[str], **_kw: object) -> Path | None:
        self.asked.append(url)
        verdict_out.extend(self.verdicts)
        return self.files.get(url)


def test_duga_covers_reads_snapshots_and_skips_excluded_sites():
    raw = {
        "avbase": {"thumb_urls": [DMM, DUGA, DUGA], "_stale": {"at": "x"}},
        "avbase:ja": {"thumb_urls": [DUGA.replace("0001", "0002")], "_identity": {"state": "excluded"}},
        "other": {"thumb_urls": ["https://notduga.jp.example.com/a.jpg"]},
        "broken": None,
    }
    assert duga_covers(raw) == [DUGA]
    assert duga_covers(None) == []


def _compared(a: Path, b: Path) -> CoverComparison:
    result = compare_covers(a, b)
    assert result is not None
    return result


def test_compare_covers_separates_same_picture_from_altered_ones(tmp_path: Path):
    small = _cover(tmp_path / "small.jpg", (800, 538))
    assert _compared(small, _cover(tmp_path / "same.jpg", (1000, 672))).same
    assert _compared(small, _cover(tmp_path / "moved.jpg", (1000, 672), shift=8)).same
    assert _compared(small, _cover(tmp_path / "dot.jpg", (1000, 672), dot=True)).diff > MAX_BLOCK_DIFF
    assert _compared(small, _cover(tmp_path / "other.jpg", (1000, 672), seed=5)).diff > MAX_BLOCK_DIFF
    (tmp_path / "bad.jpg").write_bytes(b"not an image")
    assert compare_covers(small, tmp_path / "bad.jpg") is None


def test_a_differently_printed_barcode_is_still_the_same_picture(tmp_path: Path):
    small = _barcode_cover(tmp_path / "small.jpg", (800, 538))
    for shrink in (2, 4):
        assert _compared(small, _barcode_cover(tmp_path / f"{shrink}.jpg", (1000, 672), shrink=shrink)).same


@pytest.mark.parametrize(("words", "tone"), [(1, 150), (None, 147)], ids=["replaced", "erased"])
def test_small_print_changed_is_a_different_picture(tmp_path: Path, words: int | None, tone: int):
    """块的平均差够不着 ``MAX_BLOCK_DIFF``, 靠局部相关拦下."""
    small = _lettered_cover(tmp_path / "small.jpg", (800, 538), tone=tone)
    assert _compared(small, _lettered_cover(tmp_path / "same.jpg", (1000, 672), tone=tone)).same
    changed = _compared(small, _lettered_cover(tmp_path / "changed.jpg", (1000, 672), tone=tone, words=words))
    assert changed.diff <= MAX_BLOCK_DIFF and changed.rewritten and not changed.same


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("size", "dot", "missing", "note"),
    [
        ((1000, 672), False, False, "duga_cover:used:1000x672:vs:800x538:"),
        ((1000, 672), True, False, "duga_cover:rejected:different_picture:1000x672:vs:800x538:"),
        ((800, 538), False, False, "duga_cover:rejected:not_larger:800x538:vs:800x538:"),
        ((1000, 672), False, True, "duga_cover:rejected:unavailable:"),
        ((1000, 760), False, False, "duga_cover:rejected:different_shape:1000x760:vs:800x538:"),
    ],
)
async def test_larger_duga_cover(tmp_path: Path, size, dot, missing, note):
    small = _cover(tmp_path / "small.jpg", (800, 538))
    store = _Store({DUGA: None if missing else _cover(tmp_path / "duga.jpg", size, dot=dot)})
    pick, notes = await larger_cover([DUGA], (DMM, small, (800, 538)), store, object())  # type: ignore[arg-type]
    assert (pick is not None) is (":used:" in note)
    assert len(notes) == 1 and notes[0].startswith(note)


def test_compare_covers_sees_a_colour_only_change_and_refuses_blank_pictures(tmp_path: Path):
    small = _cover(tmp_path / "small.jpg", (800, 538))
    with Image.open(small) as opened:
        picture = opened.convert("YCbCr")
    y, cb, cr = picture.split()
    cr.paste(230, (360, 250, 440, 290))  # 亮度不变, 只有颜色不同
    Image.merge("YCbCr", (y, cb, cr)).convert("RGB").save(tmp_path / "red.png")
    assert _compared(small, tmp_path / "red.png").diff > MAX_BLOCK_DIFF
    Image.new("RGB", (800, 538), "white").save(tmp_path / "white.jpg")
    Image.new("RGB", (1000, 672), "black").save(tmp_path / "black.jpg")
    assert _compared(tmp_path / "white.jpg", tmp_path / "black.jpg").diff == float("inf")


@pytest.mark.asyncio
async def test_a_transient_failure_is_marked_for_retry(tmp_path: Path):
    store = _Store({DUGA: None})
    store.verdicts = [VERDICT_TRANSIENT]
    small = _cover(tmp_path / "small.jpg", (800, 538))
    pick, notes = await larger_cover([DUGA], (DMM, small, (800, 538)), store, object())  # type: ignore[arg-type]
    assert pick is None and notes[0].startswith(RETRY_NOTE)


@pytest.mark.asyncio
async def test_cover_review_identifies_a_duga_cover_by_the_one_it_replaced(tmp_path: Path):
    named = "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/abc00001/abc00001pl.jpg"
    assert (cover_identity([DUGA, named]), cover_identity([named, DUGA]), cover_identity([DUGA])) == (
        named,
        named,
        DUGA,
    )
    files = {DUGA: _cover(tmp_path / "a.jpg", (1000, 672)), "other": _cover(tmp_path / "b.jpg", (800, 538), seed=5)}

    async def fetch(url: str) -> Path | None:
        return files.get(url)

    urls, sites = [DUGA, named, "other"], {DUGA: "duga", named: "dmm", "other": "javdb"}
    assert (await check_covers(urls, sites, fetch, number="ABC-001", swapped=True)).findings == []
    found = (await check_covers(urls, sites, fetch, number="ABC-001")).findings  # 没比对过的不能借后面的网址自证
    assert len(found) == 1 and found[0].candidates[0]["unverified"] is True


@pytest.mark.asyncio
async def test_current_duga_cover_is_not_compared_again(tmp_path: Path):
    store = _Store({})
    assert await larger_cover([DUGA], (DUGA, tmp_path / "x.jpg", (800, 538)), store, object()) == (None, [])  # type: ignore[arg-type]
    assert store.asked == []


def _drift(thumb: str, *, duga: bool = True, checked: str | None = None, locked: tuple[str, ...] = ()) -> dict:
    """``checked``: 上次拿 DUGA 封面比过时的候选 (``same`` 与现在相同, ``old`` 不同); 别的图片候选这次总与上次不同."""
    stored = Metadata(number="ABC-001", thumb_urls=[thumb])
    candidate = AggregatedMetadata(number="ABC-001", thumb_urls=[DMM], duga_covers=[DUGA] if duga else [])
    materialized = None
    if checked is not None:
        covers = covers_digest(candidate) if checked == "same" else "old"
        materialized = Materialized(inputs="old", outputs=outputs_digest(stored), covers=covers)
    return image_drift(stored, candidate, locked, materialized=materialized)


def test_untried_duga_cover_counts_as_drift_until_compared():
    assert _drift(DMM) == {"thumb_urls": {"stored": DMM, "candidate": DUGA}}
    assert _drift(DMM, checked="old") == {"thumb_urls": {"stored": DMM, "candidate": DUGA}}
    assert _drift(DMM, checked="same") == {}, "已经比过; 别的图片候选变了不必重比"
    assert _drift(DUGA) == {}, "在用 DUGA 图而没有比对记录: 维持现状"
    assert _drift(DUGA, checked="same") == {}
    assert _drift(DUGA, checked="old") == {"thumb_urls": {"stored": DUGA, "candidate": DMM}}, "比对规则改了: 重比"
    assert _drift(DMM, duga=False) == {}
    assert _drift(DMM, locked=("thumb_urls",)) == {}


def test_unchanged_materialization_still_compares_a_new_duga_cover():
    stored = Metadata(number="ABC-001", thumb_urls=[DMM])
    candidate = AggregatedMetadata(number="ABC-001", thumb_urls=[DMM], duga_covers=[DUGA])
    same = Materialized(inputs=inputs_digest(candidate), outputs=outputs_digest(stored))
    assert set(image_drift(stored, candidate, materialized=same)) == {"thumb_urls"}


@pytest.mark.asyncio
async def test_compared_covers_are_remembered(tmp_path: Path):
    store = LineageStore(tmp_path / "lineage.db")
    meta = Metadata(id=1, number="ABC-001", thumb_urls=[DMM])
    try:
        await record_materialized(store, meta, "i1", task_id=None)
        first = await last_materialized(store, "ABC-001", "")
        await record_materialized(store, meta, "i2", task_id=None, covers="c")
        await record_materialized(store, meta, "i3", task_id=None)
        last = await last_materialized(store, "ABC-001", "")
    finally:
        await store.close()
    assert first is not None and first.covers is None
    assert last is not None and (last.inputs, last.covers) == ("i3", "c")


def test_duga_cover_is_recorded_as_its_own_source():
    """第二层照记 ``duga``, 不退回按网址在快照里找 (那样会记成 avbase 或字段的来源站 dmm); 从它裁的海报同样."""
    meta = Metadata(number="ABC-001", thumb_urls=[DUGA, DMM], poster_urls=["/api/resources/x"])
    snapshots = {"dmm": {"thumb_urls": [DMM]}, "avbase": {"thumb_urls": [DUGA]}}
    items = {"thumb_urls": {DUGA: "duga", DMM: "dmm"}, "poster_urls": {"/api/resources/x": "duga"}}
    fields = {"thumb_urls": "dmm", "poster_urls": "dmm"}
    rows = build_values(meta, fields, snapshots, task_id=None, item_sources=items)
    found = {row["value"]: row["source_key"] for row in rows if row["field"] in fields}
    assert sorted(found.values()) == ["dmm", "duga", "duga"]


MAKER = "https://maker.example.com/pb_abc-001.jpg"


def _fine_print(path: Path, size: tuple[int, int]) -> Path:
    """3200 宽、带成片细笔画的假封面."""
    with Image.open(_cover(path, (3200, 2152))) as opened:
        picture = opened.convert("RGB")
    draw = ImageDraw.Draw(picture)
    rng = random.Random(0)
    for top in (300, 900, 1500, 1900):
        for left in range(200, 3000, 36):
            corners = [(left + x, top + y) for x in (0, 12, 24) for y in (0, 30, 60)]
            for _ in range(5):
                draw.line(rng.sample(corners, 2), fill=(20, 20, 20), width=3)
    picture.resize(size, Image.Resampling.LANCZOS).save(path, quality=92)
    return path


def test_a_much_larger_scan_of_the_same_picture_is_not_taken_for_a_different_one(tmp_path: Path):
    small = _fine_print(tmp_path / "small.jpg", (800, 538))
    assert _compared(small, _fine_print(tmp_path / "large.jpg", (3200, 2152))).same


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("size", "dot", "note"),
    [
        ((1600, 1076), False, "edition_cover:used:1600x1076:vs:800x538:"),
        ((1600, 1076), True, "edition_cover:rejected:different_picture:"),
        ((840, 565), False, "edition_cover:rejected:not_larger:"),
    ],
)
async def test_larger_edition_cover(tmp_path: Path, size, dot, note):
    small = _cover(tmp_path / "small.jpg", (800, 538))
    store = _Store({MAKER: _cover(tmp_path / "maker.jpg", size, dot=dot)})
    pick, notes = await larger_cover([MAKER], (DMM, small, (800, 538)), store, object(), note="edition_cover")  # type: ignore[arg-type]
    assert (pick is not None) is (":used:" in note)
    assert len(notes) == 1 and notes[0].startswith(note)


def _edition_candidate() -> AggregatedMetadata:
    poster = MAKER.replace("pb_", "pf_")
    return AggregatedMetadata(
        number="ABC-001", thumb_urls=[DMM], edition_covers=[MAKER], edition_posters={MAKER: poster}
    )


def test_digest_without_edition_covers_is_unchanged():
    candidate = AggregatedMetadata(number="ABC-001", thumb_urls=[DMM], duga_covers=[DUGA])
    payload = json.dumps([COMPARE_VERSION, [DMM], [DUGA]], ensure_ascii=False).encode()
    assert covers_digest(candidate) == hashlib.sha256(payload).hexdigest()


def test_untried_edition_cover_is_drift_and_the_used_one_stays():
    candidate = _edition_candidate()
    stored = Metadata(number="ABC-001", thumb_urls=[DMM])
    assert image_drift(stored, candidate) == {"thumb_urls": {"stored": DMM, "candidate": MAKER}}
    used = Metadata(number="ABC-001", thumb_urls=[MAKER, DMM], poster_urls=[candidate.edition_posters[MAKER]])
    candidate.poster_urls = ["https://example.com/small.jpg"]
    done = Materialized(inputs="old", outputs=outputs_digest(used), covers=covers_digest(candidate))
    assert image_drift(used, candidate, materialized=done) == {}
    # 原来只比过 DUGA 图 (记录是没有版次封面时的摘要): 重做一次
    before = Materialized(inputs="old", outputs=outputs_digest(stored), covers="old")
    assert set(image_drift(stored, candidate, materialized=before)) >= {"thumb_urls"}


def test_edition_cover_is_recorded_under_its_site():
    meta = Metadata(number="ABC-001", thumb_urls=[MAKER, DMM])
    snapshots = {"dmm": {"thumb_urls": [DMM]}, "prestige": {"thumb_urls": [MAKER]}}
    rows = build_values(
        meta,
        {"thumb_urls": "dmm"},
        snapshots,
        task_id=None,
        item_sources={"thumb_urls": {MAKER: "prestige", DMM: "dmm"}},
    )
    found = {json.loads(row["value"]): row["source_key"] for row in rows if row["field"] == "thumb_urls"}
    assert found == {MAKER: "prestige", DMM: "dmm"}


def test_only_official_snapshots_demoted_by_edition_give_covers():
    keys = ["prestige", "sod_select", "nagae", "waap", "mgstage", "dmm", "official"]
    fetched = {
        key: MediaMetadata(
            number="ABC-001",
            thumb_urls=[f"https://{key}.example.com/t.jpg"],
            poster_urls=[f"https://{key}.example.com/p.jpg"],
        )
        for key in keys
    }
    state = ExecutionState(number="ABC-001", fetched=dict(fetched))
    demoted = set(keys) - {"official"}  # official 与文件同版次
    state.edition = EditionDecision(kinds={}, target=EditionKind.SPECIAL, demoted=demoted)
    mark = cast("SiteExclusion", object())
    state.excluded = {"sod_select": mark}
    state.demoted = {"nagae": mark}
    state.image_barred = {"waap": mark}
    state.result = AggregatedMetadata(number="ABC-001", thumb_urls=["https://dmm.example.com/t.jpg"])
    graph = SimpleNamespace(field_chains={MetadataField.THUMB_URLS: [SimpleNamespace(cache_key=key) for key in keys]})
    _collect_edition_covers(graph, state)  # type: ignore[arg-type]
    cover = "https://prestige.example.com/t.jpg"
    assert state.result.edition_covers == [cover]
    assert state.result.edition_posters == {cover: "https://prestige.example.com/p.jpg"}
    assert state.result.item_sources["thumb_urls"] == {cover: "prestige"}


@pytest.mark.parametrize(("compared", "outcome"), [(True, RejudgeOutcome.WITHDRAW), (False, RejudgeOutcome.KEEP)])
def test_duga_primary_is_identified_by_the_replaced_cover_only_when_compared(
    compared: bool, outcome: RejudgeOutcome
) -> None:
    """(fork, Q550) 重判与刮削同一口径: DUGA 主选比对过才按原封面认身份."""
    duga = "https://pic.duga.jp/unsecure/a/0001/noauth/jacket.jpg"
    own = "https://pics.dmm.co.jp/mono/movie/adult/abc001/abc001pl.jpg"
    review = ImageReview(
        metadata_id=1,
        kind=ImageReviewKind.LOCAL_DIFFERS,
        status=ImageReviewStatus.PENDING,
        candidates=[{"url": duga, "role": "primary", "width": 1000, "height": 673}],
    )
    got, _ = judge_image(review, thumb_urls=[duga, own], keep_existing=False, number="ABC-001", duga_compared=compared)
    assert got is outcome
