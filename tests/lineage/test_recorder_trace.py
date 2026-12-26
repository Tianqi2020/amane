"""第二层记录与追溯查询: 通用构造的数据 (不针对具体番号 / 片商)."""

import sqlite3
from collections.abc import AsyncGenerator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio

from amane.aggregate.models import AggregatedMetadata, AggregateResult
from amane.lineage.product import product_key_of_url
from amane.lineage.recorder import build_values, build_verdicts, record_scrape
from amane.lineage.store import LineageStore, payload_sha256
from amane.lineage.trace import TraceQuery, selfcheck, trace


@pytest_asyncio.fixture
async def store(tmp_path: Path) -> AsyncGenerator[LineageStore]:
    s = LineageStore(tmp_path / "lineage.db")
    yield s
    await s.close()


def _snap(title: str, runtime: int, *, poster: str, actors: tuple[str, ...] = ("甲",), **extra: Any) -> dict[str, Any]:
    return {
        "number": "ABC-001",
        "title": title,
        "runtime": runtime,
        "actors": [{"name": a} for a in actors],
        "poster_urls": [poster],
        "thumb_urls": [],
        "trailer_urls": [],
        "tags": ["t1"],
        **extra,
    }


def _meta(raw: dict[str, Any], **values: Any) -> Any:
    base: dict[str, Any] = {
        "id": 1,
        "number": "ABC-001",
        "variant": "",
        "locked_fields": [],
        "title": "good",
        "runtime": 120,
        "actors": ["甲"],
        "poster_urls": ["https://img.example/good.jpg"],
        "tags": ["t1"],
        "raw": raw,
    }
    return SimpleNamespace(
        **{**base, **values},
        **dict.fromkeys(("plot", "studio", "publisher", "series", "release", "release_physical", "release_digital")),
        directors=[],
        thumb_urls=[],
        trailer_urls=[],
        extrafanart_urls={},
        scores={},
        external_ids={},
        source_urls={},
        rating=None,
    )


def _result(**kw: Any) -> AggregateResult:
    return AggregateResult(
        metadata=AggregatedMetadata(number="ABC-001"),
        field_sources=kw.pop(
            "field_sources",
            {"title": "siteA", "runtime": "siteA", "actors": "siteA", "tags": "siteA"},
        ),
        failed_sites=[],
        sites_queried=["siteA", "siteB"],
        raw={},
        log="",
        **kw,
    )


def _raw() -> dict[str, Any]:
    good = _snap("good", 120, poster="https://img.example/good.jpg")
    bad = _snap("bad", 49, poster="https://img.example/bad.jpg", actors=("乙",))
    bad["_identity"] = {"state": "excluded", "at": "t", "basis": "file_duration"}
    return {"siteA": good, "siteB": bad}


@pytest.mark.asyncio
async def test_values_are_recorded_per_item_with_their_sources(store: LineageStore) -> None:
    raw = _raw()
    meta = _meta(raw)
    rows = build_values(meta, _result().field_sources, raw, task_id=7)
    poster = next(r for r in rows if r["field"] == "poster_urls")
    assert poster["source_key"] == "siteA" and poster["origin"] == "site"
    assert poster["payload_sha256"] == payload_sha256(raw["siteA"]) and poster["task_id"] == 7
    assert {r["field"] for r in rows} >= {"title", "runtime", "actors", "poster_urls", "tags"}


@pytest.mark.asyncio
async def test_field_notes_become_the_first_steps_of_the_value_row(store: LineageStore) -> None:
    """片长改写成文件实测时, 依据 (``file_measured:<依据>``) 记进该字段的 steps; 没有备注的字段不受影响."""
    raw = _raw()
    meta = _meta(raw)
    sources = {**_result().field_sources, "runtime": "file_measured"}
    rows = build_values(meta, sources, raw, task_id=None, field_notes={"runtime": ["file_measured:filename_marker"]})
    runtime = next(r for r in rows if r["field"] == "runtime")
    assert runtime["origin"] == "file" and "file_measured:filename_marker" in (runtime["steps"] or "")
    title = next(r for r in rows if r["field"] == "title")
    assert "file_measured" not in (title["steps"] or "")


