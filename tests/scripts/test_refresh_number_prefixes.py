"""scripts/refresh_number_prefixes.py: 前缀表生成逻辑 (小样本, 不连库不联网)."""

import gzip
from contextlib import asynccontextmanager

import pytest

from amane.crawlers import number_prefix_data as data
from amane.crawlers.sites.prestige import strip_sku_prefix
from scripts import refresh_number_prefixes as r


def _rows(maker: str, prefix: str, n: int, *, digits: int = 3) -> list[tuple[str, None, str]]:
    return [(f"{prefix}-{i:0{digits}d}", None, maker) for i in range(1, n + 1)]


class TestMakerSelection:
    def test_share_and_min_titles(self) -> None:
        rows = [
            *_rows("ディープス", "DVDES", 5),  # 全属本片商
            *_rows("ディープス", "MIXED", 4),  # 4 / 5 = 80% 刚好收
            *_rows("他社", "MIXED", 1),
            *_rows("ディープス", "TWO", 2),  # 不足 3 部
            *_rows("ディープス", "LOW", 3),  # 3 / 5 = 60% 不收
            *_rows("他社", "LOW", 2),
        ]
        selected = r.stats_from_rows(rows).select("DEEPS")
        assert selected == {"DVDES", "MIXED"}

    def test_short_prefix_needs_95_percent(self) -> None:
        rows = [
            *_rows("ディープス", "ABC", 9),
            *_rows("他社", "ABC", 1),
            *_rows("ディープス", "ABCD", 9),
            *_rows("他社", "ABCD", 1),
        ]
        selected = r.stats_from_rows(rows).select("DEEPS")
        assert selected == {"ABCD"}  # 4 字母 90% 够 80%; 3 字母 90% 不到 95%

    def test_include_and_exclude(self) -> None:
        rows = [*_rows("ながえスタイル", "NSPS", 3), *_rows("xx/妄想族", "GANA", 5), *_rows("xx/妄想族", "MIMK", 5)]
        stats = r.stats_from_rows(rows)
        assert "BNSR" in stats.select("NAGAE")  # 人工加入
        assert stats.select("MOUSOUZOKU") == {"MIMK"}  # GANA 在排除项

    def test_giga_takes_all_prefixes_of_maker(self) -> None:
        rows = [("GDBS-001", None, "GIGA"), ("GDBS-002", None, "他社")]
        assert r.stats_from_rows(rows).select("GIGA") == {"GDBS"}

    def test_content_id_used_when_dvd_id_missing(self) -> None:
        rows = [(None, f"h_1234abc{i:05d}", "ディープス") for i in range(3)]
        stats = r.stats_from_rows(rows)
        assert stats.total["ABC"] == 3

    def test_leading_digits_stripped(self) -> None:
        assert r.letters_prefix("200GANA-123") == "GANA"
        assert r.letters_prefix("123") == ""


