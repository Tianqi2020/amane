"""r18.dev 镜像的商品版次查询 (``R18Repository.find_edition_rows`` / ``get_detail`` 按文件片长换商品).

镜像是 PostgreSQL, 单测不连库: 用按 SQL 特征分流的假会话返回事先构造的行, 验证查询参数与过滤逻辑.
行数据取自真实商品 (SDDE-733 的配信 / 实体、普通版 / 特典版).
"""

from collections.abc import Mapping
from contextlib import asynccontextmanager
from datetime import date
from types import SimpleNamespace
from typing import Any

import pytest

from amane.crawlers.editions import EditionKind
from amane.crawlers.models import FileDuration, SearchQuery
from amane.crawlers.r18dev import R18Repository, to_metadata
from amane.crawlers.r18dev.models import R18Video, R18VideoDetail
from amane.crawlers.sites import r18dev as r18dev_site
from amane.crawlers.sites.r18dev import R18DevCrawler

_MAKER = 45276
_TITLE = "おいでよ！ 日本女子○生博覧会-ジョシ博！！- 6種のパビリオン"
_SP_TITLE = "【SP特典版】おいでよ！ 日本女子○生博覧会-ジョシ博！！- 6種＋1のパビリオン"


def _row(cid: str, service: str, runtime: int, released: date, *, dvd_id: str | None = None, **extra: Any) -> dict:
    return {
        "content_id": cid,
        "service_code": service,
        "dvd_id": dvd_id,
        "runtime_mins": runtime,
        "release_date": released,
        "maker_id": _MAKER,
        "title_ja": _SP_TITLE if cid.endswith("v") else _TITLE,
        **extra,
    }


_DIGITAL = _row("1sdde00733", "digital", 149, date(2024, 8, 6))
_DIGITAL_V = _row("1sdde00733v", "digital", 164, date(2024, 8, 6))
_MONO = _row("1sdde733", "mono", 145, date(2024, 9, 12), dvd_id="SDDE-733")
_MONO_V = _row("1sdde733v", "mono", 160, date(2024, 9, 12), dvd_id="SDDE-733-V")


class _FakeResult:
    def __init__(self, rows: list[dict]) -> None:
        self._rows = rows

    def mappings(self) -> _FakeResult:
        return self

    def all(self) -> list[dict]:
        return self._rows


class _FakeSession:
    """按语句特征返回行: 品番范围查询、去零 cid 键查询、同片商窗口查询; 记下每次的参数."""

    def __init__(self, *, by_dvd: list[dict], by_key: list[dict], by_maker: list[dict] | None = None) -> None:
        self._rows = {"upper(dvd_id) >=": by_dvd, "ANY(:keys)": by_key, "maker_id = :maker": by_maker or []}
        self.calls: list[tuple[str, Mapping[str, Any]]] = []

    async def execute(self, statement: Any, params: Mapping[str, Any] | None = None) -> _FakeResult:
        sql = str(statement)
        self.calls.append((sql, params or {}))
        for marker, rows in self._rows.items():
            if marker in sql:
                return _FakeResult([dict(r) for r in rows])
        raise AssertionError(f"未预期的查询: {sql}")


def _session(**kwargs: Any) -> _FakeSession:
    return _FakeSession(
        by_dvd=kwargs.pop("by_dvd", [_MONO, _MONO_V]),
        by_key=kwargs.pop("by_key", [_DIGITAL, _DIGITAL_V, _MONO, _MONO_V]),
        **kwargs,
    )


def _file(minutes: float) -> FileDuration:
    return FileDuration(minutes * 60, tolerance_percent=10.0, tolerance_minutes=5.0)