@pytest.mark.asyncio
async def test_excluded_site_never_supplies_an_item(store: LineageStore) -> None:
    """图片只在被排除的站里有 (泄漏): 值必须记到那个站名下并标 barred, 追溯 (按被排除的站查) 才找得出来; 不能改记成别的站."""
    raw = _raw()
    meta = _meta(raw, poster_urls=["https://img.example/bad.jpg"])
    rows = build_values(meta, _result().field_sources, raw, task_id=None)
    poster = next(r for r in rows if r["field"] == "poster_urls")
    assert (poster["origin"], poster["source_key"]) == ("site", "siteB")
    assert poster["steps"] is not None and "barred:excluded" in poster["steps"]


@pytest.mark.asyncio
async def test_engine_declared_item_source_wins_over_value_lookup(store: LineageStore) -> None:
    """引擎逐项记下的来源优先 (两个站有同一个地址时, 记引擎实际取用的那个), 物化出的本地地址记原网址."""
    raw = _raw()
    raw["siteB"] = _snap("good", 120, poster="https://img.example/good.jpg")  # 同一个地址两个站都有
    meta = _meta(raw, poster_urls=["/api/resources/abc"])
    rows = build_values(
        meta,
        _result().field_sources,
        raw,
        task_id=None,
        item_sources={"poster_urls": {"/api/resources/abc": "siteB"}},
        item_origins={"/api/resources/abc": "https://img.example/good.jpg"},
    )
    poster = next(r for r in rows if r["field"] == "poster_urls")
    assert (poster["source_key"], poster["resource_url"]) == ("siteB", "https://img.example/good.jpg")


@pytest.mark.parametrize(
    ("field_source", "site_actors", "expected_source", "processed"),
    [
        pytest.param("siteA", ("甲",), "siteA", False, id="site-lists-the-name"),
        pytest.param("siteA", ("甲 (旧名)",), "siteA", True, id="renamed-item-is-not-credited-to-the-legacy-nfo"),
        pytest.param("local_nfo", ("甲 (旧名)",), "local_nfo", False, id="field-really-from-the-legacy-nfo"),
    ],
)
def test_legacy_nfo_is_not_credited_for_an_item_the_field_source_renamed(
    field_source: str, site_actors: tuple[str, ...], expected_source: str, processed: bool
) -> None:
    """列表项没有逐项来源时按值找快照: 字段取自网上的站, 旧 NFO 恰好写着同一个 (改过名的) 值也不算它的来源."""
    raw = {
        "local_nfo": _snap("good", 120, poster="https://img.example/good.jpg"),
        "siteA": _snap("good", 120, poster="https://img.example/good.jpg", actors=site_actors),
    }
    rows = build_values(_meta(raw), {**_result().field_sources, "actors": field_source}, raw, task_id=None)
    actor = next(r for r in rows if r["field"] == "actors")
    assert actor["source_key"] == expected_source
    assert ("processed" in (actor["steps"] or "")) is processed


