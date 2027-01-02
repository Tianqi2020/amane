"""r18.dev 镜像的商品版次查询 (``R18Repository.find_edition_rows`` / ``get_detail`` 按文件片长换商品).

镜像是 PostgreSQL, 单测不连库: 用按 SQL 特征分流的假会话返回事先构造的行, 验证查询参数与过滤逻辑.
行数据取自真实商品 (SDDE-733 的配信 / 实体、普通版 / 特典版).
"""

import re
from collections.abc import Mapping
from contextlib import asynccontextmanager
from datetime import date
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from amane import failures
from amane.crawlers import partial
from amane.crawlers.editions import EditionKind, pick_by_duration
from amane.crawlers.models import FileDuration, SearchQuery
from amane.crawlers.r18dev import R18Repository, to_metadata
from amane.crawlers.r18dev.edition_cache import edition_rows_scope
from amane.crawlers.r18dev.edition_rows import EVIDENCE_ONLY_KEY, to_product
from amane.crawlers.r18dev.models import R18Video, R18VideoDetail
from amane.crawlers.sites import r18dev as r18dev_site
from amane.crawlers.sites.r18dev import R18DevCrawler

_MAKER = 45276
_TITLE = "サンプル作品 6種のパビリオン"
_SP_TITLE = "【SP特典版】サンプル作品 6種＋1のパビリオン"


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


_B_TITLE = "kawaii*20周年 特級新人 今井なつめ20歳 AVデビュー"
_B_STANDARD = {**_row("cawb00077", "digital", 146, date(2026, 10, 30)), "title_ja": _B_TITLE, "maker_id": 4469}
_B_SPECIAL = {
    **_row("cawb00078", "digital", 176, date(2026, 10, 30)),
    "title_ja": f"【特典版】{_B_TITLE}",
    "maker_id": 4469,
}
_B_NOISE = {**_B_SPECIAL, "content_id": "cawb00079", "title_ja": "【特典版】別の企画のタイトルがここに入ります"}
_B_CAST = [("cawb00077", 1), ("cawb00078", 1)]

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
    """按语句特征返回行: 品番范围查询、去零 cid 键查询、同片商窗口查询、演员查询; 记下每次的参数."""

    def __init__(
        self,
        *,
        by_dvd: list[dict],
        by_key: list[dict],
        by_maker: list[dict] | None = None,
        by_cid: list[dict] | None = None,
        cast: list[tuple[str, int]] | None = None,
        fail_on: str | None = None,
    ) -> None:
        self._rows = {
            "WHERE content_id = :cid": by_cid or [],
            "upper(dvd_id) >=": by_dvd,
            "ANY(:keys)": by_key,
            "maker_id = :maker": by_maker or [],
        }
        self._cast = cast or []
        self._fail_on = fail_on
        self.calls: list[tuple[str, Mapping[str, Any]]] = []
        self.savepoints = 0
        self.rolled_back = 0

    def begin_nested(self) -> _Savepoint:
        return _Savepoint(self)

    async def execute(self, statement: Any, params: Mapping[str, Any] | None = None) -> _FakeResult:
        sql = str(statement)
        self.calls.append((sql, params or {}))
        if self._fail_on is not None and self._fail_on in sql:
            raise TimeoutError("statement timeout")
        if "derived_video_actress" in sql:
            return _FakeResult(list(self._cast))  # type: ignore[arg-type]
        for marker, rows in self._rows.items():
            if marker in sql:
                return _FakeResult([dict(r) for r in rows])
        raise AssertionError(f"未预期的查询: {sql}")