@pytest.mark.asyncio
class TestFindEditionRows:
    async def test_all_products_of_the_same_work(self) -> None:
        session = _session()
        rows = await R18Repository(session).find_edition_rows("SDDE-733")  # type: ignore[arg-type]
        # 最早发行的在前: 配信 (8 月) 先于实体 (9 月), 同日按 cid.
        assert [(r["content_id"], r["service_code"]) for r in rows] == [
            ("1sdde00733", "digital"),
            ("1sdde00733v", "digital"),
            ("1sdde733", "mono"),
            ("1sdde733v", "mono"),
        ]
        # 品番范围 + 去零 cid 键: 配信商品的店铺前缀 (1) 取自实体商品, 键里含带 v 的配信 cid.
        dvd_sql, dvd_params = session.calls[0]
        assert "upper(dvd_id) >= :lo0" in dvd_sql
        assert (dvd_params["lo0"], dvd_params["hi0"]) == ("SDDE-733", "SDDE-734")
        keys = session.calls[1][1]["keys"]
        assert "1sdde733v" in keys and "sdde733" in keys

    async def test_strict_filter_and_same_work_only(self) -> None:
        """去零键会让别的号撞进来 (``sdde7330`` 去零后是 ``sdde733``), 品番被不同年代的作品复用时别片也不能混入."""
        collision = _row("sdde07330", "digital", 120, date(2024, 8, 6))
        other_film = {
            **_row("414sdde00733", "digital", 90, date(2011, 1, 1)),
            "maker_id": 1111,
            "title_ja": "全然別の作品",
        }
        session = _session(by_key=[_DIGITAL, _DIGITAL_V, _MONO, _MONO_V, collision, other_film])
        rows = await R18Repository(session).find_edition_rows("SDDE-733")  # type: ignore[arg-type]
        assert {r["content_id"] for r in rows} == {"1sdde00733", "1sdde00733v", "1sdde733", "1sdde733v"}

    async def test_other_number_special_by_maker_window(self) -> None:
        """B 类: 特典版另起番号 (CAWB-078 对 CAWB-077), 靠同片商、发行日前后 60 天、标题核心相同、标题带特典标记认出."""
        title = "kawaii*20周年 特級新人 今井なつめ20歳 AVデビュー"
        standard = {**_row("cawb00077", "digital", 146, date(2026, 10, 30)), "title_ja": title, "maker_id": 4469}
        special = {
            **_row("cawb00078", "digital", 176, date(2026, 10, 30)),
            "title_ja": f"【特典版】{title}",
            "maker_id": 4469,
        }
        noise = {**special, "content_id": "cawb00079", "title_ja": "【特典版】別の企画のタイトルがここに入ります"}
        session = _FakeSession(by_dvd=[], by_key=[standard], by_maker=[special, noise, standard])
        rows = await R18Repository(session).find_edition_rows("CAWB-077", anchor=standard)  # type: ignore[arg-type]
        assert [r["content_id"] for r in rows] == ["cawb00077", "cawb00078"]
        _, params = session.calls[-1]
        assert params["maker"] == 4469
        assert (params["until"] - params["since"]).days == 120

    async def test_unparseable_number_and_limit(self) -> None:
        assert await R18Repository(_session()).find_edition_rows("123") == []  # type: ignore[arg-type]
        many = [
            _row(f"1sdde733{chr(97 + i)}{chr(97 + j)}", "mono", 100, date(2024, 1, 1))
            for i in range(6)
            for j in range(6)
        ]
        rows = await R18Repository(_session(by_key=many)).find_edition_rows("SDDE-733")  # type: ignore[arg-type]
        assert len(rows) <= 30


class _Detail(R18Repository):
    """``get_detail`` 里与版次无关的关联表查询换成空实现."""

    def __init__(self, session: _FakeSession, main_rows: list[dict]) -> None:
        super().__init__(session)  # type: ignore[arg-type]
        self._main_rows = main_rows

    async def find_video_rows(self, number: str) -> list[dict]:
        return list(self._main_rows)

    async def _get_named(self, table: str, entity_id: int | None) -> None:
        return None

    async def _actresses(self, content_id: str) -> list:
        return []

    async def _actors(self, content_id: str) -> list:
        return []

    async def _directors(self, content_id: str) -> list:
        return []

    async def _categories(self, content_id: str) -> list:
        return []

    async def _trailer(self, content_id: str) -> None:
        return None


