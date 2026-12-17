"""库里已核实的 content_id 优先 (``SearchQuery.preferred_ids``): 来源挑商品 (r18dev 行 / DMM 页) 与年份线索 / 片长的先后, 版次核对, 回落."""

import datetime
from unittest.mock import AsyncMock

import pytest
import structlog

from amane.aggregate.engine import _contradicts_hint
from amane.crawlers.http import HttpClient
from amane.crawlers.models import FileDuration, MediaMetadata, SearchHint, SearchQuery
from amane.crawlers.preferred_id import cid_of, edition_compatible, preferred_for, same_cid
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
async def test_verified_id_beats_the_year_hint() -> None:
    """年份线索落在 2015: 启发式选 1abc00123; 库里已核实的是 abc00123 (2009), 选它, 并记一条 info (带启发式本来的选择)."""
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
    """年份线索 2008 指向奉行 (也排在搜索第一); 库里已核实的是ゴールドバグ: 选它, 不被线索冲突丢掉."""
    query = SearchQuery("BUG-023", hint=SearchHint(year=2008), preferred_ids={"dmm": "h_918bug023"})
    with structlog.testing.capture_logs() as logs:
        meta = await _crawler([_BUGSERIES, _GOLDBUG]).fetch(query)
    assert meta is not None and meta.studio == "ゴールドバグ"
    (info,) = [log for log in logs if log["event"] == "verified content_id overrides the heuristic pick"]
    assert (info["content_id"], info["heuristic"]) == ("h_918bug023", "bug00023")


@pytest.mark.asyncio
async def test_dmm_verified_id_decides_when_the_file_duration_cannot() -> None:
    """文件 125.5 分: 两部都在容差内分不开, 没有偏好时这一来源不写入; 有偏好时按它."""
    duration = FileDuration(125.5 * 60, tolerance_percent=10.0, tolerance_minutes=5.0)
    assert await _crawler([_BUGSERIES, _GOLDBUG]).fetch(SearchQuery("BUG-023", file_duration=duration)) is None
    query = SearchQuery("BUG-023", file_duration=duration, preferred_ids={"dmm": "bug00023"})
    meta = await _crawler([_BUGSERIES, _GOLDBUG]).fetch(query)
    assert meta is not None and meta.studio == "奉行"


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
    assert [log for log in logs if log["event"] == "verified content_id overrides the heuristic pick"] == []
    missing = [log for log in logs if log["event"] == "preferred content_id not among candidates"]
    assert len(missing) == (0 if preferred is None else 1) and all(log["log_level"] == "debug" for log in missing)


# ---- 聚合层: 年份线索不丢已核实的结果 ----


@pytest.mark.parametrize(
    ("preferred", "external_id", "dropped"),
    [
        (None, "bug00023", True),  # 没有偏好: 年份对不上被丢
        ({"dmm": "bug00023"}, "https://x/detail/=/cid=bug00023/", False),  # 就是已核实的那条: 不因年份丢
        ({"dmm": "bug00023"}, "https://x/detail/=/cid=h_918bug023/", True),  # 别的商品: 照旧按线索丢
        ({"r18dev": "bug00023"}, "bug00023", True),  # 偏好是别的站的
    ],
)
def test_hint_conflict_does_not_drop_the_verified_product(
    preferred: dict[str, str] | None, external_id: str, dropped: bool
) -> None:
    meta = MediaMetadata.model_validate(
        {"number": "BUG-023", "release": "2008-03-01", "external_id": external_id, "studio": "奉行"}
    )
    query = SearchQuery("BUG-023", hint=SearchHint(year=2018), preferred_ids=preferred)
    assert _contradicts_hint("dmm", meta, query) is dropped
