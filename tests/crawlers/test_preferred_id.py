"""库里已核实的 content_id 优先 (``SearchQuery.preferred_ids``): 来源挑商品 (r18dev 行 / DMM 页) 与年份线索 / 片长的先后, 版次核对, 回落."""

import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import structlog

from amane.aggregate.engine import _contradicts_hint
from amane.crawlers.http import HttpClient
from amane.crawlers.models import FileDuration, MediaMetadata, SearchHint, SearchQuery
from amane.crawlers.preferred_id import (
    cid_of,
    edition_compatible,
    is_physical_page,
    preferred_for,
    same_cid,
    same_product,
)
from amane.crawlers.r18dev import R18Repository
from amane.crawlers.r18dev.repository import pick_preferred_row
from amane.crawlers.sites.dmm import DmmCrawler


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("ssis00497", "ssis00497"),
        (" SSIS00497 ", "ssis00497"),
        ("https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=SSIS00497/", "ssis00497"),
        ("", None),
        (None, None),
        (12, None),
    ],
)
def test_cid_of(value: object, expected: str | None) -> None:
    assert cid_of(value) == expected


@pytest.mark.parametrize(
    ("first", "second", "same"),
    [
        ("ssis00497", "ssis497", True),  # 补零写法不同
        ("ssis00497", "1ssis00497", False),  # 店铺前缀不同
        ("ssis00497", "ssis00497v", False),  # 后缀不同
        ("ssis00497", None, False),
        ("???", "???", True),  # 拆不出的退回字符串比较
    ],
)
def test_same_cid(first: str, second: str | None, same: bool) -> None:
    assert same_cid(first, second) is same


@pytest.mark.parametrize(
    ("number", "variant", "cid", "url", "years", "ok"),
    [
        ("SSIS-497", "", "ssis00497", None, (), True),
        ("SSIS-497", "", "1ssis00497", None, (), True),  # 店铺前缀不限
        ("SSIS-497", "", "ssis00498", None, (), False),  # 番号对不上
        ("SSIS-497", "", "sssis00497", None, (), False),  # 字母前缀不同
        ("SSIS-497", "", "ssis00497so", None, (), False),  # 再版: 普通番号的 cid 后缀必须为空
        ("SSIS-497", "", "ssis00497dod", None, (), False),
        ("SSIS-497", "", "ssis00497re", None, (), False),
        ("SSIS-497", "", "ssis00497rejo", None, (), False),
        ("ABP-937", "", "118abp00937bod", None, (), False),  # 蓝光商品不当普通版
        ("ABP-937", "", "118abp00937bodr", None, (), False),  # 蓝光租赁
        ("MUGE-003", "", "2muge003", "https://www.dmm.co.jp/rental/-/detail/=/cid=2muge003/", (), False),  # 租赁柜台
        ("MUGE-003", "", "muge003r", None, (), False),  # 租赁后缀
        ("SDDE-733", "", "1sdde00733v", None, (), False),  # 普通番号不取特典版 cid
        ("SDDE-733", "", "sdde00733ai", None, (), False),  # 重制版
        ("SDDE-733-V", "", "1sdde00733v", None, (), True),  # 番号自带特典后缀: cid 后缀就是它
        ("SDDE-733-V", "", "1sdde00733", None, (), False),
        ("SDDE-733-V", "", "1sdde00733ex", None, (), False),
        ("BUG-023", "2008", "bug00023", None, (2008,), True),  # variant 是年份: 来源年份对得上
        ("BUG-023", "2008", "bug00023", None, (2009,), True),  # 差一年 (跨年发售) 仍对得上
        ("BUG-023", "2008", "h_918bug023", None, (2018,), False),  # 差十年: 是另一部
        ("BUG-023", "2008", "bug00023", None, (), True),  # 来源没给年份不判
        ("BUG-023", "2", "bug00023", None, (2018,), True),  # 序号 variant 不判年份
    ],
)
def test_edition_compatible(
    number: str, variant: str, cid: str, url: str | None, years: tuple[int, ...], ok: bool
) -> None:
    assert edition_compatible(number, variant, cid, source_url=url, years=years) is ok


