"""图片现值是否还在当前候选里 (离线重算算差异、离线采用排「只重做图片」共用的判据)."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import pytest

from amane.aggregate.models import AggregatedMetadata
from amane.db.models import Metadata
from amane.lineage.image_drift import (
    Materialized,
    hd_digest,
    image_drift,
    inputs_digest,
    last_materialized,
    outputs_digest,
    record_materialized,
)
from amane.lineage.recorder import record_scrape
from amane.lineage.store import LineageStore
from tests.lineage.test_recorder_trace import _meta, _raw, _result

if TYPE_CHECKING:
    from pathlib import Path

OLD = "https://old.invalid/a.jpg"
NEW = "https://new.invalid/a.jpg"
LOCAL = "/api/resources/0123456789abcdef"
BARE = "https://bare.invalid/"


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
        pytest.param(
            {"extrafanart_urls": {"javdb": [OLD], "dmm": [NEW]}},
            {"extrafanart_urls": {"dmm": [NEW], "javdb": [OLD]}},
            (),
            {"extrafanart_urls": {"stored": OLD, "candidate": NEW}},
            id="正在用的那组不是候选首组-别组有也算",
        ),
        pytest.param(
            {"extrafanart_urls": {"javdb": [], "dmm": [LOCAL, NEW]}},
            {"extrafanart_urls": {"dmm": [NEW]}},
            (),
            {},
            id="剧照空组与本地图跳过-看第一张来源站地址",
        ),
        pytest.param({"extrafanart_urls": {"dmm": [OLD]}}, {"extrafanart_urls": {}}, (), {}, id="剧照候选为空不算"),
        pytest.param(
            {"extrafanart_urls": {"dmm": [OLD]}},
            {"extrafanart_urls": {"dmm": [NEW]}},
            ("extrafanart",),
            {},
            id="剧照锁着",
        ),
        pytest.param(
            {"extrafanart_urls": {"dmm": [NEW], "javdb": [BARE]}},
            {"extrafanart_urls": {"dmm": [NEW]}},
            (),
            {"extrafanart_urls": {"stored": BARE, "candidate": NEW}},
            id="备用组只有图床根地址",
        ),
        pytest.param(
            {"extrafanart_urls": {"javdb": [BARE]}},
            {"extrafanart_urls": {}},
            (),
            {"extrafanart_urls": {"stored": BARE, "candidate": None}},
            id="根地址候选为空也算",
        ),
        pytest.param(
            {"extrafanart_urls": {"javdb": [BARE]}}, {"extrafanart_urls": {}}, ("extrafanart",), {}, id="根地址锁着不动"
        ),
        pytest.param({"thumb_urls": [BARE + "?u=x"]}, {"thumb_urls": []}, (), {}, id="带查询串的不算根地址"),
        pytest.param(
            {"thumb_urls": [NEW, BARE]},
            {"thumb_urls": [NEW]},
            (),
            {"thumb_urls": {"stored": BARE, "candidate": NEW}},
            id="封面列表备用项是根地址",
        ),
    ],
)
def test_image_drift(
    stored: dict[str, Any], candidate: dict[str, Any], locked: tuple[str, ...], expected: dict[str, Any]
) -> None:
    meta = Metadata(number="X-1", **stored)
    cand = AggregatedMetadata(number="X-1", **candidate)
    assert image_drift(meta, cand, locked) == expected


PROBED = "https://probe.invalid/cover.jpg"
"""物化时候选之外用上的图 (探测 / 兜底站补的封面): 离线候选里没有."""


def _pair() -> tuple[Metadata, AggregatedMetadata]:
    stored = Metadata(number="X-1", thumb_urls=[PROBED, NEW], extrafanart_urls={"javdb": [OLD]})
    candidate = AggregatedMetadata(number="X-1", thumb_urls=[NEW], extrafanart_urls={"dmm": [NEW], "javdb": [OLD]})
    return stored, candidate


@pytest.mark.parametrize(
    ("inputs_changed", "outputs_changed", "drifts"),
    [
        pytest.param(False, False, False, id="上次就按这些候选物化出这些图"),
        pytest.param(True, False, True, id="候选变了"),
        pytest.param(False, True, True, id="库里的图后来变了"),
    ],
)
def test_image_drift_skips_what_the_last_materialization_made_from_the_same_candidates(
    inputs_changed: bool, outputs_changed: bool, drifts: bool
) -> None:
    stored, candidate = _pair()
    record = Materialized(inputs=inputs_digest(candidate), outputs=outputs_digest(stored))
    if inputs_changed:
        candidate.thumb_urls = [NEW, "https://new.invalid/b.jpg"]
    if outputs_changed:
        stored.poster_urls = [LOCAL]
    drift = image_drift(stored, candidate, materialized=record)
    assert sorted(drift) == (["extrafanart_urls", "thumb_urls"] if drifts else [])


def test_digests_follow_order() -> None:
    """候选的先后与剧照分组的先后都影响物化挑哪张: 换了顺序就不是同样的输入."""
    a = AggregatedMetadata(number="X-1", thumb_urls=[OLD, NEW], extrafanart_urls={"dmm": [OLD], "javdb": [NEW]})
    b = AggregatedMetadata(number="X-1", thumb_urls=[NEW, OLD], extrafanart_urls={"dmm": [OLD], "javdb": [NEW]})
    c = AggregatedMetadata(number="X-1", thumb_urls=[OLD, NEW], extrafanart_urls={"javdb": [NEW], "dmm": [OLD]})
    d = AggregatedMetadata(number="X-1", thumb_urls=[OLD, NEW], extrafanart_urls={"dmm": [OLD], "javdb": [NEW]})
    d.poster_fallback = {NEW: "fanza"}
    assert len({inputs_digest(x) for x in (a, b, c, d)}) == 4
    assert inputs_digest(a) == inputs_digest(
        AggregatedMetadata(number="X-1", thumb_urls=[OLD, NEW], extrafanart_urls={"dmm": [OLD], "javdb": [NEW]})
    )


@pytest.mark.asyncio
async def test_materialization_record_round_trip(tmp_path: Path) -> None:
    store = LineageStore(tmp_path / "lineage.db")
    try:
        assert await last_materialized(None, "X-1", "") is None  # 没启用第二层
        assert await last_materialized(store, "X-1", "") is None  # 还没建表
        stored, candidate = _pair()
        stored.id = 7
        await record_materialized(store, stored, "first", task_id=1)
        stored.thumb_urls = [NEW]
        await record_materialized(store, stored, inputs_digest(candidate), task_id=2)
        assert await last_materialized(store, "X-1", "") == Materialized(
            inputs=inputs_digest(candidate), outputs=outputs_digest(stored)
        )  # 同一部片新记录取代旧的
        assert await last_materialized(store, "X-1", "B") is None  # 同号别的条目不共用
        reader = LineageStore(tmp_path / "lineage.db", read_only=True)  # 重算子进程只读打开
        try:
            assert (await last_materialized(reader, "X-1", "")) is not None
        finally:
            await reader.close()
    finally:
        await store.close()


def test_bare_host_url_drifts_even_when_the_materialization_record_matches_nothing_new() -> None:
    """输入、结果都和记录一样时整个不算: 去不掉的根地址不会反复排重做."""
    stored = Metadata(number="X-1", extrafanart_urls={"javdb": [BARE]})
    candidate = AggregatedMetadata(number="X-1")
    record = Materialized(inputs=inputs_digest(candidate), outputs=outputs_digest(stored))
    assert image_drift(stored, candidate, materialized=record) == {}
    assert list(image_drift(stored, candidate)) == ["extrafanart_urls"]


HD = "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/x00001/x00001pl.jpg"
PICS = "https://pics.dmm.co.jp/digital/video/x00001/x00001pl.jpg"


def test_hd_candidates_drift_until_they_were_weighed() -> None:
    stored = Metadata(number="X-1", thumb_urls=[PICS])
    candidate = AggregatedMetadata(number="X-1", thumb_urls=[PICS, HD])
    record = Materialized(inputs=inputs_digest(candidate), outputs=outputs_digest(stored))
    assert image_drift(stored, candidate, materialized=record) == {"thumb_urls": {"stored": PICS, "candidate": HD}}
    done = replace(record, hd=hd_digest(candidate))
    assert image_drift(stored, candidate, materialized=done) == {}
    assert image_drift(stored, candidate, ("thumb_urls",), materialized=record) == {}


@pytest.mark.parametrize(("sensitive", "drifts"), [(False, False), (True, True)])
def test_old_comparison_records_count_unless_the_rules_could_change_them(sensitive: bool, drifts: bool) -> None:
    duga = "https://pic.duga.jp/unsecure/maker/0001/noauth/jacket.jpg"
    stored = Metadata(number="X-1", thumb_urls=[PICS])
    candidate = AggregatedMetadata(number="X-1", thumb_urls=[PICS], duga_covers=[duga])
    before = json.dumps([[PICS], [duga]], ensure_ascii=False).encode()
    record = Materialized(
        inputs="old",
        outputs=outputs_digest(stored),
        covers=hashlib.sha256(before).hexdigest(),
        covers_rule_sensitive=sensitive,
    )
    assert ("thumb_urls" in image_drift(stored, candidate, materialized=record)) is drifts


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("note", "kept", "sensitive"),
    [
        ("duga_cover:used:1000x672:vs:800x538:ab", True, True),  # 离线重算沿用取值行: 比对留痕还在
        ("duga_cover:rejected:not_larger:800x536:vs:800x538:ab", True, False),
        ("duga_cover:rejected:not_larger:800x536:vs:800x538:ab", False, True),  # 改写时没带过来: 当可能受影响
    ],
)
async def test_offline_recompute_keeps_the_comparison_trace(
    tmp_path: Path, note: str, kept: bool, sensitive: bool
) -> None:
    """规则版本改了之后要不要重比看现行封面行 ``steps`` 里的比对留痕; 离线采用改写这一行 (不联网、没有新留痕) 时它得还在."""
    store = LineageStore(tmp_path / "lineage.db")
    meta = _meta(_raw(), field_sources={})
    meta.thumb_urls = [PICS]

    async def record(result: Any, **kwargs: Any) -> None:
        await record_scrape(
            store,
            meta=meta,
            result=result,
            snapshots=meta.raw,
            task_id=1,
            media_file_id=None,
            file_duration=None,
            **kwargs,
        )

    try:
        await record(_result(field_notes={"thumb_urls": [note]}))
        await record_materialized(store, meta, "inputs", task_id=1, covers="digest")
        await record(_result(), keep_fields=["thumb_urls"] if kept else [])
        found = await last_materialized(store, meta.number, "")
        assert found is not None and found.covers_rule_sensitive is sensitive
    finally:
        await store.close()


def test_hd_digest_covers_dvd_candidates_and_the_rule_version(monkeypatch: pytest.MonkeyPatch) -> None:
    """多出 DVD 封套或改了取舍规则时重比."""
    dvd = "https://pics.dmm.co.jp/mono/movie/adult/x001/x001pl.jpg"
    digital = AggregatedMetadata(number="X-1", thumb_urls=[PICS])
    with_dvd = AggregatedMetadata(number="X-1", thumb_urls=[PICS, dvd])
    before = hd_digest(with_dvd)
    assert hd_digest(digital) != before
    stored = Metadata(number="X-1", thumb_urls=[PICS])
    record = Materialized(inputs="old", outputs=outputs_digest(stored), hd=hd_digest(digital))
    assert "thumb_urls" in image_drift(stored, with_dvd, materialized=record)
    monkeypatch.setattr("amane.lineage.image_drift.HD_COMPARE_VERSION", -1)
    assert hd_digest(with_dvd) != before


@pytest.mark.parametrize(
    ("poster", "expected"),
    [
        pytest.param("https://s/small.jpg", set(), id="只有预告片候选变了-别的图不算过时"),
        pytest.param("https://s/other.jpg", {"poster_urls", "extrafanart_urls"}, id="别的候选也变了-照常比"),
    ],
)
def test_new_trailer_candidates_alone_do_not_redo_other_images(poster: str, expected: set[str]) -> None:
    """重新解析只给快照补上预告片地址时, 上次按同样的图片候选挑出的海报 (兜底补来的) 与后面组的剧照不算过时."""
    before = AggregatedMetadata(
        number="ABC-001",
        poster_urls=["https://s/small.jpg"],
        extrafanart_urls={"javbus": ["https://s/gone-1.jpg"], "javdb": ["https://s/live-1.jpg"]},
    )
    stored = Metadata(
        number="ABC-001",
        poster_urls=["https://s/large.jpg"],
        extrafanart_urls={"javdb": ["https://s/live-1.jpg"]},
    )
    record = Materialized(inputs=inputs_digest(before), outputs=outputs_digest(stored))
    after = replace(before, trailer_urls=["https://s/t.mp4"], poster_urls=[poster])

    assert set(image_drift(stored, after, materialized=record)) == expected


def test_a_kept_extra_cover_does_not_drift_again_from_the_same_candidates() -> None:
    """(fork, Q550) 现用的就是最优先的 DUGA / 版次官网封面, 上次按这些候选留用了它: 没记比对也不再算差异."""
    duga = "https://pic.duga.jp/unsecure/maker/0001/noauth/jacket.jpg"
    official = "https://official.invalid/jacket.jpg"
    stored = Metadata(number="X-1", thumb_urls=[duga, PICS])
    candidate = AggregatedMetadata(number="X-1", thumb_urls=[PICS], duga_covers=[duga])
    record = Materialized(inputs=inputs_digest(candidate), outputs=outputs_digest(stored), covers="other")

    assert image_drift(stored, candidate, materialized=record) == {}
    stale = Materialized(inputs="old", outputs=outputs_digest(stored), covers="other")
    assert "thumb_urls" in image_drift(stored, candidate, materialized=stale)
    preferred = AggregatedMetadata(number="X-1", thumb_urls=[PICS], duga_covers=[duga], edition_covers=[official])
    assert "thumb_urls" in image_drift(stored, preferred, materialized=record)


@pytest.mark.parametrize("result", ["unavailable", "not_larger:800x536:vs:800x538:ab"])
@pytest.mark.asyncio
async def test_a_rule_upgrade_does_not_report_covers_that_were_never_comparable(tmp_path: Path, result: str) -> None:
    """(fork, Q307) 结论是「不够大」「取不到」的旧比对记录, 比对规则升版后仍算比过: 重算不报封面差异、不重做图片."""
    duga = "https://pic.duga.jp/unsecure/maker/0001/noauth/jacket.jpg"
    store = LineageStore(tmp_path / "lineage.db")
    meta = _meta(_raw(), field_sources={})
    meta.thumb_urls = [PICS]
    candidate = AggregatedMetadata(number=meta.number, thumb_urls=[PICS], duga_covers=[duga])
    before = json.dumps([[PICS], [duga]], ensure_ascii=False).encode()
    try:
        await record_scrape(
            store,
            meta=meta,
            result=_result(field_notes={"thumb_urls": [f"duga_cover:rejected:{result}"]}),
            snapshots=meta.raw,
            task_id=1,
            media_file_id=None,
            file_duration=None,
        )
        await record_materialized(store, meta, "old", task_id=1, covers=hashlib.sha256(before).hexdigest())
        found = await last_materialized(store, meta.number, "")
        assert "thumb_urls" not in image_drift(meta, candidate, materialized=found)
    finally:
        await store.close()