class TestSources:
    def test_mgstage_sitemap(self) -> None:
        xml = (
            b"<urlset><url><loc>https://www.mgstage.com/product/product_detail/200GANA-1/</loc></url>"
            b"<url><loc>https://www.mgstage.com/product/product_detail/MIDE-824/</loc></url></urlset>"
        )
        numbers = r.mgstage_numbers([gzip.compress(xml), xml])
        assert numbers == ["200GANA-1", "MIDE-824"] * 2
        assert r.prefixes_from_numbers(numbers) == {"GANA", "MIDE"}

    def test_mgstage_short_prefixes_need_enough_titles(self) -> None:
        numbers = ["T-1"] * 3 + ["SP-1"] * 25 + ["MIDE-1"] + ["SSIS-1"] * 2
        assert r.prefixes_with_floor(numbers) == {"SP", "MIDE", "SSIS"}  # T 只有 3 部被去掉; 3 字母及以上不看部数
        assert r.build_tables({n: set() for n in r.TABLE_ORDER}, mgstage=numbers)["MGSTAGE"] == {"SP", "MIDE", "SSIS"}

    def test_prefix_extraction_is_shared_with_routing(self) -> None:
        from amane.crawlers.number_routing import number_prefix

        for number in ("200GANA-1", "MIDE-824", "T28-1", "123"):
            assert r.letters_prefix(number) == number_prefix(number)

    def test_prestige_strips_bundle_prefix(self) -> None:
        payload = (
            b'[{"deliveryItemId": "TKTABW-125", "productUuid": "u"}, {"deliveryItemId": "ABW-125", "productUuid": "v"}]'
        )
        numbers = r.prestige_numbers(payload, strip_sku_prefix)
        assert r.prefixes_from_numbers(numbers) == {"ABW"}

    def test_one_off_overlap_dropped(self) -> None:
        own = ["DLDSS", "DLDSS", "FSDSS"]
        other = ["FSDSS", "FSDSS", "FSDSS"]
        assert r.drop_one_off_overlaps(own, other) == {"DLDSS"}


class TestBuildAndRender:
    def test_missing_sources_keep_current_tables(self) -> None:
        current = {name: frozenset({"KEEP"}) for name in r.TABLE_ORDER}
        tables = r.build_tables(current, mgstage=["MIDE-1"])
        assert tables["MGSTAGE"] == {"MIDE"}
        assert tables["PRESTIGE"] == {"KEEP"}

    def test_render_is_deterministic_and_sorted(self) -> None:
        tables = {name: frozenset({"B", "A"}) for name in r.TABLE_ORDER}
        first = r.render_module("doc", tables)
        second = r.render_module("doc", {k: frozenset(sorted(v, reverse=True)) for k, v in tables.items()})
        assert first == second
        assert first.index('"A"') < first.index('"B"')
        namespace: dict = {}
        exec(compile(first, "<gen>", "exec"), namespace)
        assert namespace["GIGA_PREFIXES"] == {"A", "B"}

    def test_round_trip_reproduces_committed_data_file(self) -> None:
        """用现有表原样渲染, 与已提交的数据文件逐字一致 -- 保证脚本的输出格式就是仓库里的格式."""
        tables = {name: getattr(data, f"{name}_PREFIXES") for name in r.TABLE_ORDER}
        text = r.render_module(data.__doc__ or "", tables)
        assert text == r.DATA_PATH.read_text(encoding="utf-8").replace("\r\n", "\n")

    def test_diff_summary(self) -> None:
        old = {name: {"A"} for name in r.TABLE_ORDER}
        new = {name: frozenset({"A"}) for name in r.TABLE_ORDER} | {"GIGA": frozenset({"B"})}
        lines = r.diff_summary(old, new)
        assert lines[0] == "GIGA: 1 -> 1 (+1 / -1)"
        assert "  + B" in lines
        assert "  - A" in lines


@pytest.mark.asyncio
async def test_r18dev_scan_starts_with_read_only_transaction(monkeypatch: pytest.MonkeyPatch) -> None:
    statements: list[str] = []

    class _Rows:
        def __aiter__(self):
            return self._gen()

        async def _gen(self):
            yield ("ABC-001", None, "ディープス")

    class _Session:
        async def execute(self, stmt):
            statements.append(str(stmt))

        async def stream(self, stmt):
            statements.append(str(stmt))
            return _Rows()

    class _Db:
        def __init__(self, *_a, **_k): ...

        @asynccontextmanager
        async def session(self):
            yield _Session()

        async def close(self) -> None: ...

    monkeypatch.setattr("amane.crawlers.r18dev.database.R18Database", _Db)
    stats = await r.load_r18dev_stats("postgresql+asyncpg://x")
    assert statements[0] == "SET TRANSACTION READ ONLY"
    assert statements[1].lstrip().startswith("SELECT")
    assert stats.total["ABC"] == 1