class _Savepoint:
    """``AsyncSession.begin_nested`` 的替身: 记下进入次数, 异常时记一次回滚并把异常交给调用方."""

    def __init__(self, session: _FakeSession) -> None:
        self._session = session

    async def __aenter__(self) -> None:
        self._session.savepoints += 1

    async def __aexit__(self, exc_type: object, *_: object) -> None:
        if exc_type is not None:
            self._session.rolled_back += 1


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
        """B 类: 特典版另起番号 (CAWB-078 对 CAWB-077), 靠同片商、参照行发行日前后 60 天、标题核心相同、标题带特典标记认出,
        再要求演员有交集、去标记后整题相似、片长更长才算确认 (可被选)."""
        session = _FakeSession(
            by_dvd=[], by_key=[_B_STANDARD], by_maker=[_B_SPECIAL, _B_NOISE, _B_STANDARD], cast=_B_CAST
        )
        rows = await R18Repository(session).find_edition_rows("CAWB-077", anchor=_B_STANDARD)  # type: ignore[arg-type]
        assert [r["content_id"] for r in rows] == ["cawb00077", "cawb00078"]
        assert not rows[1].get(EVIDENCE_ONLY_KEY)
        _, params = next(call for call in session.calls if "maker_id = :maker" in call[0])
        assert params["maker"] == 4469
        assert (params["until"] - params["since"]).days == 120  # 只用参照行的发行日

    async def test_other_number_cast_is_the_union_of_the_known_rows_of_the_work(self) -> None:
        """演员资料只挂在实体行上 (配信行没有): 参照行与同一部片已知各行的演员取并集, 仍能确认另号特典版."""
        mono = {
            **_row("cawb077", "mono", 150, date(2026, 10, 30), dvd_id="CAWB-077"),
            "title_ja": _B_TITLE,
            "maker_id": 4469,
        }
        session = _FakeSession(
            by_dvd=[mono],
            by_key=[_B_STANDARD, mono],
            by_maker=[_B_SPECIAL, _B_STANDARD, mono],
            cast=[("cawb077", 1), ("cawb00078", 1)],
        )
        rows = await R18Repository(session).find_edition_rows("CAWB-077", anchor=_B_STANDARD)  # type: ignore[arg-type]
        special = next(r for r in rows if r["content_id"] == "cawb00078")
        assert not special.get(EVIDENCE_ONLY_KEY)

    async def test_reselect_failure_of_an_unexpected_kind_is_not_swallowed(self) -> None:
        """只吞数据库 / 网络 / 超时一类的错; 代码错误 (如 ValueError) 照常抛出."""

        class _Broken(_Detail):
            async def find_video_rows(self, number: str) -> list[dict]:
                return [_MONO]

        session = _session()
        original = session.execute

        async def execute(statement: object, params: Mapping[str, Any] | None = None) -> object:
            if "ANY(:keys)" in str(statement):
                raise ValueError("bug")
            return await original(statement, params)

        session.execute = execute  # type: ignore[method-assign]
        with pytest.raises(ValueError, match="bug"):
            await _Broken(session, [_MONO]).get_detail("SDDE-733", None, _file(164))

    @pytest.mark.parametrize(
        ("special_patch", "cast"),
        [
            pytest.param({}, [("cawb00077", 1), ("cawb00078", 2)], id="no-shared-actress"),
            pytest.param({}, [], id="no-cast-data"),
            pytest.param({"runtime_mins": 146}, _B_CAST, id="not-longer"),
            pytest.param({"runtime_mins": None}, _B_CAST, id="no-runtime"),
            pytest.param(
                {"title_ja": f"【特典版】{_B_TITLE[:10]}別の続き部分がだいぶ違う内容です"}, _B_CAST, id="title-differs"
            ),
        ],
    )
    async def test_other_number_collision_is_evidence_only(
        self, special_patch: dict, cast: list[tuple[str, int]]
    ) -> None:
        """撞车反例: 同片商、日期相近、标题核心相同且带特典标记, 但演员 / 整题 / 片长任一项对不上时只作证据, 不能被选为商品."""
        special = {**_B_SPECIAL, **special_patch}
        session = _FakeSession(by_dvd=[], by_key=[_B_STANDARD], by_maker=[special, _B_STANDARD], cast=cast)
        rows = await R18Repository(session).find_edition_rows("CAWB-077", anchor=_B_STANDARD)  # type: ignore[arg-type]
        assert [(r["content_id"], bool(r.get(EVIDENCE_ONLY_KEY))) for r in rows] == [
            ("cawb00077", False),
            ("cawb00078", True),
        ]
        products = [to_product("CAWB-077", r) for r in rows]
        assert [p.evidence_only for p in products] == [False, True]
        assert pick_by_duration([products[0]], products[1:], _file(176)) is None

    async def test_strict_cid_pattern_and_order_by_service(self) -> None:
        session = _session()
        await R18Repository(session).find_edition_rows("SDDE-733")  # type: ignore[arg-type]
        sql, params = next(call for call in session.calls if "ANY(:keys)" in call[0])
        assert (
            "content_id ~* :pattern" in sql and "ORDER BY release_date ASC NULLS LAST, content_id, service_code" in sql
        )
        assert re.match(params["pattern"], "1sdde00733v") and not re.match(params["pattern"], "1sdde07330")

    async def test_anchor_cid_and_anchor_row_give_same_rows(self) -> None:
        """Q179: DMM 只传 cid、r18dev 传整行, 两种调用结果一致 (cid 先查成锚点行); 共用缓存时后到的拿到同一份."""
        by_key = [_DIGITAL, _DIGITAL_V, _MONO, _MONO_V]
        with_row = await R18Repository(_session(by_cid=[_DIGITAL])).find_edition_rows(  # type: ignore[arg-type]
            "SDDE-733", anchor=_DIGITAL
        )
        session = _session(by_cid=[_DIGITAL], by_key=by_key)
        with_cid = await R18Repository(session).find_edition_rows("SDDE-733", anchor_cid="1sdde00733")  # type: ignore[arg-type]
        assert with_cid == with_row
        assert any("WHERE content_id = :cid" in sql for sql, _ in session.calls)
        with edition_rows_scope():
            session = _session(by_cid=[_DIGITAL], by_key=by_key)
            first = await R18Repository(session).find_edition_rows("SDDE-733", anchor_cid="1sdde00733")  # type: ignore[arg-type]
            n = len(session.calls)
            second = await R18Repository(session).find_edition_rows("SDDE-733", anchor=_DIGITAL)  # type: ignore[arg-type]
            assert first == second
            assert len(session.calls) == n  # 命中缓存, 不再查询

    async def test_anchor_cid_without_mirror_row_is_not_cached(self) -> None:
        with edition_rows_scope():
            session = _session()  # 镜像里没有这个 cid
            await R18Repository(session).find_edition_rows("SDDE-733", anchor_cid="1sdde99999")  # type: ignore[arg-type]
            first_calls = len(session.calls)
            await R18Repository(session).find_edition_rows("SDDE-733", anchor_cid="1sdde99999")  # type: ignore[arg-type]
            assert len(session.calls) > first_calls  # 第二次重新查, 没有写缓存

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
            # 默认容差 (10% / 5 分) 下配信普通版 149 分也算吻合 163.6 分, 但特典版 164 分才贴合: 选特典版 (本功能的核心用例).
            pytest.param(163.6, "1sdde00733v", "1sdde733v", EditionKind.SPECIAL, id="special-default-tolerance"),
            # 160 分贴合实体特典版 (1sdde733v): 同一版次, 取最接近的.
            pytest.param(160, "1sdde733v", None, EditionKind.SPECIAL, id="special-mono"),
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
            assert detail.edition.product_id == main
            assert detail.edition.dvd_id == "SDDE-733-V"  # 配信行没有品番, 取同后缀实体行的

    async def test_reselect_failure_keeps_the_first_row_and_the_session_usable(self) -> None:
        """重选的查询出错 (语句超时): 记警告、回滚 savepoint、保持原来的主行, 后面的关联查询照常."""
        session = _FakeSession(by_dvd=[_MONO, _MONO_V], by_key=[], fail_on="ANY(:keys)")
        detail = await _Detail(session, [_MONO]).get_detail("SDDE-733", None, _file(164))
        assert detail is not None
        assert detail.video.content_id == "1sdde733" and detail.edition is None
        assert (session.savepoints, session.rolled_back) == (1, 1)

    async def test_reselect_failure_is_reported_and_marks_the_result_partial(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """(fork) 版次重选没做成不静默: 任务警告 + 告警栏 + 结果打 partial."""
        warned, noted = MagicMock(), MagicMock()
        monkeypatch.setattr("amane.task_issues.warn", warned)
        monkeypatch.setattr("amane.failures.note", noted)
        session = _FakeSession(by_dvd=[_MONO, _MONO_V], by_key=[], fail_on="ANY(:keys)")

        with partial.collecting() as missed:
            await _Detail(session, [_MONO]).get_detail("SDDE-733", None, _file(164))

        assert missed == {partial.EDITION}
        assert warned.call_args.args[:2] == ("从 r18 按片长重选版本", "SDDE-733")
        assert "r18_edition_reselect" in [c.args[0] for c in noted.call_args_list]

    async def test_the_reselect_alert_clears_after_a_success(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """(fork) 失败攒到门槛上告警, 重选做成一次就撤掉; 原因只有异常类型和番号."""
        board = MagicMock()
        monkeypatch.setattr(failures, "_board", board)
        monkeypatch.setattr(failures, "_counts", {})
        key = f"{failures.CODE_BACKGROUND_FAILURE}:r18_edition_reselect"
        for _ in range(failures.THRESHOLD):
            broken = _FakeSession(by_dvd=[_MONO, _MONO_V], by_key=[], fail_on="ANY(:keys)")
            await _Detail(broken, [_MONO]).get_detail("SDDE-733", None, _file(164))
        raised = [c for c in board.raise_alert.call_args_list if c.args[0] == key]
        assert raised and "TimeoutError (SDDE-733)" in str(raised[-1]) and "SELECT" not in str(raised[-1])

        await _Detail(_session(), [_MONO]).get_detail("SDDE-733", None, _file(164))

        assert key in [c.args[0] for c in board.clear.call_args_list]

    async def test_main_digital_standard_within_user_tolerance_still_switches_to_the_special(self) -> None:
        """主行是配信普通版 149 分, 文件 163.6 分: 默认容差 (10% / 5 分) 下 149 分也算吻合, 但门槛是「贴合」(3 分 / 3%), 仍去找并换到特典版 (SDDE-733)."""
        assert _file(163.6).matches(149) is True
        session = _session()
        detail = await _Detail(session, [_DIGITAL]).get_detail("SDDE-733", None, _file(163.6))
        assert detail is not None
        assert detail.video.content_id == "1sdde00733v" and detail.edition is not None
        assert detail.edition.product_id == "1sdde00733v"

    async def test_main_row_inside_the_tolerance_is_not_swapped_between_standards(self) -> None:
        """文件 143 分: 配信 149 在用户容差内, 实体 145 贴合. 只为特典版 / 分割版换主行, 普通版之间不来回换: 仍是配信行, 带实体伙伴, 没有版次记录."""
        session = _session()
        detail = await _Detail(session, [_DIGITAL, _MONO]).get_detail("SDDE-733", None, _file(143))
        assert detail is not None
        assert detail.video.content_id == "1sdde00733"
        assert detail.mono_video is not None and detail.mono_video.content_id == "1sdde733"
        assert detail.edition is None

    async def test_main_row_outside_the_tolerance_may_still_switch_to_a_standard(self) -> None:
        """用户容差外的主行照旧可以换到吻合的普通版 (配信 149 对文件 120 分之类): 现状不变."""
        other = _row("1sdde00733", "digital", 90, date(2024, 8, 6))
        session = _FakeSession(by_dvd=[_MONO], by_key=[other, _MONO])
        detail = await _Detail(session, [other]).get_detail("SDDE-733", None, _file(145))
        assert detail is not None and detail.video.content_id == "1sdde733"

    async def test_tight_main_row_is_not_reselected_and_costs_no_extra_query(self) -> None:
        session = _session()
        detail = await _Detail(session, [_DIGITAL]).get_detail("SDDE-733", None, _file(150))
        assert detail is not None and detail.edition is None and detail.video.content_id == "1sdde00733"
        assert not any("service_code" in sql and "ANY(:keys)" in sql for sql, _ in session.calls)

    @pytest.mark.parametrize(
        ("standard", "special", "minutes", "switched"),
        [
            # (fork) 普通 120 / 特典 125 两版片长分不开 (差 5 分 <= 2 x 窗口 3.75): 文件 122.8 离两版差 2.8 / 2.2 分, 相差不到 1 分, 不换.
            (120, 125, 122.8, False),
            # 文件 123.7 / 124.5: 特典版明显更近 (差 1.3 / 0.5 分, 普通版 3.7 / 4.5 分), 最接近的最优先, 换成特典版.
            (120, 125, 123.7, True),
            (120, 125, 124.5, True),
        ],
    )
    async def test_indistinguishable_editions_switch_only_when_clearly_closer(
        self, standard: int, special: int, minutes: float, switched: bool
    ) -> None:
        std = _row("1abcd00001", "digital", standard, date(2024, 1, 1))
        spc = _row("1abcd00001v", "digital", special, date(2024, 1, 1))
        session = _FakeSession(by_dvd=[], by_key=[std, spc])
        detail = await _Detail(session, [std]).get_detail("ABCD-001", None, _file(minutes))
        assert detail is not None
        if switched:
            assert detail.edition is not None and detail.video.content_id == "1abcd00001v"
        else:
            assert detail.edition is None and detail.video.content_id == "1abcd00001"

    async def test_year_limits_the_reselect_to_products_released_within_a_year(self) -> None:
        """hint 给了年份: 别的年代的商品即使片长吻合也不能被选 (同号复用)."""
        old = _row("1sdde00733v", "digital", 164, date(2010, 1, 1))
        session = _session(by_key=[_DIGITAL, old, _MONO, _MONO_V], by_dvd=[_MONO, _MONO_V])
        detail = await _Detail(session, [_MONO]).get_detail("SDDE-733", 2024, _file(164))
        assert detail is not None and detail.video.content_id == "1sdde733v"  # 只剩 2024 年的实体特典版
        none = await _Detail(_session(by_dvd=[_MONO], by_key=[_DIGITAL, old, _MONO]), [_MONO]).get_detail(
            "SDDE-733", 2024, _file(164)
        )
        assert none is not None and none.edition is None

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

        async def get_detail(
            self,
            number: str,
            year: int | None,
            file_duration: FileDuration | None,
            hint: object = None,
            file_path: object = None,
        ) -> R18VideoDetail:
            seen.append((number, year, file_duration))
            return detail

    @asynccontextmanager
    async def fake_session():
        yield object()

    monkeypatch.setattr(r18dev_site, "R18Repository", _StubRepository)

    class _Db:  # 库版本缓存按库对象弱引用建键, 所以不能用 SimpleNamespace (不支持弱引用)
        session = staticmethod(fake_session)

    crawler = R18DevCrawler(SimpleNamespace(), db=_Db())  # type: ignore[arg-type]
    query = SearchQuery("SDDE-733", file_duration=_file(164))
    meta = await crawler.fetch(query)
    assert meta is not None and meta.edition is not None and meta.edition.product_id == "1sdde00733v"
    assert seen == [("SDDE-733", None, query.file_duration)]