@pytest.mark.parametrize(
    ("number", "kind", "ok"),
    [
        ("SSIS-497", None, True),
        ("SSIS-497", "standard", True),
        ("SSIS-497", "bluray", False),  # 只靠标题认出的蓝光: cid 看不出来, 快照自己标了版次
        ("SSIS-497", "special", False),
        ("SSIS-497", "reissue", False),
        ("SSIS-497-V", "special", True),  # 番号自带特典后缀的可以是特典版
        ("SSIS-497-V", "bluray", False),
    ],
)
def test_the_snapshots_own_edition_kind_must_be_standard(number: str, kind: str | None, ok: bool) -> None:
    cid = "ssis00497v" if number.endswith("-V") else "ssis00497"
    assert edition_compatible(number, "", cid, edition_kind=kind) is ok


_DIGITAL = "https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=ssis00497/"
_MONO_PAGE = "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=ssis00497/"


@pytest.mark.parametrize(
    ("found", "wanted", "same"),
    [
        (_DIGITAL, _DIGITAL, True),
        (_DIGITAL, "ssis00497", True),  # 只有 cid 的一边不判柜台
        ("ssis00497", _MONO_PAGE, True),
        (_DIGITAL, _MONO_PAGE, False),  # 配信与通販分开
        (_MONO_PAGE, _DIGITAL, False),
        (_DIGITAL, "https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=ssis00498/", False),
        (_DIGITAL, None, False),
    ],
)
def test_same_product_keeps_digital_and_physical_pages_apart(found: str, wanted: str | None, same: bool) -> None:
    assert same_product(found, wanted) is same
    assert is_physical_page(_MONO_PAGE) and not is_physical_page(_DIGITAL) and not is_physical_page("ssis00497")


def test_preferred_for_takes_the_site_name_without_language_suffix() -> None:
    query = SearchQuery("A-1", preferred_ids={"r18dev": "a00001"})
    assert preferred_for(query, "r18dev:jp") == "a00001"
    assert preferred_for(query, "dmm") is None
    assert preferred_for(SearchQuery("A-1"), "r18dev") is None


# ---- r18dev: 同号多行 ----


def _row(cid: str, service: str, year: int, maker: int = 1, title: str = "同じ題名") -> dict:
    return {
        "content_id": cid,
        "service_code": service,
        "dvd_id": "ABC-123",
        "maker_id": maker,
        "title_ja": title,
        "release_date": datetime.date(year, 6, 1),
    }


_OLD = _row("abc00123", "digital", 2009, maker=1)  # digital 2009
_MONO = _row("abc123", "mono", 2015, maker=1)  # 同一部片的 mono, 年份不同 (配信与实体发行年不同)
_NEW = _row("1abc00123", "digital", 2015, maker=2, title="全然違う作品")  # 同号另一部片 (2015)


class _Repo(R18Repository):
    """只测选行: 查询与版本重选换成假的, 记下最终选中的主行."""

    def __init__(self, rows: list[dict]) -> None:
        super().__init__(None)  # type: ignore[arg-type]
        self.rows = rows
        self.finished: list[tuple[str, str | None]] = []

    async def find_video_rows(self, number: str) -> list[dict]:
        return self.rows

    async def _finish_detail(self, number, row, mono_row, year, file_duration):  # type: ignore[no-untyped-def,override]
        self.finished.append((row["content_id"], mono_row["content_id"] if mono_row else None))
        return object()


def test_pick_preferred_row_pairs_the_digital_row_with_its_mono_partner() -> None:
    assert pick_preferred_row([_OLD, _MONO, _NEW], "ABC00123") == (_OLD, _MONO)
    assert pick_preferred_row([_OLD, _MONO, _NEW], "1abc00123") == (_NEW, None)  # 另一部片的主行不拿这条通販行
    assert pick_preferred_row([_OLD, _MONO, _NEW], "zzz") is None