@pytest.mark.asyncio
async def test_record_and_trace_by_verdict_and_history(store: LineageStore) -> None:
    raw = _raw()
    meta = _meta(raw)
    result = _result(excluded_sources=[{"site": "siteB", "basis": "file_duration", "dimensions": ["runtime"]}])
    judgment_id = await record_scrape(
        store, meta=meta, result=result, snapshots=raw, task_id=3, media_file_id=None, file_duration=7200.0
    )
    assert judgment_id > 0
    everything = await trace(store, TraceQuery())
    assert everything.rows and everything.by_number == {"ABC-001": len(everything.rows)}
    # 被排除的站没有任何库值来源.
    barred = await trace(store, TraceQuery(verdicts=["excluded"]))
    assert barred.rows == []
    accepted = await trace(store, TraceQuery(sites=["siteA"], fields=["title"]))
    assert [r.value for r in accepted.rows] == ["good"] and accepted.suspect_sites == {}  # 正常站不是重刮对象

    # 第二次刮削把 siteA 判成另一部: 当前行来源被排除, 历史行 (曾经受影响) 能查到当时写了什么、之后被判成什么.
    raw2 = {**raw, "siteA": {**raw["siteA"], "_identity": {"state": "excluded", "at": "t2"}}}
    raw2["siteB"] = _snap("good", 120, poster="https://img.example/good.jpg")
    meta2 = _meta(raw2)
    await record_scrape(
        store,
        meta=meta2,
        result=_result(
            field_sources={**_result().field_sources, "title": "siteB"},
            excluded_sources=[{"site": "siteA", "basis": "x"}],
        ),
        snapshots=raw2,
        task_id=4,
        media_file_id=None,
        file_duration=7200.0,
    )
    current = await trace(store, TraceQuery(fields=["title"]))
    assert [r.source_key for r in current.rows] == ["siteB"]
    affected = await trace(store, TraceQuery(ever_affected=True))
    old = [r for r in affected.rows if r.source_key == "siteA" and r.field == "title"]
    assert [r.superseded_at is not None for r in old] == [True]  # 以前写进库的值, 后来被判为另一部
    assert "excluded" in old[0].later_verdicts


@pytest.mark.asyncio
async def test_selfcheck_lists_values_without_a_record(store: LineageStore) -> None:
    raw = _raw()
    meta = _meta(raw)
    await record_scrape(
        store, meta=meta, result=_result(), snapshots=raw, task_id=None, media_file_id=None, file_duration=None
    )
    current = {
        k: getattr(meta, k)
        for k in (
            "number",
            "variant",
            "title",
            "runtime",
            "actors",
            "poster_urls",
            "tags",
            "directors",
            "thumb_urls",
            "trailer_urls",
            "extrafanart_urls",
            "scores",
            "external_ids",
            "source_urls",
            "plot",
            "studio",
            "publisher",
            "series",
            "release",
            "release_physical",
            "release_digital",
        )
    }
    ok = await selfcheck(store, [{**current, "lineage_judgment_id": 1}])
    assert [i for i in ok if i.kind != "stale_pointer"] == []
    # 库里多出一个没有记录的值, 另有一部从没记录过的片.
    drift = await selfcheck(
        store,
        [
            {**current, "lineage_judgment_id": 1, "plot": "新增的简介"},
            {**current, "number": "ZZZ-9", "lineage_judgment_id": None},
        ],
    )
    kinds = {(i.number, i.kind, i.field) for i in drift}
    assert ("ABC-001", "no_source_record", "plot") in kinds
    assert ("ZZZ-9", "no_judgment", None) in kinds


def test_product_key_rule_is_generic() -> None:
    assert product_key_of_url("https://video.dmm.co.jp/av/content/?id=abcd00010") == "0:abcd10:"
    assert product_key_of_url("https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=1abcd010/") == "1:abcd10:"
    assert product_key_of_url("https://pics.dmm.co.jp/digital/video/1abcd00010c/1abcd00010cpl.jpg") == "1:abcd10:c"
    assert product_key_of_url("https://other.example/?id=abcd00010") is None
    assert product_key_of_url("https://video.dmm.co.jp/av/content/?id=abcd00010") != product_key_of_url(
        "https://pics.dmm.co.jp/digital/video/1abcd00010c/x.jpg"
    )


