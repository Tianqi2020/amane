"""系列清单来源: r18 镜像与 DMM 的取并集、缺口互补与降级 (r18 用替身, 不连数据库)."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from unittest.mock import AsyncMock, MagicMock

import pytest

from amane.crawlers import series as series_module
from amane.crawlers.models import SeriesRef, SeriesWork
from amane.crawlers.r18dev import R18Database, R18Repository
from amane.crawlers.r18dev.models import R18Named, R18SeriesWork, R18WorkTraits
from amane.crawlers.series import SeriesCatalogSource, SeriesLookupError
from amane.crawlers.series_kinds import RELEVANT_CATEGORY_IDS
from amane.crawlers.sites.dmm import DmmCrawler
from amane.crawlers.sites.dmm_cdn import PICS_CDN
from amane.crawlers.work_number import canonical_number, limited_edition_numbers
from amane.net.errors import FailureReason, SourceError


@asynccontextmanager
async def _null_session() -> AsyncIterator[None]:
    yield None


def _fake_r18_database() -> R18Database:
    database = MagicMock(spec=R18Database)
    database.session.side_effect = _null_session
    return database


def _fake_repo(
    monkeypatch: pytest.MonkeyPatch,
    *,
    series: R18Named | Exception | None = None,
    maker_series: list[R18Named] | Exception | None = None,
    works: list[R18SeriesWork] | Exception | None = None,
    asked: list[tuple[list[str], list[int]]] | None = None,
) -> None:
    log: list[tuple[list[str], list[int]]] = [] if asked is None else asked

    class _Repo:
        def __init__(self, session: object) -> None:
            pass

        async def find_series(self, number: str) -> R18Named | None:
            if isinstance(series, Exception):
                raise series
            return series

        async def list_maker_series(self, number: str) -> list[R18Named]:
            if isinstance(maker_series, Exception):
                raise maker_series
            return maker_series or []

        async def work_traits(self, content_ids: list[str], category_ids: list[int]) -> dict[str, R18WorkTraits]:
            if isinstance(works, Exception):
                raise works
            log.append((content_ids, category_ids))
            return {"abc00001": R18WorkTraits(runtime_mins=300, category_ids=[6003])}

        async def list_series_works(self, series_id: int) -> list[R18SeriesWork]:
            if isinstance(works, Exception):
                raise works
            return works or []

        async def main_maker(self, series_id: int) -> int | None:
            return None  # 不找同名系列 (见 test_series_twins.py)

    monkeypatch.setattr(series_module, "R18Repository", _Repo)


def _dmm(dmm_works: list[SeriesWork], mono_works: list[SeriesWork] | None = None) -> AsyncMock:
    dmm = AsyncMock(spec=DmmCrawler)
    dmm.series_works.return_value = dmm_works
    dmm.mono_series_works.return_value = mono_works or []
    return dmm


def _source(dmm_works: list[SeriesWork], *, with_r18: bool = True) -> SeriesCatalogSource:
    return SeriesCatalogSource(_dmm(dmm_works), _fake_r18_database() if with_r18 else None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("dmm_works", "expected", "mono_asked"),
    [
        # 配信柜台一部都没有: 改取通販柜台的系列一览, 同号的蓝光行并进 DVD 行.
        pytest.param([], {"RBD-001": "通販标题"}, True, id="mono-only"),
        # 配信柜台有作品: 不再翻通販一览 (DVD 行由 r18 镜像补).
        pytest.param([SeriesWork(number="RBD-002", title="配信标题")], {"RBD-002": "配信标题"}, False, id="digital"),
    ],
)
async def test_list_works_falls_back_to_mono_series_list(
    monkeypatch: pytest.MonkeyPatch, dmm_works: list[SeriesWork], expected: dict[str, str], mono_asked: bool
) -> None:
    _fake_repo(monkeypatch, works=[])
    mono = [
        SeriesWork(number="RBD-001", content_id="rbd001", title="通販标题"),
        SeriesWork(number="RBD-001", content_id="rbd001bod", title="通販标题"),
    ]
    dmm = _dmm(dmm_works, mono)

    works = await SeriesCatalogSource(dmm, _fake_r18_database()).list_works("4600001")

    assert {w.number: w.title for w in works} == expected
    assert dmm.mono_series_works.await_count == (1 if mono_asked else 0)


@pytest.mark.asyncio
async def test_list_works_mono_failure_raises() -> None:
    """通販一览请求失败与配信失败一样抛错, 由刷新记成失败, 不当成系列没有作品."""
    dmm = _dmm([])
    dmm.mono_series_works.side_effect = SourceError(FailureReason.NETWORK, detail="连不上")
    with pytest.raises(SourceError):
        await SeriesCatalogSource(dmm, None).list_works("4600001")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "mirror", "expected"),
    [
        # 系列页已被 DMM 删除: 以 r18 镜像的作品为准.
        pytest.param(
            FailureReason.NOT_FOUND, [R18SeriesWork(content_id="abc00001", dvd_id="ABC-001")], ["ABC-001"], id="removed"
        ),
        pytest.param(FailureReason.NOT_FOUND, [], None, id="removed-mirror-empty"),
        pytest.param(FailureReason.NOT_FOUND, RuntimeError("镜像不可用"), None, id="removed-mirror-down"),
        # 被拦、超时、空白页只是没取到: 镜像有作品也照常抛错.
        *(
            pytest.param(reason, [R18SeriesWork(content_id="abc00001", dvd_id="ABC-001")], None, id=str(reason))
            for reason in (
                FailureReason.HTTP_ERROR,
                FailureReason.GEO_RESTRICTED,
                FailureReason.TIMEOUT,
                FailureReason.EMPTY_RESPONSE,
                FailureReason.SERVER_ERROR,
            )
        ),
    ],
)
async def test_list_works_uses_mirror_only_when_series_page_is_gone(
    monkeypatch: pytest.MonkeyPatch,
    reason: FailureReason,
    mirror: list[R18SeriesWork] | Exception,
    expected: list[str] | None,
) -> None:
    _fake_repo(monkeypatch, works=mirror)
    dmm = _dmm([])
    dmm.mono_series_works.side_effect = SourceError(reason, detail="失败")
    source = SeriesCatalogSource(dmm, _fake_r18_database())
    if expected is None:
        with pytest.raises(SourceError) as exc:
            await source.list_works("4600001")
        assert exc.value.reason is reason
    else:
        assert [w.number for w in await source.list_works("4600001")] == expected


@pytest.mark.asyncio
async def test_list_works_unions_by_number_and_dmm_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_repo(
        monkeypatch,
        works=[
            # 同一部片的配信行与通販行 (无 dvd_id 靠 cid 换算) 合并为一条, 通販的 cid 去掉厂商前缀.
            R18SeriesWork(
                content_id="1ymdd454",
                service_code="mono",
                title_ja="通販标题",
                jacket_thumb_url="mono/movie/1ymdd454/1ymdd454pl",
            ),
            R18SeriesWork(content_id="ymdd00454", service_code="digital", dvd_id="ymdd-454", title_ja="r18 标题"),
            # 只有 DVD 版的作品: DMM 配信没有.
            R18SeriesWork(
                content_id="ymds00100",
                service_code="mono",
                dvd_id="YMDS-100",
                title_ja="只有 DVD",
                release_date=date(2020, 1, 2),
                jacket_full_url="https://example.test/full.jpg",
            ),
        ],
    )
    source = _source([SeriesWork(number="YMDD-454", content_id="ymdd00454", title="DMM 标题", release="2026-10-23")])

    works = {w.number: w for w in await source.list_works("4592516")}

    assert sorted(works) == ["YMDD-454", "YMDS-100"]
    both = works["YMDD-454"]
    assert (both.title, both.release, both.content_id) == ("DMM 标题", "2026-10-23", "ymdd00454")
    assert both.cover_url == f"{PICS_CDN}/mono/movie/1ymdd454/1ymdd454pl.jpg"  # DMM 没给封面, 取 r18 补
    only_dvd = works["YMDS-100"]
    assert (only_dvd.title, only_dvd.release, only_dvd.cover_url) == (
        "只有 DVD",
        "2020-01-02",
        "https://example.test/full.jpg",
    )


@pytest.mark.asyncio
async def test_list_works_keeps_every_cover_and_still_candidate(monkeypatch: pytest.MonkeyPatch) -> None:
    """下架片的配信封面会被换成占位图: 合并后保留各行的封面与剧照候选 (DMM 在前), 给图片缓存逐个试."""
    _fake_repo(
        monkeypatch,
        works=[
            R18SeriesWork(
                content_id="1rctd072",
                service_code="mono",
                dvd_id="RCTD-072",
                jacket_full_url="mono/movie/adult/1rctd072/1rctd072pl",
                gallery_full_first="mono/movie/adult/1rctd072/1rctd072jp-1",
                gallery_full_last="mono/movie/adult/1rctd072/1rctd072jp-3",
            ),
            R18SeriesWork(
                content_id="1rctd00072",
                service_code="digital",
                dvd_id="RCTD-072",
                jacket_full_url="digital/video/1rctd00072/1rctd00072pl",
            ),
        ],
    )
    dmm_cover = f"{PICS_CDN}/digital/video/1rctd00072/1rctd00072pl.jpg"
    dmm_stills = [f"{PICS_CDN}/digital/video/1rctd00072/1rctd00072jp-1.jpg"]
    source = _source(
        [SeriesWork(number="RCTD-072", content_id="1rctd00072", cover_url=dmm_cover, still_sets=[dmm_stills])]
    )

    (work,) = await source.list_works("1")

    assert work.cover_url == dmm_cover
    assert work.covers() == [dmm_cover, f"{PICS_CDN}/mono/movie/adult/1rctd072/1rctd072pl.jpg"]
    assert work.still_sets == [
        dmm_stills,
        [f"{PICS_CDN}/mono/movie/adult/1rctd072/1rctd072jp-{n}.jpg" for n in (1, 2, 3)],
    ]


@pytest.mark.asyncio
async def test_list_works_takes_actresses_from_r18_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """DMM 一览给了演员的用 DMM 的; DMM 一览没给演员、或已不列这部作品 (只剩 r18 的行) 时用 r18 的出演女优."""
    _fake_repo(
        monkeypatch,
        works=[
            R18SeriesWork(content_id="abc00001", service_code="digital", dvd_id="ABC-001", actresses=["乙"]),
            R18SeriesWork(content_id="abc00002", service_code="digital", dvd_id="ABC-002", actresses=["丙"]),
            R18SeriesWork(content_id="abc00003", service_code="digital", dvd_id="ABC-003", actresses=["丁", "戊"]),
            R18SeriesWork(content_id="abc00004", service_code="digital", dvd_id="ABC-004"),
        ],
    )
    source = _source(
        [
            SeriesWork(number="ABC-001", content_id="abc00001", actors=["甲"]),
            SeriesWork(number="ABC-002", content_id="abc00002"),
        ]
    )

    works = {w.number: w.actors for w in await source.list_works("1")}

    assert works == {"ABC-001": ["甲"], "ABC-002": ["丙"], "ABC-003": ["丁", "戊"], "ABC-004": []}


class _ActressResult:
    def __init__(self, rows: list[dict[str, object]]) -> None:
        self._rows = rows

    def mappings(self) -> _ActressResult:
        return self

    def all(self) -> list[dict[str, object]]:
        return self._rows


class _SeriesSession:
    """``list_series_works`` 的两条查询: 系列下的作品行, 再按这些 cid 一次取出演女优; 记下每次的语句与参数."""

    def __init__(self, works: list[dict[str, object]], cast: list[dict[str, object]]) -> None:
        self._works = works
        self._cast = cast
        self.calls: list[tuple[str, dict[str, object]]] = []

    async def execute(self, statement: object, params: dict[str, object]) -> _ActressResult:
        sql = str(statement)
        self.calls.append((sql, params))
        if "derived_video_actress" in sql:
            return _ActressResult(self._cast)
        if "FROM derived_video WHERE series_id" in sql:
            return _ActressResult(self._works)
        raise AssertionError(f"未预期的查询: {sql}")


def _cast_row(
    cid: str, kanji: str | None = None, kana: str | None = None, romaji: str | None = None
) -> dict[str, object]:
    return {"content_id": cid, "name_kanji": kanji, "name_kana": kana, "name_romaji": romaji}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cast", "expected"),
    [
        pytest.param([], {"abc00001": [], "abc00002": []}, id="no-actress"),
        # 汉字名优先, 没有汉字名用假名, 都没有用罗马字; 顺序照查询结果 (按片里的出演顺序).
        pytest.param(
            [
                _cast_row("abc00001", kanji="甲", kana="こう", romaji="Kou"),
                _cast_row("abc00001", kana="おつ", romaji="Otsu"),
                _cast_row("abc00002", romaji="Hei"),
            ],
            {"abc00001": ["甲", "おつ"], "abc00002": ["Hei"]},
            id="name-fallback",
        ),
        # 同名只留一个; 名字全空的行不出空串.
        pytest.param(
            [_cast_row("abc00001", kanji="甲"), _cast_row("abc00001", kanji="甲"), _cast_row("abc00002")],
            {"abc00001": ["甲"], "abc00002": []},
            id="dedupe-and-blank",
        ),
    ],
)
async def test_repository_series_works_carry_actresses(
    cast: list[dict[str, object]], expected: dict[str, list[str]]
) -> None:
    session = _SeriesSession(
        [{"content_id": "abc00001", "dvd_id": "ABC-001"}, {"content_id": "abc00002", "dvd_id": "ABC-002"}], cast
    )

    works = await R18Repository(session).list_series_works(42)  # type: ignore[arg-type]

    assert {w.content_id: w.actresses for w in works} == expected
    assert session.calls[1][1] == {"cids": ["abc00001", "abc00002"]}  # 一次查完这一系列, 不逐部查


@pytest.mark.asyncio
async def test_repository_empty_series_skips_actress_query() -> None:
    session = _SeriesSession([], [_cast_row("abc00001", kanji="甲")])

    assert await R18Repository(session).list_series_works(42) == []  # type: ignore[arg-type]
    assert len(session.calls) == 1


def test_dmm_series_still_guesses() -> None:
    from amane.crawlers.sites.dmm import SERIES_STILL_GUESSES, series_still_guesses

    urls = series_still_guesses("ymdd00454")
    assert len(urls) == SERIES_STILL_GUESSES
    assert urls[0] == f"{PICS_CDN}/digital/video/ymdd00454/ymdd00454jp-1.jpg"
    assert urls[-1].endswith(f"jp-{SERIES_STILL_GUESSES}.jpg")


@pytest.mark.asyncio
@pytest.mark.parametrize("series_id", ["4592516", "not-a-number"])
async def test_list_works_r18_failure_or_bad_id_keeps_dmm_result(
    monkeypatch: pytest.MonkeyPatch, series_id: str
) -> None:
    _fake_repo(monkeypatch, works=RuntimeError("connection refused"))
    source = _source([SeriesWork(number="A-1")])
    if series_id.isdigit():  # (fork) 查失败要让调用方知道 (据此不改在列标记), DMM 的作品随错误带出
        with pytest.raises(SeriesLookupError) as failed:
            await source.list_works(series_id)
        works = failed.value.works
    else:
        works = await source.list_works(series_id)
    assert [w.number for w in works] == ["A-001"]


@pytest.mark.asyncio
async def test_list_works_without_r18_database() -> None:
    source = _source([SeriesWork(number="A-1")], with_r18=False)
    assert [w.number for w in await source.list_works("1")] == ["A-001"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("series", "with_r18", "expected"),
    [
        (R18Named(id=4592516, name_ja="系列名"), True, SeriesRef(id="4592516", name="系列名")),
        (R18Named(id=7, name_en="English"), True, SeriesRef(id="7", name="English")),
        (R18Named(id=None), True, None),
        (None, True, None),
        (R18Named(id=1), False, None),
    ],
)
async def test_r18_series(
    monkeypatch: pytest.MonkeyPatch, series: R18Named | Exception | None, with_r18: bool, expected: SeriesRef | None
) -> None:
    _fake_repo(monkeypatch, series=series)
    assert await _source([], with_r18=with_r18).r18_series("YMDD-454") == expected


@pytest.mark.asyncio
async def test_r18_series_lookup_failure_is_not_no_series(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_repo(monkeypatch, series=RuntimeError("down"))
    with pytest.raises(SeriesLookupError):
        await _source([], with_r18=True).r18_series("YMDD-454")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("YUJ-5", "YUJ-005"),
        ("YUJ-005", "YUJ-005"),
        ("YUJ-028", "YUJ-028"),
        ("YUJ-28", "YUJ-028"),
        ("1START-331", "START-331"),
        ("START-331", "START-331"),
        ("1SDMF-11", "SDMF-011"),
        ("414MOON-20", "MOON-020"),
        ("2ROYD157", "ROYD-157"),
        ("2WSA-1", "WSA-001"),
        ("1SGKI-110", "SGKI-110"),
        ("h_1324yuj00005", "YUJ-005"),
        ("h_1324yuj00005so", "YUJ-005"),
        ("13dss00123tk", "DSS-123"),
        ("ssis00001hd", "SSIS-001"),
        ("abp1000", "ABP-1000"),
        ("  yuj-5 ", "YUJ-005"),
        ("", ""),
        ("   ", ""),
        ("12345", "12345"),
        ("abc", "ABC"),
        ("a-b-c", "A-B-C"),
    ],
)
def test_canonical_number(raw: str, expected: str) -> None:
    assert canonical_number(raw) == expected


@pytest.mark.asyncio
async def test_list_works_merges_number_spellings(monkeypatch: pytest.MonkeyPatch) -> None:
    dmm = MagicMock(spec=DmmCrawler)
    dmm.series_works = AsyncMock(
        return_value=[
            SeriesWork(number="YUJ-28", content_id="yuj00028", title="DMM"),
            SeriesWork(number="1START-331", content_id="1start00331"),
        ]
    )
    _fake_repo(
        monkeypatch,
        works=[
            R18SeriesWork(
                content_id="yuj00028", dvd_id="YUJ-028", title_ja=None, release_date=None, service_code="digital"
            )
        ],
    )
    source = SeriesCatalogSource(dmm, _fake_r18_database())
    works = await source.list_works("1")
    assert sorted(w.number for w in works) == ["START-331", "YUJ-028"]
    assert next(w for w in works if w.number == "YUJ-028").title == "DMM"


@pytest.mark.parametrize(
    ("numbers", "expected"),
    [
        (["XVSR-886", "DKXVSR-886", "TKXVSR-886"], {"DKXVSR-886", "TKXVSR-886"}),
        (["XVSR-886", "dkxvsr-886"], {"DKXVSR-886"}),
        (["DKXVSR-886"], set()),  # 主作品不在清单里: 仍是独立作品
        (["XVSR-886", "DKXVSR-887"], set()),  # 番号不同
        (["DK-886", "-886"], set()),  # 去掉前缀后没有字母
        (["DKS-1", "S-1"], {"DKS-001"}),
        (["TKTK-5", "TK-5"], {"TKTK-005"}),
        ([], set()),
        (["", "12345"], set()),
    ],
)
def test_limited_edition_numbers(numbers: list[str], expected: set[str]) -> None:
    assert limited_edition_numbers(numbers) == expected


@pytest.mark.asyncio
async def test_list_works_replaces_ps_preview_with_landscape_cover(monkeypatch: pytest.MonkeyPatch) -> None:
    """通贩条目常只给 ps.jpg (147x200 预览小图): 封面换成同目录的 pl.jpg, 不留 ps; 非 ps 的原样."""
    _fake_repo(
        monkeypatch,
        works=[
            R18SeriesWork(
                content_id="1start371ec",
                service_code="mono",
                dvd_id="START-371-EC",
                jacket_full_url=None,
                jacket_thumb_url="mono/movie/adult/1start371ec/1start371ecps",
            )
        ],
    )
    source = _source([SeriesWork(number="ABC-001", cover_url=f"{PICS_CDN}/mono/movie/adult/x/xps.jpg")])
    works = {w.number: w for w in await source.list_works("1")}
    assert works["ABC-001"].covers() == [f"{PICS_CDN}/mono/movie/adult/x/xpl.jpg"]
    assert works["START-371-EC"].covers() == [f"{PICS_CDN}/mono/movie/adult/1start371ec/1start371ecpl.jpg"]


@pytest.mark.asyncio
async def test_work_traits_asks_only_the_relevant_categories_and_degrades(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[tuple[list[str], list[int]]] = []
    _fake_repo(monkeypatch, asked=asked)
    traits = await _source([]).work_traits(["abc00001", "abc00002"])
    assert traits == {"abc00001": R18WorkTraits(runtime_mins=300, category_ids=[6003])}
    assert asked == [(["abc00001", "abc00002"], sorted(RELEVANT_CATEGORY_IDS))]

    assert await _source([], with_r18=False).work_traits(["abc00001"]) is None  # 没配镜像: 调用方只按标题规则
    _fake_repo(monkeypatch, works=RuntimeError("db down"))
    with pytest.raises(SeriesLookupError):  # (fork) 查失败与查不到分开
        await _source([]).work_traits(["abc00001"])


@pytest.mark.asyncio
async def test_list_works_one_entry_per_cid_and_repaired_numbers(monkeypatch: pytest.MonkeyPatch) -> None:
    """DMM 与 r18 给同一 cid 的番号不同 -> 留与 cid 一致的那条; 门店码与商品尾巴不留在番号里."""
    _fake_repo(
        monkeypatch,
        works=[
            R18SeriesWork(content_id="24vdd015", service_code="mono", dvd_id="RDTD-174", title_ja="同一部"),
            R18SeriesWork(content_id="t2800582", service_code="digital", dvd_id="T28-582", title_ja="T28"),
        ],
    )
    source = _source(
        [
            SeriesWork(number="VDD-015", content_id="24vdd015", title="DMM 标题", release="2007-09-06"),
            SeriesWork(number="55T28-582", content_id="55t2800582", title="T28 标题"),
            SeriesWork(number="SSIS-195", content_id="ssis00195", title="原片"),
            SeriesWork(number="SSIS00195RE-1", content_id="ssis00195re01", title="重发"),
        ]
    )

    works = {w.number: w for w in await source.list_works("1")}

    assert sorted(works) == ["SSIS-195", "T28-582", "VDD-015"]
    assert works["VDD-015"].title == "DMM 标题"  # r18 的 RDTD-174 并进同 cid 的 VDD-015
    assert works["T28-582"].title == "T28 标题"
    assert works["SSIS-195"].title == "原片"


@pytest.mark.asyncio
async def test_list_works_standard_product_wins_and_padded_cids_and_english_titles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同号的普通商品与特典版 / 分片商品并成一条时普通商品为准; 补零过多的配信 cid 按 cid 取番号、按同一览的数字标签重拆;
    镜像里日文标题为空的用英文标题."""
    _fake_repo(
        monkeypatch,
        works=[
            R18SeriesWork(content_id="1nhdtb000720", service_code="digital", title_ja="豪華版"),
            R18SeriesWork(content_id="1nhdtb00720b", service_code="digital", title_ja="分片 B"),
            R18SeriesWork(content_id="ab00007", service_code="digital", dvd_id="AB-007", title_en="English only"),
            R18SeriesWork(content_id="ab00008", service_code="digital", dvd_id="AB-008"),
        ],
    )
    source = _source(
        [
            SeriesWork(number="SDJS-344", content_id="1sdjs00344v", title="【特典版】片名"),
            SeriesWork(number="SDJS-344", content_id="1sdjs00344", title="片名", release="2026-01-06"),
            SeriesWork(number="T0-38003", content_id="55t038003", title="T38 第三部"),
            SeriesWork(number="T38-33", content_id="55t3800033", title="T38 第三十三部"),
        ]
    )

    works = {w.number: w for w in await source.list_works("1")}

    assert sorted(works) == ["AB-007", "AB-008", "NHDTB-720", "SDJS-344", "T38-003", "T38-033"]
    assert (works["SDJS-344"].content_id, works["SDJS-344"].title) == ("1sdjs00344", "片名")
    assert (works["NHDTB-720"].content_id, works["NHDTB-720"].title) == ("1nhdtb000720", "豪華版")
    assert works["T38-003"].content_id == "55t038003"
    assert (works["AB-007"].title, works["AB-008"].title) == ("English only", None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("found", "with_r18", "expected"),
    [
        # 只有英文名的认不了日文系列名, 不给
        (
            [R18Named(id=7, name_ja="甲"), R18Named(id=8, name_en="B"), R18Named(name_ja="丙")],
            True,
            [SeriesRef(id="7", name="甲")],
        ),
        ([], True, []),
        ([R18Named(id=7, name_ja="甲")], False, []),
    ],
)
async def test_r18_maker_series(
    monkeypatch: pytest.MonkeyPatch, found: list[R18Named] | Exception, with_r18: bool, expected: list[SeriesRef]
) -> None:
    _fake_repo(monkeypatch, maker_series=found)
    assert await _source([], with_r18=with_r18).r18_maker_series("YMDD-454") == expected


@pytest.mark.asyncio
async def test_failed_maker_series_lookup_is_not_an_empty_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """(fork) 查失败抛出, 不当成「没有同名系列」."""
    _fake_repo(monkeypatch, maker_series=RuntimeError("down"))
    with pytest.raises(SeriesLookupError):
        await _source([]).r18_maker_series("YMDD-454")


@pytest.mark.asyncio
async def test_failed_mirror_query_hands_back_the_dmm_works(monkeypatch: pytest.MonkeyPatch) -> None:
    """(fork) 官方资料库查失败: 带着 DMM 的作品抛出, 调用方据此不改在列标记."""
    _fake_repo(monkeypatch, works=RuntimeError("down"))
    with pytest.raises(SeriesLookupError) as caught:
        await _source([SeriesWork(number="SSIS-195", content_id="ssis00195")]).list_works("1")
    assert [w.number for w in caught.value.works] == ["SSIS-195"]