@pytest.mark.asyncio
async def test_a_physical_row_is_not_pinned_when_the_same_film_has_a_digital_row() -> None:
    """MOGI-096: 偏好是通販行 (裸 cid, 认不出是通販), 同一部片有配信行: 不钉, 照常选."""
    digital = _row("1mogi00096", "digital", 2015)
    mono = _row("1mogi096", "mono", 2015)
    repo = _Repo([digital, mono])
    await repo.get_detail("ABC-123", None, None, None, preferred_cid="1mogi096")
    assert repo.finished == [("1mogi00096", "1mogi096")]
    only_mono = _Repo([mono, _NEW])  # 只有通販行的片照钉
    await only_mono.get_detail("ABC-123", 2015, None, None, preferred_cid="1mogi096")
    assert only_mono.finished == [("1mogi096", None)]


@pytest.mark.asyncio
async def test_verified_id_beats_the_year_hint() -> None:
    """年份线索落在 2015: 启发式选 1abc00123; 库里已核实的是 abc00123 (2009), 选它, 并记一条 info (带启发式本来的选择).

    只测爬虫这一层: 与年份线索冲突的快照在处理器那一层根本拿不到偏好 (见 ``test_a_clashing_strong_hint_blocks_the_preference``).
    """
    repo = _Repo([_OLD, _MONO, _NEW])
    with structlog.testing.capture_logs() as logs:
        await repo.get_detail("ABC-123", 2015, None, SearchHint(year=2015), preferred_cid="abc00123")
    assert repo.finished == [("abc00123", "abc123")]
    (info,) = [log for log in logs if log["log_level"] == "info"]
    assert (info["number"], info["content_id"], info["heuristic"]) == ("ABC-123", "abc00123", "1abc00123")


@pytest.mark.asyncio
async def test_verified_id_beats_the_file_duration_selection_that_would_be_undecided() -> None:
    """两部片的片长都在容差内分不开, 没有偏好时这一来源不供值; 有偏好时选它."""
    first = {**_OLD, "runtime_mins": 120}
    second = {**_NEW, "runtime_mins": 124}
    duration = FileDuration(122 * 60, tolerance_percent=10.0, tolerance_minutes=5.0)
    plain = _Repo([first, second])
    assert await plain.get_detail("ABC-123", None, duration, None) is None
    preferred = _Repo([first, second])
    await preferred.get_detail("ABC-123", None, duration, None, preferred_cid="1abc00123")
    assert [cid for cid, _ in preferred.finished] == ["1abc00123"]