def test_verdicts_record_cache_reuse_and_the_task_the_snapshot_really_came_from() -> None:
    """复用缓存的站记 cached=1, snapshot_task_id 沿用上一条判定里同一份内容记的任务 (内容变了就留空, 不冒认这次任务); 新请求的记这次任务."""
    raw = _raw()
    old_sha = payload_sha256(raw["siteA"])
    verdicts = build_verdicts(
        raw,
        excluded=[],
        held=[],
        disputes=[],
        demoted=[],
        durations={},
        failed_sites=[],
        task_id=9,
        fresh={"siteB"},
        prior={"siteA": (old_sha, 4), "siteB": ("other", 3)},
    )
    by_site = {v["site_key"]: v for v in verdicts}
    assert (by_site["siteA"]["cached"], by_site["siteA"]["snapshot_task_id"]) == (1, 4)
    assert (by_site["siteB"]["cached"], by_site["siteB"]["snapshot_task_id"]) == (0, 9)
    changed = build_verdicts(
        raw,
        excluded=[],
        held=[],
        disputes=[],
        demoted=[],
        durations={},
        failed_sites=[],
        task_id=9,
        fresh=set(),
        prior={"siteA": ("different", 4)},
    )
    assert {v["site_key"]: v["snapshot_task_id"] for v in changed}["siteA"] is None


@pytest.mark.asyncio
async def test_judgment_records_the_real_main_group_not_the_field_source_sites(store: LineageStore) -> None:
    raw = _raw()
    result = _result(main_sites=["siteA"], field_sources={"title": "siteB"})
    await record_scrape(
        store, meta=_meta(raw), result=result, snapshots=raw, task_id=1, media_file_id=None, file_duration=None
    )
    [judgment] = await store.rows("identity_judgments", {"number": "ABC-001"})
    assert judgment["main_sites"] == '["siteA"]'


@pytest.mark.asyncio
async def test_reused_sites_are_matched_by_snapshot_key_with_language_suffix(store: LineageStore) -> None:
    """复用旧快照的节点按快照键 (带语言后缀) 记 cached=1, 不能拿站名去对."""
    good = _snap("good", 120, poster="https://img.example/good.jpg")
    raw = {"siteA:ja": good, "siteB:zh_cn": _snap("zh", 120, poster="https://img.example/zh.jpg")}
    result = _result(field_sources={"title": "siteA:ja"})
    result.raw = dict(raw)
    await record_scrape(
        store,
        meta=_meta(raw),
        result=result,
        snapshots=raw,
        task_id=5,
        media_file_id=None,
        file_duration=None,
        reused_sites={"siteB:zh_cn"},
    )
    by_site = {v["site_key"]: v for v in await store.rows("identity_site_verdicts", {"number": "ABC-001"})}
    assert (by_site["siteA:ja"]["cached"], by_site["siteB:zh_cn"]["cached"]) == (0, 1)


@pytest.mark.asyncio
async def test_child_rows_carry_metadata_id(store: LineageStore) -> None:
    """Q154: 逐站结论与字段取值带上判定的条目 id."""
    jid = await store.record_judgment(
        {"metadata_id": 7, "number": "ABC-001", "variant": ""},
        [{"site_key": "siteA", "verdict": "accepted"}],
        [{"field": "title", "value": '"t"', "value_hash": "h", "origin": "site", "source_key": "siteA"}],
        source="scrape",
    )
    conn = await store.connection()
    for table in ("identity_site_verdicts", "field_values"):
        rows = await (await conn.execute(f"SELECT metadata_id FROM {table} WHERE judgment_id = ?", (jid,))).fetchall()
        assert rows and all(r[0] == 7 for r in rows), table