@pytest.mark.asyncio
class TestGetDetailByDuration:
    @pytest.mark.parametrize(
        ("minutes", "main", "partner", "kind"),
        [
            # SDDE-733: 现在只取到实体普通版 (145 分), 文件 164 分 = 配信特典版; 通販伙伴取同后缀的实体特典版.
            pytest.param(164, "1sdde00733v", "1sdde733v", EditionKind.SPECIAL, id="special"),
            # 文件与主行吻合: 不查、不换.
            pytest.param(149, "1sdde733", None, None, id="matches-main"),
            # 文件对不上任何商品: 保持原来的主行.
            pytest.param(300, "1sdde733", None, None, id="no-conclusion"),
            # 文件为 None: 不触发查询 (见下面的专门用例).
        ],
    )
    async def test_reselect(self, minutes: float, main: str, partner: str | None, kind: EditionKind | None) -> None:
        session = _session()
        detail = await _Detail(session, [_MONO]).get_detail("SDDE-733", None, _file(minutes))
        assert detail is not None
        assert detail.video.content_id == main
        assert (detail.mono_video.content_id if detail.mono_video else None) == partner
        assert (detail.edition.kind if detail.edition else None) == kind
        if detail.edition is not None:
            assert detail.edition.product_id == "1sdde00733v"
            assert detail.edition.dvd_id == "SDDE-733-V"  # 配信行没有品番, 取同后缀实体行的

    async def test_no_file_duration_does_not_query_editions(self) -> None:
        session = _session()
        detail = await _Detail(session, [_MONO]).get_detail("SDDE-733")
        assert detail is not None and detail.video.content_id == "1sdde733" and detail.edition is None
        assert session.calls == []

    async def test_missing_runtime_is_not_judged(self) -> None:
        """主行没有标称片长 (``matches`` 为 None) 时无从判断不吻合, 不触发版次查询."""
        session = _session()
        detail = await _Detail(session, [{**_MONO, "runtime_mins": None}]).get_detail("SDDE-733", None, _file(164))
        assert detail is not None and detail.edition is None and session.calls == []

    async def test_store_prefixed_digital_standard_is_found(self) -> None:
        """配信行带店铺前缀, ``find_video_rows`` 只找到实体行: 文件与配信普通版吻合时换到它."""
        mono = _row("1abc123", "mono", 100, date(2024, 9, 12), dvd_id="ABC-123")
        digital = _row("1abc00123", "digital", 140, date(2024, 8, 6))
        session = _FakeSession(by_dvd=[mono], by_key=[digital, mono])
        detail = await _Detail(session, [mono]).get_detail("ABC-123", None, _file(140))
        assert detail is not None
        assert (detail.video.content_id, detail.mono_video.content_id if detail.mono_video else None) == (
            "1abc00123",
            "1abc123",
        )
        assert detail.edition is not None and detail.edition.kind is EditionKind.STANDARD

    async def test_mapper_carries_the_edition(self) -> None:
        detail = await _Detail(_session(), [_MONO]).get_detail("SDDE-733", None, _file(164))
        assert detail is not None
        meta = to_metadata(detail, "SDDE-733")
        assert meta.edition is not None and meta.edition.kind is EditionKind.SPECIAL
        assert (meta.external_id, meta.runtime, meta.title) == ("1sdde00733v", 164, _SP_TITLE)
        assert to_metadata(R18VideoDetail(video=R18Video(content_id="x")), "X-1").edition is None


@pytest.mark.asyncio
async def test_crawler_passes_file_duration(monkeypatch: pytest.MonkeyPatch) -> None:
    """爬虫把检索请求里的文件片长交给仓库; 返回的版次进快照."""
    seen: list[tuple[str, int | None, FileDuration | None]] = []
    detail = await _Detail(_session(), [_MONO]).get_detail("SDDE-733", None, _file(164))
    assert detail is not None

    class _StubRepository:
        def __init__(self, _session: object) -> None: ...

        async def get_detail(self, number: str, year: int | None, file_duration: FileDuration | None) -> R18VideoDetail:
            seen.append((number, year, file_duration))
            return detail

    @asynccontextmanager
    async def session():
        yield object()

    monkeypatch.setattr(r18dev_site, "R18Repository", _StubRepository)
    crawler = R18DevCrawler(SimpleNamespace(), db=SimpleNamespace(session=session))  # type: ignore[arg-type]
    query = SearchQuery("SDDE-733", file_duration=_file(164))
    meta = await crawler.fetch(query)
    assert meta is not None and meta.edition is not None and meta.edition.product_id == "1sdde00733v"
    assert seen == [("SDDE-733", None, query.file_duration)]