@pytest.mark.asyncio
async def test_same_choice_as_the_heuristic_logs_nothing_at_info() -> None:
    repo = _Repo([_OLD, _MONO, _NEW])
    with structlog.testing.capture_logs() as logs:
        await repo.get_detail("ABC-123", 2015, None, None, preferred_cid="1abc00123")
    assert repo.finished == [("1abc00123", None)]
    assert [log for log in logs if log["log_level"] == "info"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("preferred", [None, "not-a-candidate"])
async def test_without_a_usable_preference_the_original_logic_decides(preferred: str | None) -> None:
    """没有已有 id, 或已有 id 不在候选里: 行为与原来一样 (年份线索选 2015 那部); 后者记一条 debug."""
    repo = _Repo([_OLD, _MONO, _NEW])
    with structlog.testing.capture_logs() as logs:
        await repo.get_detail("ABC-123", 2015, None, None, preferred_cid=preferred)
    assert repo.finished == [("1abc00123", None)]
    missing = [log for log in logs if log["event"] == "preferred content_id not among candidates"]
    assert len(missing) == (0 if preferred is None else 1)
    assert all(log["log_level"] == "debug" for log in missing)


# ---- DMM: 同号多页 ----

_BUGSERIES = "https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=bug00023/"  # 奉行 2008, 120 分
_GOLDBUG = "https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=h_918bug023/"  # ゴールドバグ 2018, 131 分


def _film(runtime: int, studio: str, release: str, title: str, actor: str) -> MediaMetadata:
    return MediaMetadata.model_validate(
        {
            "number": "BUG-023",
            "title": title,
            "runtime": runtime,
            "studio": studio,
            "release": release,
            "actors": [actor],
        }
    )


_PAGES = {
    _BUGSERIES: _film(120, "奉行", "2008-03-01", "奉行の作品", "別人花子"),
    _GOLDBUG: _film(131, "ゴールドバグ", "2018-12-21", "バミューダの作品", "ひなた澪"),
}


def _crawler(urls: list[str]) -> DmmCrawler:
    crawler = DmmCrawler(AsyncMock(spec=HttpClient))

    async def search(_query: SearchQuery) -> list[str]:
        return urls

    async def scrape(url: str, _options: object) -> MediaMetadata | None:
        return _PAGES.get(url)

    crawler._search_urls = search  # type: ignore[method-assign]
    crawler._scrape = scrape  # type: ignore[method-assign]
    return crawler


@pytest.mark.asyncio
async def test_dmm_verified_id_beats_the_year_hint_and_logs_the_override() -> None:
    """年份线索 2008 指向奉行 (也排在搜索第一); 库里已核实的是ゴールドバグ: 选它, 不被线索冲突丢掉.

    只测爬虫这一层: 与年份线索冲突的快照在处理器那一层根本拿不到偏好 (见 ``test_a_clashing_strong_hint_blocks_the_preference``).
    """
    query = SearchQuery("BUG-023", hint=SearchHint(year=2008), preferred_ids={"dmm": "h_918bug023"})
    with structlog.testing.capture_logs() as logs:
        meta = await _crawler([_BUGSERIES, _GOLDBUG]).fetch(query)
    assert meta is not None and meta.studio == "ゴールドバグ"
    (info,) = [log for log in logs if log["event"] == "verified content_id pinned the primary page"]
    assert (info["content_id"], info["search_first"], info["skipped"]) == ("h_918bug023", "bug00023", ["hint_pick"])
    assert info["search_first_differs"] is True


@pytest.mark.asyncio
async def test_dmm_verified_id_decides_when_the_file_duration_cannot() -> None:
    """文件 125.5 分: 两部都在容差内分不开, 没有偏好时这一来源不写入; 有偏好时按它."""
    duration = FileDuration(125.5 * 60, tolerance_percent=10.0, tolerance_minutes=5.0)
    assert await _crawler([_BUGSERIES, _GOLDBUG]).fetch(SearchQuery("BUG-023", file_duration=duration)) is None
    query = SearchQuery("BUG-023", file_duration=duration, preferred_ids={"dmm": "bug00023"})
    with structlog.testing.capture_logs() as logs:
        meta = await _crawler([_BUGSERIES, _GOLDBUG]).fetch(query)
    assert meta is not None and meta.studio == "奉行"
    # 钉选的恰好排第一, 也要写明跳过了按片长挑页 (不只在「不是排第一」时才记)
    (info,) = [log for log in logs if log["event"] == "verified content_id pinned the primary page"]
    assert info["skipped"] == ["duration_pick"] and info["search_first_differs"] is False


@pytest.mark.asyncio
async def test_dmm_pinning_logs_nothing_when_there_was_no_pick_to_skip() -> None:
    """只有一个候选、没有线索也没有片长: 没有挑页可跳过, 也就没有这条日志."""
    query = SearchQuery("BUG-023", preferred_ids={"dmm": "bug00023"})
    with structlog.testing.capture_logs() as logs:
        meta = await _crawler([_BUGSERIES]).fetch(query)
    assert meta is not None
    assert [log for log in logs if log["event"] == "verified content_id pinned the primary page"] == []


@pytest.mark.asyncio
async def test_dmm_never_pins_a_physical_page_so_the_digital_page_still_merges() -> None:
    """库里 external_id 是通販页 (配信页当时可能只是请求失败): 不钉它, 照常选页与合并."""
    mono = "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=bug00023/"
    query = SearchQuery("BUG-023", hint=SearchHint(year=2018), preferred_ids={"dmm": mono})
    with structlog.testing.capture_logs() as logs:
        meta = await _crawler([_BUGSERIES, _GOLDBUG]).fetch(query)
    assert meta is not None and meta.studio == "ゴールドバグ"  # 按线索 2018, 与没有偏好时一样
    assert [log for log in logs if log["event"] == "verified content_id pinned the primary page"] == []


_BUGSERIES_MONO = "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=bug023/"  # 奉行那部的通販页 (家族同 _BUGSERIES)


@pytest.mark.asyncio
async def test_dmm_pinned_page_does_not_merge_another_familys_physical_page() -> None:
    """钉选ゴールドバグ (h_918 家族) 时跳过了按片长挑片: 奉行家族的通販页没判过是不是同一部片, 不拿来合并 (发售日不能变成 2008)."""
    pages = {**_PAGES, _BUGSERIES_MONO: _film(120, "奉行", "2008-03-01", "奉行の作品", "別人花子")}
    crawler = _crawler([_BUGSERIES, _GOLDBUG, _BUGSERIES_MONO])

    async def scrape(url: str, _options: object) -> MediaMetadata | None:
        return pages.get(url)

    crawler._scrape = scrape  # type: ignore[method-assign]
    query = SearchQuery("BUG-023", preferred_ids={"dmm": "h_918bug023"})
    with structlog.testing.capture_logs() as logs:
        meta = await crawler.fetch(query)
    assert meta is not None and meta.studio == "ゴールドバグ"
    assert str(meta.release) == "2018-12-21"
    (info,) = [log for log in logs if log["event"] == "pinned page keeps only its own product family"]
    assert info["dropped"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("title", "merged"), [("バミューダの作品", True), ("バミューダの作品 総集編", False)])
async def test_dmm_pinned_page_merges_the_same_work_under_another_store_prefix(title: str, merged: bool) -> None:
    """通販页的店铺前缀与钉选的配信页不同: 标题一字不差且发售日同一天才合并."""
    digital = _film(131, "ゴールドバグ", "2018-12-21", "バミューダの作品", "ひなた澪")
    digital.release_physical = None
    mono = _film(131, "ゴールドバグ", "2018-12-21", title, "ひなた澪")
    mono.release_physical = mono.release
    pages = {_BUGSERIES: _PAGES[_BUGSERIES], _GOLDBUG: digital, _BUGSERIES_MONO: mono}
    crawler = _crawler([_BUGSERIES, _GOLDBUG, _BUGSERIES_MONO])

    async def scrape(url: str, _options: object) -> MediaMetadata | None:
        return pages.get(url)

    crawler._scrape = scrape  # type: ignore[method-assign]
    meta = await crawler.fetch(SearchQuery("BUG-023", preferred_ids={"dmm": "h_918bug023"}))

    assert meta is not None
    assert (meta.release_physical is not None) is merged


@pytest.mark.asyncio
async def test_dmm_pinned_page_still_merges_its_own_familys_physical_page() -> None:
    """钉选奉行 (无前缀家族): 同家族的通販页照常合并, 别的家族 (h_918) 去掉."""
    pages = {**_PAGES, _BUGSERIES_MONO: _film(120, "奉行", "2008-02-15", "奉行の作品", "別人花子")}
    crawler = _crawler([_BUGSERIES, _GOLDBUG, _BUGSERIES_MONO])

    async def scrape(url: str, _options: object) -> MediaMetadata | None:
        return pages.get(url)

    crawler._scrape = scrape  # type: ignore[method-assign]
    meta = await crawler.fetch(SearchQuery("BUG-023", preferred_ids={"dmm": "bug00023"}))
    assert meta is not None and meta.studio == "奉行"
    assert str(meta.release) == "2008-02-15"  # 实体发售日优先: 通販页合并了


@pytest.mark.asyncio
async def test_dmm_pins_only_the_same_counter_as_the_verified_page() -> None:
    """已核实的是配信页: 同 cid 的通販候选不算 (配信与通販分开)."""
    mono = "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=bug00023/"
    query = SearchQuery("BUG-023", preferred_ids={"dmm": _GOLDBUG})
    crawler = _crawler([mono, _GOLDBUG])
    meta = await crawler.fetch(query)
    assert meta is not None and meta.studio == "ゴールドバグ"


@pytest.mark.asyncio
@pytest.mark.parametrize("preferred", [None, "zzz00001"])
async def test_dmm_without_a_usable_preference_keeps_the_original_pick(preferred: str | None) -> None:
    """没有已有 id / 已有 id 不在候选里: 年份线索 2018 照旧选ゴールドバグ."""
    query = SearchQuery(
        "BUG-023", hint=SearchHint(year=2018), preferred_ids=None if preferred is None else {"dmm": preferred}
    )
    with structlog.testing.capture_logs() as logs:
        meta = await _crawler([_BUGSERIES, _GOLDBUG]).fetch(query)
    assert meta is not None and meta.studio == "ゴールドバグ"
    assert [log for log in logs if log["event"] == "verified content_id pinned the primary page"] == []
    missing = [log for log in logs if log["event"] == "preferred content_id not among candidates"]
    assert len(missing) == (0 if preferred is None else 1) and all(log["log_level"] == "debug" for log in missing)


@pytest.mark.asyncio
async def test_dmm_edition_reselect_still_runs_after_pinning(monkeypatch: pytest.MonkeyPatch) -> None:
    """钉选只换了「选哪一页」; 之后按文件片长重选版次 (``resolve_edition``) 照旧, 锚点是钉选的那一页."""
    calls: list[str] = []

    async def spy(query, primary, urls, result, hooks):  # type: ignore[no-untyped-def]
        calls.append(primary)
        return primary, result

    monkeypatch.setattr("amane.crawlers.sites.dmm.resolve_edition", spy)
    duration = FileDuration(125.5 * 60, tolerance_percent=10.0, tolerance_minutes=5.0)
    query = SearchQuery("BUG-023", file_duration=duration, preferred_ids={"dmm": _GOLDBUG})
    meta = await _crawler([_BUGSERIES, _GOLDBUG]).fetch(query)
    assert meta is not None and meta.studio == "ゴールドバグ"
    assert calls == [_GOLDBUG]


@pytest.mark.asyncio
async def test_dmm_switch_to_the_physical_edition_still_works_after_pinning(monkeypatch: pytest.MonkeyPatch) -> None:
    """钉选的配信页片长与文件差得很远: 照旧改用片长吻合的实体版 (钉选不关掉「改用实体版」)."""
    mono_url = DmmCrawler._physical_url("BUG-023")
    assert mono_url is not None
    _PAGES[mono_url] = _film(60, "奉行", "2008-03-01", "奉行の作品", "別人花子")
    try:
        duration = FileDuration(60 * 60, tolerance_percent=10.0, tolerance_minutes=5.0)
        query = SearchQuery("BUG-023", file_duration=duration, preferred_ids={"dmm": _BUGSERIES})
        crawler = _crawler([_BUGSERIES, _GOLDBUG])
        monkeypatch.setattr(crawler, "_r18_mono_cids", AsyncMock(return_value=[]))
        meta = await crawler.fetch(query)
    finally:
        _PAGES.pop(mono_url, None)
    assert meta is not None and meta.runtime == 60


# ---- r18dev: 选中偏好行之后照旧按片长重选版本 (真的 _finish_detail) ----


class _FakeSession:
    def begin_nested(self):  # type: ignore[no-untyped-def]
        return _NoopContext()


class _NoopContext:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_exc: object) -> None:
        return None