@pytest.mark.asyncio
async def test_child_metadata_id_backfilled_on_open(tmp_path: Path) -> None:
    """Q154 存量: 旧版写下的子表空 metadata_id 在打开时按判定补上, 已有值不动; 只读打开 (重算子进程) 不补、也写不进."""
    path = tmp_path / "lineage.db"
    s = LineageStore(path)
    jid = await s.record_judgment(
        {"metadata_id": 9, "number": "ABC-002", "variant": ""},
        [{"site_key": "siteA", "verdict": "accepted"}],
        [{"field": "title", "value": '"t"', "value_hash": "h", "origin": "site", "source_key": "siteA"}],
        source="scrape",
    )
    conn = await s.connection()
    await conn.execute("UPDATE identity_site_verdicts SET metadata_id = NULL")
    await conn.execute("UPDATE field_values SET metadata_id = NULL")
    await conn.commit()
    await s.close()
    ro = LineageStore(path, read_only=True)
    conn_ro = await ro.connection()
    for table in ("identity_site_verdicts", "field_values"):
        cur = await conn_ro.execute(f"SELECT metadata_id FROM {table} WHERE judgment_id = ?", (jid,))
        values = [r[0] for r in await cur.fetchall()]
        assert values and all(v is None for v in values), table
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        await ro.record_changes("ABC-002", "", [], fields=["title"], source="test")
    await ro.close()
    s2 = LineageStore(path)
    conn2 = await s2.connection()
    for table in ("identity_site_verdicts", "field_values"):
        rows = await (await conn2.execute(f"SELECT metadata_id FROM {table} WHERE judgment_id = ?", (jid,))).fetchall()
        assert rows and all(r[0] == 9 for r in rows), table
    await s2.close()


@pytest.mark.asyncio
async def test_grouped_rows_find_their_verdict_by_the_group_key(store: LineageStore) -> None:
    """r18dev 的剧照 / 外部编号: 来源列是站名, 逐站结论的键带语言, 要按分组键对."""
    key = "r18dev:zh_cn"
    good = _snap("good", 120, poster="https://img.example/good.jpg", external_id="abc001")
    values: dict[str, Any] = {"external_ids": {key: "abc001"}, "extrafanart_urls": {key: ["https://img.example/e.jpg"]}}

    async def scrape(raw: dict[str, Any]) -> None:
        meta = _meta(raw)
        vars(meta).update(values)
        await record_scrape(
            store, meta=meta, result=_result(), snapshots=raw, task_id=1, media_file_id=None, file_duration=None
        )

    await scrape({"siteA": good, key: good})
    await scrape({"siteA": good, key: {**good, "_identity": {"state": "excluded", "at": "t"}}})
    fields = ["external_ids", "extrafanart_urls"]
    current = await trace(store, TraceQuery(verdicts=["excluded"], fields=fields))
    assert sorted(r.field for r in current.rows) == fields
    assert current.suspect_sites == {"ABC-001": ["r18dev"]}
    affected = await trace(store, TraceQuery(ever_affected=True, fields=fields))
    assert len(affected.rows) == 4  # 旧的两行: 同一份快照后来被判为另一部
    assert all("excluded" in r.later_verdicts for r in affected.rows)
    issues = await selfcheck(store, [{"number": "ABC-001", "lineage_judgment_id": 2, **values}])
    assert {i.field for i in issues if i.kind == "barred_source"} == set(fields)


def test_a_poster_borrowed_from_the_stills_is_credited_to_that_site() -> None:
    url = "https://img.example/x-jp-1.jpg"
    raw = {"siteA": _snap("good", 120, poster="https://img.example/other.jpg", extrafanart=[url])}
    meta = _meta(raw, poster_urls=["/api/resources/7"])
    rows = build_values(meta, {}, raw, task_id=1, item_origins={"/api/resources/7": url})
    (row,) = [r for r in rows if r["field"] == "poster_urls"]
    assert (row["origin"], row["source_key"], row["steps"]) == ("site", "siteA", '["from_extrafanart"]')
    assert row["payload_sha256"] == payload_sha256(raw["siteA"])

    # 旧记录写成找不到来源的: 沿用时重新认一次, 原始网址从旧行取
    old = {**row, "origin": "unsourced", "source_key": None, "payload_sha256": None, "steps": None}
    again = build_values(meta, {}, raw, task_id=2, inherit={"poster_urls": [old]})
    (row,) = [r for r in again if r["field"] == "poster_urls"]
    assert (row["origin"], row["source_key"], row["resource_url"]) == ("site", "siteA", url)
