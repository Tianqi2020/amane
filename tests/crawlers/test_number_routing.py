"""片商专属站按番号前缀路由: 匹配 / 不匹配 / 关闭即不限制 / 补充前缀 / 引擎跳过."""

from collections import defaultdict
from typing import cast
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from amane.aggregate import build_graph, execute_graph
from amane.config.manager import SiteConfig
from amane.crawlers.http import HttpClient
from amane.crawlers.models import MediaMetadata, SearchQuery
from amane.crawlers.number_prefix_data import (
    AURORA_PREFIXES,
    DAHLIA_PREFIXES,
    DEEPS_PREFIXES,
    FALENO_PREFIXES,
    GIGA_PREFIXES,
    GLORYQUEST_PREFIXES,
    MGSTAGE_PREFIXES,
    MOUSOUZOKU_PREFIXES,
    NAGAE_PREFIXES,
    PRESTIGE_PREFIXES,
    WAAP_PREFIXES,
)
from amane.crawlers.number_routing import matches, number_prefix, number_prefixes
from amane.crawlers.sites.dahlia import DahliaCrawler
from amane.crawlers.sites.faleno import FalenoCrawler
from amane.crawlers.sites.giga import GigaCrawler
from amane.crawlers.sites.mgstage import MGStageCrawler
from amane.crawlers.sites.prestige import PrestigeCrawler
from amane.enums import MetadataField, SiteName


def _crawler[T](cls: type[T], config: SiteConfig | None = None) -> T:
    return cls(AsyncMock(spec=HttpClient), config)  # type: ignore[call-arg]


class TestNumberPrefix:
    @pytest.mark.parametrize(
        ("number", "prefix"),
        [("MIDE-824", "MIDE"), ("200GANA-2345", "GANA"), ("259luxu-1", "LUXU"), ("TKTABW-125", "TKTABW"), ("123", "")],
    )
    def test_prefix(self, number: str, prefix: str) -> None:
        assert number_prefix(number) == prefix


class TestNumberPrefixes:
    @pytest.mark.parametrize(
        ("number", "expected"),
        [
            ("T28-123", ("T28", "T")),
            ("1ALDN-001", ("1ALDN", "ALDN")),
            ("200GANA-2345", ("200GANA", "GANA")),
            ("ABC-123", ("ABC",)),
            ("abc_123", ("ABC",)),
            ("MIDE824", ("MIDE",)),
            ("123-456", ()),
            ("", ()),
        ],
    )
    def test_candidates(self, number: str, expected: tuple[str, ...]) -> None:
        assert number_prefixes(number) == expected

    def test_full_prefix_with_digits_matches_table(self) -> None:
        assert matches("T28-123", {"T28"})
        assert matches("1ALDN-001", {"1ALDN"})
        assert matches("t28-123", set(), ["T28"])
        assert not matches("T29-123", {"T28"})

    def test_letters_part_still_matches(self) -> None:
        # 现有表只收字母部分: 带数字前缀的番号照旧靠字母部分命中.
        assert matches("T28-123", {"T"})
        assert matches("200GANA-1", {"GANA"})
        assert matches("ABC-123", {"ABC"})

    def test_full_prefix_is_not_substring(self) -> None:
        assert not matches("T28-123", {"T2"})

    @pytest.mark.parametrize(
        "table",
        [
            GIGA_PREFIXES,
            PRESTIGE_PREFIXES,
            MGSTAGE_PREFIXES,
            FALENO_PREFIXES,
            DAHLIA_PREFIXES,
            DEEPS_PREFIXES,
            GLORYQUEST_PREFIXES,
            NAGAE_PREFIXES,
            WAAP_PREFIXES,
            MOUSOUZOKU_PREFIXES,
            AURORA_PREFIXES,
        ],
    )
    def test_every_builtin_hit_is_kept(self, table: frozenset[str]) -> None:
        """现有表里的每个前缀, 照旧命中 (含省略数字段 / 带数字段写法), 不因提取规则变化而回退."""
        for prefix in table:
            assert matches(f"{prefix}-123", table), prefix
            assert matches(f"200{prefix}-123", table), prefix


class TestMatches:
    def test_builtin_hit_and_miss(self) -> None:
        assert matches("ABW-125", {"ABW"})
        assert not matches("MIDE-824", {"ABW"})

    def test_prefix_is_whole_letters_not_startswith(self) -> None:
        assert not matches("MIDE-824", {"MI"})
        assert matches("mide-824", {"MIDE"})

    def test_extra_prefix_and_regex(self) -> None:
        assert matches("MIDE-824", set(), ["mide"])
        assert matches("MIDE-824", set(), ["re:^MID[A-Z]-8"])
        assert not matches("MIDE-724", set(), ["re:^MID[A-Z]-8"])

    def test_bad_regex_ignored(self) -> None:
        assert not matches("MIDE-824", set(), ["re:("])

    def test_blank_extra_ignored(self) -> None:
        assert not matches("MIDE-824", set(), ["", "  "])