@pytest.mark.asyncio
async def test_r18dev_edition_reselect_still_runs_after_the_preferred_row(monkeypatch: pytest.MonkeyPatch) -> None:
    from amane.crawlers.r18dev.edition_lookup import EditionLookup

    seen: list[str] = []
    special = {**_OLD, "content_id": "abc00123sp", "runtime_mins": 160}

    async def reselect(self, number, row, mono_row, file_duration, year):  # type: ignore[no-untyped-def]
        seen.append(row["content_id"])
        return special, None, None, []

    monkeypatch.setattr(EditionLookup, "reselect", reselect)
    built: list[str] = []

    class Repo(R18Repository):
        async def find_video_rows(self, number: str) -> list[dict]:
            return [{**_OLD, "runtime_mins": 120}, _NEW]

        async def _build_detail(self, row, mono_row, edition, candidates):  # type: ignore[no-untyped-def,override]
            built.append(row["content_id"])
            return SimpleNamespace(directors=["x"], series="x", label="x")  # 该补的字段都有, 不找别的记录

    repo = Repo(_FakeSession())  # type: ignore[arg-type]
    duration = FileDuration(160 * 60, tolerance_percent=10.0, tolerance_minutes=5.0)  # 与偏好行的 120 分差得远
    await repo.get_detail("ABC-123", 2015, duration, SearchHint(year=2015), preferred_cid="abc00123")
    assert seen == ["abc00123"]  # 偏好行选中后, 版次重选以它为起点
    assert built == ["abc00123sp"]  # 重选的结果照旧生效


# ---- 聚合层: 年份线索不丢已核实的结果 ----


_DMM_BUG = "https://x/digital/videoa/-/detail/=/cid=bug00023/"


def _bug(external_id: str, *, studio: str = "奉行", actors: tuple[str, ...] = ()) -> MediaMetadata:
    return MediaMetadata.model_validate(
        {
            "number": "BUG-023",
            "release": "2008-03-01",
            "external_id": external_id,
            "studio": studio,
            "actors": list(actors),
        }
    )


@pytest.mark.parametrize(
    ("preferred", "external_id", "hint", "fetched", "dropped"),
    [
        (None, "bug00023", SearchHint(year=2018, studio="奉行"), True, True),  # 没有偏好: 年份对不上被丢
        (
            {"dmm": _DMM_BUG},
            _DMM_BUG,
            SearchHint(year=2018, studio="奉行"),
            True,
            False,
        ),  # 就是已核实的, 年份冲突但片商相符: 放行
        ({"dmm": _DMM_BUG}, _DMM_BUG, SearchHint(year=2018, actors=("花子",)), True, False),  # 演员有交集也算 (见下)
        (
            {"dmm": _DMM_BUG},
            _DMM_BUG,
            SearchHint(year=2018, studio="奉行"),
            False,
            True,
        ),  # 复用旧快照 / 冻结快照的路径: 照常按线索标旧
        ({"dmm": _DMM_BUG}, _DMM_BUG, SearchHint(year=2018), True, True),  # 片商与演员都对不上: 不放行
        ({"dmm": _DMM_BUG}, _DMM_BUG, SearchHint(year=2018, studio="別社"), True, True),
        (
            {"dmm": _DMM_BUG},
            _DMM_BUG,
            SearchHint(year=2018, studio="奉行", actors=("無関係",)),
            True,
            True,
        ),  # 演员完全不交叉
        (
            {"dmm": _DMM_BUG},
            "https://x/mono/dvd/-/detail/=/cid=bug00023/",
            SearchHint(year=2018, studio="奉行"),
            True,
            True,
        ),  # 通販页不是配信页
        (
            {"dmm": _DMM_BUG},
            "https://x/detail/=/cid=h_918bug023/",
            SearchHint(year=2018, studio="奉行"),
            True,
            True,
        ),  # 别的商品
        ({"r18dev": "bug00023"}, "bug00023", SearchHint(year=2018, studio="奉行"), True, True),  # 偏好是别的站的
    ],
)
def test_hint_conflict_does_not_drop_the_verified_product(
    preferred: dict[str, str] | None, external_id: str, hint: SearchHint, fetched: bool, dropped: bool
) -> None:
    meta = _bug(external_id, actors=("花子",))
    query = SearchQuery("BUG-023", hint=hint, preferred_ids=preferred)
    assert _contradicts_hint("dmm", meta, query, fetched=fetched) is dropped