class TestCrawlerAccepts:
    def test_mgstage_numeric_prefix_series(self) -> None:
        c = _crawler(MGStageCrawler)
        assert c.accepts(SearchQuery("200GANA-2345"))
        assert c.accepts(SearchQuery("259LUXU-1"))
        assert not c.accepts(SearchQuery("ZZZZQ-001"))

    def test_giga_matches_only_own_labels(self) -> None:
        c = _crawler(GigaCrawler)
        assert c.accepts(SearchQuery("GHKR-001"))
        assert not c.accepts(SearchQuery("STARS-414"))

    def test_prestige_strips_bundle_prefix(self) -> None:
        c = _crawler(PrestigeCrawler)
        assert c.accepts(SearchQuery("ABW-125"))
        assert c.accepts(SearchQuery("TKTABW-125"))
        assert not c.accepts(SearchQuery("MIDE-824"))

    def test_faleno_and_dahlia_route_by_prefix(self) -> None:
        faleno = _crawler(FalenoCrawler)
        assert faleno.accepts(SearchQuery("FSDSS-001"))
        assert faleno.accepts(SearchQuery("MGOLD-12"))
        # JimmyScandal 与 FLN* 系列同在 faleno.jp 上, 前缀表来自站点 WP REST 全量导出.
        assert faleno.accepts(SearchQuery("JIMMY-011"))
        assert faleno.accepts(SearchQuery("FLNS-001"))
        assert not faleno.accepts(SearchQuery("DLDSS-001"))
        assert not faleno.accepts(SearchQuery("SSIS-001"))
        dahlia = _crawler(DahliaCrawler)
        assert dahlia.accepts(SearchQuery("DLDSS-001"))
        assert dahlia.accepts(SearchQuery("dcdss001"))
        assert not dahlia.accepts(SearchQuery("FSDSS-001"))

    def test_route_off_means_unrestricted(self) -> None:
        c = _crawler(GigaCrawler, SiteConfig(route_by_number=False))
        assert c.accepts(SearchQuery("STARS-414"))

    def test_extra_prefix_extends_table(self) -> None:
        c = _crawler(GigaCrawler, SiteConfig(extra_number_prefixes=["stars"]))
        assert c.accepts(SearchQuery("STARS-414"))
        assert not c.accepts(SearchQuery("MIDE-824"))

    def test_routes_by_prefix_three_cases(self) -> None:
        from amane.crawlers.sites.javdb import JavDBCrawler

        assert _crawler(GigaCrawler).routes_by_prefix() is True  # 专属站, 默认开路由
        assert _crawler(GigaCrawler, SiteConfig(route_by_number=False)).routes_by_prefix() is False  # 路由关了
        assert _crawler(JavDBCrawler).routes_by_prefix() is False  # 通用站

    def test_fallback_enabled_follows_setting(self) -> None:
        assert _crawler(GigaCrawler).fallback_enabled() is True
        assert _crawler(GigaCrawler, SiteConfig(fallback_route=False)).fallback_enabled() is False

    def test_builtin_tables_not_empty(self) -> None:
        assert {"GHKR"} <= GIGA_PREFIXES
        assert {"ABW", "ONEZ"} <= PRESTIGE_PREFIXES
        assert {"GANA", "LUXU", "SIRO", "STARS"} <= MGSTAGE_PREFIXES


class TestConfig:
    def test_defaults(self) -> None:
        cfg = SiteConfig()
        assert cfg.route_by_number is True
        assert cfg.fallback_route is True
        assert cfg.extra_number_prefixes == []

    def test_normalizes_and_rejects_bad_regex(self) -> None:
        assert SiteConfig(extra_number_prefixes=[" abc ", "abc", ""]).extra_number_prefixes == ["abc"]
        with pytest.raises(ValidationError):
            SiteConfig(extra_number_prefixes=["re:("])


class _Fake:
    """带 accepts 的假来源: 记录 fetch 调用."""

    def __init__(self, accepts: bool) -> None:
        self._accepts = accepts
        self.fetched = 0

    def accepts(self, query: SearchQuery) -> bool:
        return self._accepts

    async def fetch(self, query, options=None):
        self.fetched += 1
        return MediaMetadata(number=query.number, title="T")


class TestEngineSkips:
    @pytest.mark.asyncio
    async def test_unrouted_source_is_skipped_silently(self) -> None:
        graph = build_graph(defaultdict(lambda: [SiteName.GIGA, SiteName.DMM]), {})
        giga, dmm = _Fake(False), _Fake(True)
        state = await execute_graph(graph, cast("dict", {"giga": giga, "dmm": dmm}), SearchQuery("MIDE-824"))
        assert giga.fetched == 0
        assert dmm.fetched == 1
        assert state.failed == []
        assert state.sites_queried == ["dmm"]
        assert state.result.field_sources[MetadataField.TITLE] == "dmm"

    @pytest.mark.asyncio
    async def test_source_without_accepts_always_runs(self) -> None:
        class Plain:
            fetched = 0

            async def fetch(self, query, options=None):
                self.fetched += 1
                return MediaMetadata(number=query.number, title="T")

        graph = build_graph(defaultdict(lambda: [SiteName.DMM]), {})
        plain = Plain()
        await execute_graph(graph, cast("dict", {"dmm": plain}), SearchQuery("X-1"))
        assert plain.fetched == 1

    @pytest.mark.asyncio
    async def test_cached_snapshot_bypasses_routing(self) -> None:
        graph = build_graph(defaultdict(lambda: [SiteName.GIGA]), {})
        giga = _Fake(False)
        snap = {"giga": MediaMetadata(number="X-1", title="cached").model_dump()}
        state = await execute_graph(graph, cast("dict", {"giga": giga}), SearchQuery("X-1"), snap)
        assert state.result.title == "cached"
        assert giga.fetched == 0
