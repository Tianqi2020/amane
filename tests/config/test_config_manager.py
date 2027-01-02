"""ConfigManager 测试 - ColdSettings, HotSettings, ConfigManager"""

import os
import tomllib
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from amane.aggregate import SCALAR_FIELDS
from amane.app.bootstrap import build_safe_dirs
from amane.config import (
    SAFE_DIRS_ALLOW_ALL,
    BrowserConfig,
    ColdSettings,
    ConfigManager,
    DiscardConfig,
    DownloadableResource,
    FacetDedupConfig,
    HotSettings,
    MediaServerConfig,
    NetworkConfig,
    NfoConfig,
    NfoImportConfig,
    ScrapingConfig,
    SiteConfig,
    WatermarkConfig,
    WorkerConfig,
)
from amane.config.manager import LANG_METADATA_FIELD_SET, PREFERABLE_FIELDS
from amane.enums import (
    ApiType,
    BrowserBackendName,
    BrowserMode,
    Language,
    MetadataField,
    SiteName,
    WatermarkCorner,
    WatermarkKind,
    WatermarkTarget,
)
from amane.parsing import ContentType

# ---------------------------------------------------------------------------
# ColdSettings
# ---------------------------------------------------------------------------


class TestColdSettings:
    """ColdSettings: 仅环境变量, 不可变"""

    def test_supervised_env(self):
        with patch.dict(os.environ, {"AMANE_SUPERVISED": "1"}):
            assert ColdSettings().supervised is True

    def test_update_url_env(self):
        with patch.dict(os.environ, {"AMANE_UPDATE_URL": "http://127.0.0.1:18765/releases/latest"}):
            assert ColdSettings().update_url == "http://127.0.0.1:18765/releases/latest"

    def test_update_url_empty_env(self):
        with patch.dict(os.environ, {"AMANE_UPDATE_URL": ""}):
            assert ColdSettings().update_url is None

    def test_env_override(self, tmp_path: Path):
        """AMANE_DATA_DIR 环境变量覆盖默认值"""
        custom_dir = tmp_path / "custom_data"
        with patch.dict(os.environ, {"AMANE_DATA_DIR": str(custom_dir)}, clear=False):
            s = ColdSettings()
            assert s.data_dir == custom_dir

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("ALLOW_ALL", "ALLOW_ALL"),
            ("  ALLOW_ALL  ", "ALLOW_ALL"),
            ("", None),
            ("   ", None),
            ("allow_all", [Path("allow_all")]),
            ("ALLOW_ALL,/media", [Path("ALLOW_ALL"), Path("/media")]),
            ("/media,/data", [Path("/media"), Path("/data")]),
        ],
    )
    def test_parse_safe_dirs(self, raw: str, expected: object):
        """整段 ALLOW_ALL 才是哨兵; 大小写不同或夹在列表里都当普通路径."""
        with patch.dict(os.environ, {"AMANE_SAFE_DIRS": raw}):
            assert ColdSettings().safe_dirs == expected

    def test_parse_safe_dirs_rejects_non_path_value(self):
        with patch.dict(os.environ, {"AMANE_SAFE_DIRS": ""}), pytest.raises(ValidationError):
            ColdSettings(safe_dirs=123)  # type: ignore[arg-type]


class TestBuildSafeDirs:
    """build_safe_dirs: ALLOW_ALL / 显式路径 / library 回退."""

    def test_allow_all_is_unrestricted(self, tmp_path: Path):
        watch = tmp_path / "lib"
        watch.mkdir()
        with patch.dict(os.environ, {"AMANE_SAFE_DIRS": SAFE_DIRS_ALLOW_ALL}):
            assert build_safe_dirs(ColdSettings(), [str(watch)]) is None

    def test_explicit_existing_dirs(self, tmp_path: Path):
        a = tmp_path / "a"
        b = tmp_path / "b"
        a.mkdir()
        b.mkdir()
        with patch.dict(os.environ, {"AMANE_SAFE_DIRS": f"{a},{b}"}):
            got = build_safe_dirs(ColdSettings(), [])
        assert got is not None
        assert set(got) == {a.resolve(), b.resolve()}

    def test_explicit_missing_dirs_dropped(self, tmp_path: Path):
        existing = tmp_path / "ok"
        existing.mkdir()
        missing = tmp_path / "gone"
        with patch.dict(os.environ, {"AMANE_SAFE_DIRS": f"{existing},{missing}"}):
            got = build_safe_dirs(ColdSettings(), [])
        assert got == [existing.resolve()]

    def test_explicit_all_missing_is_empty_not_unrestricted(self, tmp_path: Path):
        missing = tmp_path / "gone"
        with patch.dict(os.environ, {"AMANE_SAFE_DIRS": str(missing)}):
            assert build_safe_dirs(ColdSettings(), []) == []

    def test_unset_falls_back_to_library_paths(self, tmp_path: Path):
        lib = tmp_path / "lib"
        lib.mkdir()
        with patch.dict(os.environ, {"AMANE_SAFE_DIRS": ""}):
            got = build_safe_dirs(ColdSettings(), [str(lib), str(tmp_path / "missing")])
        assert got == [lib.resolve()]

    def test_unset_no_libraries_is_empty(self):
        with patch.dict(os.environ, {"AMANE_SAFE_DIRS": ""}):
            assert build_safe_dirs(ColdSettings(), []) == []


# ---------------------------------------------------------------------------
# HotSettings
# ---------------------------------------------------------------------------


class TestHotSettings:
    """HotSettings: 嵌套结构, 带验证, extra=forbid"""

    def test_unknown_field_rejected(self):
        """未知字段应抛出 ValidationError"""
        with pytest.raises(ValidationError, match=r"Extra inputs are not permitted"):
            HotSettings(unknown_field="value")  # type: ignore[call-arg]

    def test_concurrency_too_low(self):
        """worker.concurrency < 1 被拒绝"""
        with pytest.raises(ValidationError, match=r"greater than or equal to 1"):
            HotSettings(worker=WorkerConfig(concurrency=0))

    def test_poll_interval_too_low(self):
        """worker.poll_interval < 0.1 被拒绝"""
        with pytest.raises(ValidationError, match=r"greater than or equal to 0.1"):
            HotSettings(worker=WorkerConfig(poll_interval=0.01))

    def test_poll_interval_too_high(self):
        """worker.poll_interval > 10.0 被拒绝"""
        with pytest.raises(ValidationError, match=r"less than or equal to 10"):
            HotSettings(worker=WorkerConfig(poll_interval=11.0))


class TestMediaServerConfig:
    """Emby / Jellyfin 推送配置的归一化与启用判据."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (" http://media.local:8096/ ", "http://media.local:8096"),
            ("https://media.example/api/", "https://media.example/api"),
            (None, None),
            ("", None),
            ("   ", None),
        ],
    )
    def test_url_normalized(self, raw: str | None, expected: str | None):
        assert MediaServerConfig(url=raw).url == expected

    def test_url_requires_scheme(self):
        with pytest.raises(ValidationError, match=r"http://"):
            MediaServerConfig(url="media.local:8096")

    @pytest.mark.parametrize(
        ("url", "api_key", "expected"),
        [
            ("http://media.local", "key", True),
            ("http://media.local", None, False),
            ("http://media.local", "   ", False),
            (None, "key", False),
            ("", "", False),
        ],
    )
    def test_enabled(self, url: str, api_key: str | None, expected: bool):
        assert MediaServerConfig(url=url, api_key=api_key).enabled is expected


class TestScrapingDownloadResources:
    """download_resources 旧字段迁移."""

    @pytest.mark.parametrize(
        ("payload", "expected"),
        [
            (
                {"download_thumb": True, "download_extrafanart": True},
                [
                    DownloadableResource.thumb,
                    DownloadableResource.poster,
                    DownloadableResource.trailer,
                    DownloadableResource.extrafanart,
                ],
            ),
            (
                {"download_thumb": False, "download_extrafanart": True},
                [DownloadableResource.extrafanart],
            ),
            (
                {"download_thumb": True, "download_extrafanart": False},
                [
                    DownloadableResource.thumb,
                    DownloadableResource.poster,
                    DownloadableResource.trailer,
                ],
            ),
            (
                {"download_thumb": False, "download_extrafanart": False},
                [],
            ),
        ],
    )
    def test_legacy_bool_migration(self, payload: dict, expected: list[DownloadableResource]):
        cfg = ScrapingConfig.model_validate(payload)
        assert cfg.download_resources == expected

    def test_removed_fields_ignored(self):
        cfg = ScrapingConfig.model_validate({"skip_existing": False, "write_nfo": False})
        assert "skip_existing" not in type(cfg).model_fields
        assert "write_nfo" not in type(cfg).model_fields


class TestDebugCaptureMigration:
    def test_scraping_debug_capture_moves_to_logging(self):
        cfg = HotSettings.model_validate({"scraping": {"debug_capture": True}})
        assert cfg.logging.debug_capture is True

    def test_logging_debug_capture_wins_if_both_present(self):
        cfg = HotSettings.model_validate({"scraping": {"debug_capture": True}, "logging": {"debug_capture": False}})
        assert cfg.logging.debug_capture is False


class TestBrowserTimeoutMigration:
    @pytest.mark.parametrize(
        ("payload", "expected"),
        [
            ({"network": {"browser_timeout": 45000}}, 45000),
            ({"network": {"browser": {"backend": "camoufox", "timeout": 60000}}}, 60000),
            ({"network": {"browser_timeout": 45000, "browser": {"timeout": 60000}}}, 60000),
            ({"network": {"browser": {"backend": "solver"}}}, 60000),
        ],
    )
    def test_browser_timeout_moves_into_browser_config(self, payload: dict, expected: int):
        cfg = HotSettings.model_validate(payload)
        assert cfg.network.browser.timeout == expected

    def test_migrated_value_still_validated(self):
        with pytest.raises(ValidationError):
            HotSettings.model_validate({"network": {"browser_timeout": 1000}})


class TestBrowserConfigValidation:
    @pytest.mark.parametrize("url", ["127.0.0.1:8191", "ftp://solver.local"])
    def test_solver_url_requires_http_scheme(self, url: str):
        with pytest.raises(ValidationError):
            BrowserConfig(solver_url=url)

    def test_solver_concurrency_default_and_range(self):
        assert BrowserConfig().solver_concurrency == 2
        for bad in (0, 17):
            with pytest.raises(ValidationError):
                BrowserConfig(solver_concurrency=bad)
        assert BrowserConfig(solver_concurrency=16).solver_concurrency == 16

    def test_solver_url_accepts_https(self):
        assert BrowserConfig(solver_url="https://solver.local:8191").solver_url == "https://solver.local:8191"


class TestBrowserBackendAvailability:
    def test_default_is_empty(self):
        assert BrowserConfig().backend == []

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("off", []),
            ("solver", [BrowserBackendName.SOLVER]),
            (["off"], []),
            (["solver", "off", "solver"], [BrowserBackendName.SOLVER]),
        ],
    )
    def test_off_and_solver_skip_engine_import(
        self, monkeypatch: pytest.MonkeyPatch, raw: object, expected: list[BrowserBackendName]
    ):
        """旧单选值迁移为列表; off 丢弃, 重复去掉; solver 不需要本地引擎."""

        def _raise(name: str) -> None:
            raise ImportError(name)

        monkeypatch.setattr("amane.config.manager.importlib.import_module", _raise)

        assert BrowserConfig.model_validate({"backend": raw}).backend == expected

    def test_keeps_order(self):
        config = BrowserConfig.model_validate({"backend": ["camoufox", "patchright", "solver"]})

        assert config.backend == [BrowserBackendName.CAMOUFOX, BrowserBackendName.PATCHRIGHT, BrowserBackendName.SOLVER]

    def test_schema_offers_ordered_backends_without_off(self):
        schema = BrowserConfig.model_json_schema()["properties"]["backend"]

        assert schema["x-ordered"] is True
        assert "off" not in schema["items"]["enum"]
        assert schema["items"]["enum"][0] == "patchright"

    def test_default_timeouts(self):
        assert BrowserConfig().timeout == 60000
        assert NetworkConfig().timeout == 20.0

    def test_site_schema_is_visible_and_ordered(self):
        schema = SiteConfig.model_json_schema()["properties"]["browser_backend"]

        assert "x-hidden" not in schema
        assert schema["x-ordered"] is True
        assert "off" not in schema["items"]["enum"]

    @pytest.mark.parametrize(
        ("raw", "backend", "mode"),
        [
            (None, [], BrowserMode.AUTO),
            ("off", [], BrowserMode.OFF),
            ("patchright", [BrowserBackendName.PATCHRIGHT], BrowserMode.AUTO),
            (["solver", "solver", "off", "bsk"], [BrowserBackendName.SOLVER, BrowserBackendName.BSK], BrowserMode.AUTO),
        ],
    )
    def test_site_backend_migration(self, raw: object, backend: list[BrowserBackendName], mode: BrowserMode):
        site = SiteConfig.model_validate({"browser_backend": raw})

        assert (site.browser_backend, site.use_browser) == (backend, mode)

    def test_site_backend_default_is_empty(self):
        assert SiteConfig().browser_backend == []

    def test_unavailable_engine_rejected(self, monkeypatch: pytest.MonkeyPatch):
        def _raise(name: str) -> None:
            raise ImportError(name)

        monkeypatch.setattr("amane.config.manager.importlib.import_module", _raise)

        with pytest.raises(ValidationError, match="请改用 solver"):
            BrowserConfig(backend=[BrowserBackendName.CAMOUFOX])
        with pytest.raises(ValidationError, match="请改用 solver"):
            BrowserConfig(backend=[BrowserBackendName.CAMOUFOX, BrowserBackendName.SOLVER])
        # 非首选后端不可用不拒绝整份配置: 运行期按失败切换.
        config = BrowserConfig(backend=[BrowserBackendName.SOLVER, BrowserBackendName.CAMOUFOX])
        assert config.backend == [BrowserBackendName.SOLVER, BrowserBackendName.CAMOUFOX]
        with pytest.raises(ValidationError, match="请改用 solver"):
            SiteConfig(browser_backend=[BrowserBackendName.PATCHRIGHT])


class TestSiteBrowserMode:
    def test_default_is_auto(self):
        assert SiteConfig().use_browser is BrowserMode.AUTO

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (True, BrowserMode.ALWAYS),
            (False, BrowserMode.OFF),
            ("auto", BrowserMode.AUTO),
            ("always", BrowserMode.ALWAYS),
            ("off", BrowserMode.OFF),
        ],
    )
    def test_accepts_modes_and_legacy_bool(self, raw: object, expected: BrowserMode):
        assert SiteConfig.model_validate({"use_browser": raw}).use_browser is expected

    def test_rejects_unknown_mode(self):
        with pytest.raises(ValidationError):
            SiteConfig.model_validate({"use_browser": "browser"})


class TestSiteProxy:
    """站点代理地址必须带协议 (curl 需要它区分 http 与 socks), 空白归一为未配置."""

    @pytest.mark.parametrize(
        "value",
        [
            "http://127.0.0.1:7890",
            "https://proxy.example:8443",
            "socks5://127.0.0.1:1080",
            "socks5h://user:pass@proxy.example:1080",
            "socks4://127.0.0.1:1080",
        ],
    )
    def test_accepts_supported_schemes(self, value: str):
        assert SiteConfig(proxy=value).proxy == value

    @pytest.mark.parametrize("value", ["", "   "])
    def test_blank_becomes_unset(self, value: str):
        assert SiteConfig(proxy=value).proxy is None

    @pytest.mark.parametrize(
        "value",
        [
            "127.0.0.1:1080",  # 无协议: 无法区分 http 与 socks
            "ftp://127.0.0.1:1080",
            "socks5://",
            "socks5://:1080",
            "not a url",
        ],
    )
    def test_rejects_invalid(self, value: str):
        with pytest.raises(ValidationError, match="代理地址必须带协议"):
            SiteConfig(proxy=value)

    def test_defaults(self):
        cfg = SiteConfig()
        assert cfg.proxy is None
        assert cfg.use_proxy is True


class TestScrapingPriorityMigration:
    def test_default_priority_reorders_routes(self):
        cfg = ScrapingConfig.model_validate(
            {
                "default_priority": ["javbus", "javdb"],
                "content_routes": {"censored": ["javdb", "dmm", "javbus"]},
            }
        )
        assert cfg.content_routes[ContentType.CENSORED] == [SiteName.JAVBUS, SiteName.JAVDB, SiteName.DMM]

    def test_strips_empty_field_priority(self):
        cfg = ScrapingConfig.model_validate({"field_priority": {"title": [], "plot": ["dmm"]}})
        assert MetadataField.TITLE not in cfg.field_priority
        assert cfg.field_priority[MetadataField.PLOT] == [SiteName.DMM]

    def test_strips_empty_field_blacklist(self):
        cfg = ScrapingConfig.model_validate({"field_blacklist": {"title": [], "plot": ["dmm"]}})
        assert MetadataField.TITLE not in cfg.field_blacklist
        assert cfg.field_blacklist[MetadataField.PLOT] == [SiteName.DMM]

    def test_no_default_priority_keeps_route_order(self):
        cfg = ScrapingConfig.model_validate({"content_routes": {"censored": ["javbus", "javdb"]}})
        assert cfg.content_routes[ContentType.CENSORED] == [SiteName.JAVBUS, SiteName.JAVDB]
        assert set(cfg.content_routes) == set(ContentType)
        assert cfg.content_routes[ContentType.FC2] == ScrapingConfig().content_routes[ContentType.FC2]

    def test_default_routes_type_specific_heads(self):
        routes = ScrapingConfig().content_routes
        assert routes[ContentType.AMATEUR][0] == SiteName.MGSTAGE
        assert routes[ContentType.CHINESE][0] == SiteName.IQQTV
        assert routes[ContentType.HENTAI][0] == SiteName.GETCHU
        assert routes[ContentType.WESTERN][0] == SiteName.THEPORNDB
        assert SiteName.AVSOX in routes[ContentType.UNCENSORED]
        assert SiteName.FC2PPVDB in routes[ContentType.FC2]
        # 官方电子市场下架的作品只剩索引站在线看站收录, airav 排在 fc2 路线的链尾
        assert routes[ContentType.FC2][-1] == SiteName.AIRAV
        censored = routes[ContentType.CENSORED]
        # 厂商官网在前, DMM / MGS 之后依次是 r18dev、JavLibrary、JavBus、JavDB.
        assert censored[0] == SiteName.OFFICIAL
        order = [SiteName.OFFICIAL, SiteName.DMM, SiteName.MGSTAGE, SiteName.R18DEV, SiteName.JAVLIBRARY]
        order += [SiteName.JAVBUS, SiteName.JAVDB]
        assert [site for site in censored if site in order] == order
        assert routes[ContentType.UNCENSORED][0] == SiteName.ONEPONDO
        assert routes[ContentType.AMATEUR] == [
            SiteName.MGSTAGE,
            SiteName.DMM,
            SiteName.R18DEV,
            SiteName.JAVDB,
            SiteName.JAVBUS,
            SiteName.JAVSTASH,
        ]
        assert routes[ContentType.FC2][0] == SiteName.FC2
        # 默认路由都不含旧 NFO: 它不在列表里时排在最后, 普通刮削不把视频旁的 NFO 当来源.
        for content_type in ContentType:
            assert SiteName.LOCAL_NFO not in routes[content_type]


_DEFAULT_ORDER_FIELDS = [
    MetadataField.TITLE,
    MetadataField.PLOT,
    MetadataField.TAGS,
    MetadataField.SERIES,
    MetadataField.DIRECTORS,
    MetadataField.STUDIO,
    MetadataField.PUBLISHER,
    MetadataField.RUNTIME,
]


class TestSourceOrderSettings:
    def test_field_lists_default(self):
        assert not hasattr(NfoImportConfig(), "order_fields")  # (fork, 2026-12-19) 旧 NFO 不再按来源顺序定值
        # 首选来源 (有码 DMM) 不管简介与标签: 它们按路由顺序取, 片商官网在 DMM 之前.
        assert ScrapingConfig().preferred_fields == [
            f for f in _DEFAULT_ORDER_FIELDS if f not in (MetadataField.PLOT, MetadataField.TAGS)
        ]

    def test_field_lists_dedup_keep_order_and_allow_empty(self):
        cfg = ScrapingConfig.model_validate({"preferred_fields": ["studio", "title", "studio"]})
        assert cfg.preferred_fields == [MetadataField.STUDIO, MetadataField.TITLE]
        assert ScrapingConfig.model_validate({"preferred_fields": []}).preferred_fields == []

    @pytest.mark.parametrize(
        ("model", "key", "bad", "message"),
        [
            (ScrapingConfig, "preferred_fields", "actors", "「演员」不能设首选来源"),
            (ScrapingConfig, "preferred_fields", "release", "「发行日期」不能设首选来源"),
            (ScrapingConfig, "preferred_fields", "poster_urls", "「封面」不能设首选来源"),
            (ScrapingConfig, "preferred_fields", "score", "「评分」不能设首选来源"),
            (ScrapingConfig, "preferred_sites", {"censored": ["minnano"]}, "preferred_sites"),
            (ScrapingConfig, "preferred_sites", {"censored": ["local_nfo"]}, "旧 NFO 不能作首选来源"),
        ],
    )
    def test_invalid_settings_are_rejected(self, model, key, bad, message):
        value = bad if isinstance(bad, dict) else ["title", bad]
        with pytest.raises(ValidationError, match=message):
            model.model_validate({key: value})

    def test_preferable_fields_match_scalar_fields(self):
        assert set(PREFERABLE_FIELDS) == set(SCALAR_FIELDS) - {MetadataField.ACTORS, MetadataField.RELEASE}

    def test_preferred_sites_default_and_completion(self):
        defaults = ScrapingConfig().preferred_sites
        assert defaults[ContentType.CENSORED] == ["dmm"]
        assert all(defaults[ct] == [] for ct in ContentType if ct is not ContentType.CENSORED)
        # 部分给出时补全其余类型; 空列表保留 (关闭首选来源); 未知类型丢弃.
        cfg = ScrapingConfig.model_validate(
            {"preferred_sites": {"censored": [], "amateur": ["mgstage"], "bogus": ["dmm"]}}
        )
        assert set(cfg.preferred_sites) == set(ContentType)
        assert cfg.preferred_sites[ContentType.CENSORED] == []
        assert cfg.preferred_sites[ContentType.AMATEUR] == [SiteName.MGSTAGE]

    def test_local_nfo_is_valid_route_member(self):
        cfg = ScrapingConfig.model_validate({"content_routes": {"fc2": ["javdb", "local_nfo"]}})
        assert cfg.content_routes[ContentType.FC2] == [SiteName.JAVDB, SiteName.LOCAL_NFO]

    def test_local_nfo_is_always_last_in_a_route(self):
        """旧 NFO 只兜底: 排在任何网上来源前面的写法, 校验时被挪到最后."""
        cfg = ScrapingConfig.model_validate({"content_routes": {"fc2": ["local_nfo", "javdb", "dmm"]}})
        assert cfg.content_routes[ContentType.FC2] == [SiteName.JAVDB, SiteName.DMM, SiteName.LOCAL_NFO]

    def test_default_routes_only_use_film_sites(self):
        # 默认表里每个站都是合法的影片来源 (含 local_nfo), 校验不抛错.
        ScrapingConfig.model_validate(ScrapingConfig().model_dump(mode="json"))


class TestFrozenKeyDictCompleteness:
    """x-frozen-keys 全量 dict 缺 key 必须按代码枚举补齐, 未知 key 丢弃."""

    def test_defaults_cover_canonical_keys(self):
        cfg = ScrapingConfig()
        assert set(cfg.site_config) == set(SiteName)
        assert set(cfg.content_routes) == set(ContentType)
        assert MetadataField.TITLE in cfg.field_language
        assert set(cfg.field_language) == LANG_METADATA_FIELD_SET

    @pytest.mark.parametrize(
        ("payload", "javdb_proxy", "javdb_rate"),
        [
            ({"javdb": {"use_proxy": False}}, False, 0.1),  # javdb 默认 0.1 (基础间隔 10 秒), 缺键按新默认
            ({}, True, 0.1),
            ({"gone": {"use_proxy": False}, "javdb": {"rate_limit": 1.0}}, True, 1.0),
        ],
    )
    def test_site_config_partial_or_unknown_fills_all_sites(
        self, payload: dict, javdb_proxy: bool, javdb_rate: float
    ) -> None:
        cfg = ScrapingConfig.model_validate({"site_config": payload})
        assert set(cfg.site_config) == set(SiteName)
        assert cfg.site_config[SiteName.JAVDB].use_proxy is javdb_proxy
        assert cfg.site_config[SiteName.JAVDB].rate_limit == javdb_rate
        assert cfg.site_config[SiteName.GFRIENDS].use_proxy is True

    @pytest.mark.parametrize(
        ("payload", "censored"),
        [
            ({"censored": ["javbus"]}, [SiteName.JAVBUS]),
            ({}, None),
            ({"gone": ["javdb"], "censored": ["javbus", "dmm"]}, [SiteName.JAVBUS, SiteName.DMM]),
        ],
    )
    def test_content_routes_partial_or_unknown_fills_all_types(
        self, payload: dict, censored: list[SiteName] | None
    ) -> None:
        cfg = ScrapingConfig.model_validate({"content_routes": payload})
        defaults = ScrapingConfig()
        assert set(cfg.content_routes) == set(ContentType)
        expected = defaults.content_routes[ContentType.CENSORED] if censored is None else censored
        assert cfg.content_routes[ContentType.CENSORED] == expected
        assert cfg.content_routes[ContentType.FC2] == defaults.content_routes[ContentType.FC2]

    def test_content_routes_empty_list_kept(self):
        cfg = ScrapingConfig.model_validate({"content_routes": {"fc2": []}})
        assert cfg.content_routes[ContentType.FC2] == []
        assert cfg.content_routes[ContentType.CENSORED] == ScrapingConfig().content_routes[ContentType.CENSORED]

    @pytest.mark.parametrize(
        ("payload", "title_lang"),
        [
            ({"title": "jp"}, Language.JP),
            ({}, Language.ZH_CN),
            ({"gone": "en", "score": "en", "title": "jp"}, Language.JP),
        ],
    )
    def test_field_language_partial_or_unknown_fills_lang_fields(self, payload: dict, title_lang: Language) -> None:
        cfg = ScrapingConfig.model_validate({"field_language": payload})
        defaults = ScrapingConfig()
        assert set(cfg.field_language) == set(defaults.field_language)
        assert cfg.field_language[MetadataField.TITLE] == title_lang
        assert cfg.field_language[MetadataField.PLOT] == Language.ZH_CN
        assert MetadataField.SCORE not in cfg.field_language

    @pytest.mark.parametrize("field", ["site_config", "content_routes", "field_language"])
    def test_non_dict_rejected(self, field: str):
        with pytest.raises(ValidationError):
            ScrapingConfig.model_validate({field: "javdb"})


class TestWatermarkConfig:
    def test_partial_corners_fills_rest(self) -> None:
        cfg = WatermarkConfig.model_validate({"corners": {"definition": "top_right", "gone": "bottom_left"}})
        assert cfg.corners[WatermarkKind.DEFINITION] is WatermarkCorner.TOP_RIGHT
        assert cfg.corners[WatermarkKind.SUBTITLE] is WatermarkCorner.TOP_LEFT
        assert "gone" not in cfg.corners

    @pytest.mark.parametrize("scale", [0.02, 0.3])
    def test_scale_out_of_range(self, scale: float) -> None:
        with pytest.raises(ValidationError):
            WatermarkConfig(scale=scale)

    def test_none_corner_accepted(self) -> None:
        cfg = WatermarkConfig.model_validate({"corners": {"subtitle": "none"}})
        assert cfg.corners[WatermarkKind.SUBTITLE] is WatermarkCorner.NONE
        assert cfg.corners[WatermarkKind.DEFINITION] is WatermarkCorner.TOP_LEFT

    def test_targets_default_poster_only(self) -> None:
        """没有 targets (含旧配置) 时只打海报, 封面保持干净."""
        for cfg in (WatermarkConfig(), WatermarkConfig.model_validate({"enabled": True, "scale": 0.1})):
            assert cfg.targets == [WatermarkTarget.POSTER]
            assert WatermarkTarget.THUMB not in cfg.targets

    def test_targets_dedupe_and_reject_unknown(self) -> None:
        cfg = WatermarkConfig.model_validate({"targets": ["thumb", "thumb", "poster"]})
        assert cfg.targets == [WatermarkTarget.THUMB, WatermarkTarget.POSTER]
        assert WatermarkConfig.model_validate({"targets": []}).targets == []
        with pytest.raises(ValidationError):
            WatermarkConfig.model_validate({"targets": ["fanart"]})

    def test_invalid_corner_rejected(self) -> None:
        with pytest.raises(ValidationError):
            WatermarkConfig.model_validate({"corners": {"subtitle": "middle"}})


# ---------------------------------------------------------------------------
# ConfigManager.update()
# ---------------------------------------------------------------------------


class TestConfigManagerUpdate:
    """ConfigManager.update() - patch 合并语义"""

    def test_single_field(self, mgr: ConfigManager):
        """更新单个字段"""
        mgr.update({"network": {"proxy": "socks5://localhost:1080"}})
        assert mgr.hot.network.proxy == "socks5://localhost:1080"

    def test_multiple_fields_same_section(self, mgr: ConfigManager):
        """更新同一 section 中的多个字段"""
        mgr.update({"scraping": {"download_resources": [], "crop_poster": False}})
        assert mgr.hot.scraping.download_resources == []
        assert mgr.hot.scraping.crop_poster is False
        # 其他字段保持不变
        assert mgr.hot.scraping.jpeg_quality == 95

    def test_multiple_sections(self, mgr: ConfigManager):
        """跨多个 section 更新字段"""
        mgr.update(
            {
                "network": {"proxy": "http://proxy:8080"},
                "worker": {"concurrency": 8},
            }
        )
        assert mgr.hot.network.proxy == "http://proxy:8080"
        assert mgr.hot.worker.concurrency == 8

    def test_third_level_patch_keeps_siblings(self, mgr: ConfigManager):
        """三层局部补丁不冲掉同段其他键 (network.browser.solver_url 等)."""
        mgr.update({"network": {"browser": {"solver_url": "http://solver.test:8191"}}})
        mgr.update({"network": {"browser": {"solver_reuse_clearance": False}}})
        assert mgr.hot.network.browser.solver_reuse_clearance is False
        assert mgr.hot.network.browser.solver_url == "http://solver.test:8191"

    def test_free_dict_field_replaced_wholesale(self, mgr: ConfigManager):
        """自由 dict 字段整体替换: 补丁里省略的条目即被删除."""
        mgr.update({"network": {"rate_limits": {"a.test": 1.0, "b.test": 2.0}}})
        mgr.update({"network": {"rate_limits": {"a.test": 1.0}}})
        assert mgr.hot.network.rate_limits == {"a.test": 1.0}
        mgr.update({"network": {"rate_limits": {}}})
        assert mgr.hot.network.rate_limits == {}

    def test_site_config_cookie_entry_can_be_removed(self, mgr: ConfigManager):
        """站点条目内 dict[str, 标量] (cookie) 整体替换: 省略的键即删除 (要确认, 见 test_clear_guard.py), 它的过期记录一并去掉."""
        mgr.update({"scraping": {"site_config": {"javlibrary": {"cookie": {"a": "1", "b": "2"}}}}})
        mgr.update(
            {"scraping": {"site_config": {"javlibrary": {"cookie": {"a": "1"}}}}},
            confirm_clear=["scraping.site_config.javlibrary.cookie"],
        )
        assert mgr.hot.scraping.site_config["javlibrary"].cookie == {"a": "1"}

    def test_patch_one_site_field_keeps_the_rest_of_that_site(self, mgr: ConfigManager):
        """dict[str, 模型] 的已有条目按模型递归合并: 只带一个字段, 同站的 cookie / 过期时间 / 限额都保留."""
        mgr.update(
            {
                "scraping": {
                    "site_config": {
                        "javlibrary": {
                            "cookie": {"a": "1", "b": "2"},
                            "cookie_expires": {"a": 4102444800.0},
                            "hourly_limit": 120,
                        }
                    }
                }
            }
        )
        mgr.update({"scraping": {"site_config": {"javlibrary": {"rate_limit": 0.2}}}})
        cfg = mgr.hot.scraping.site_config["javlibrary"]
        assert cfg.rate_limit == 0.2
        assert cfg.cookie == {"a": "1", "b": "2"}
        assert cfg.cookie_expires == {"a": 4102444800.0}
        assert cfg.hourly_limit == 120

    def test_patch_with_whole_site_entry_gives_the_same_result_as_before(self, mgr: ConfigManager):
        """前端带整条回来: 结果就是带回来的那条."""
        mgr.update({"scraping": {"site_config": {"javlibrary": {"cookie": {"a": "1"}, "hourly_limit": 120}}}})
        whole = mgr.hot.scraping.site_config["javlibrary"].model_dump(mode="json")
        whole.update(rate_limit=0.5, hourly_limit=150, cookie={"c": "3"})
        mgr.update(
            {"scraping": {"site_config": {"javlibrary": whole}}},
            confirm_clear=["scraping.site_config.javlibrary.cookie"],
        )
        assert mgr.hot.scraping.site_config["javlibrary"].model_dump(mode="json") == whole

    def test_patch_one_plugin_field_keeps_other_plugin_fields(self, mgr: ConfigManager):
        mgr.update({"plugins": {"acme.a": {"enabled": True, "config": {"k": "v"}}}})
        mgr.update({"plugins": {"acme.a": {"enabled": False}}})
        assert mgr.hot.plugins["acme.a"].enabled is False
        assert mgr.hot.plugins["acme.a"].config == {"k": "v"}
        mgr.update({"plugins": {"acme.a": {"config": {}}}})  # 条目内的自由 dict 整体替换
        assert mgr.hot.plugins["acme.a"].config == {}

    def test_patch_one_plugin_keeps_other_plugins(self, mgr: ConfigManager):
        """plugins 是 dict[str, 模型]: 按键合并, 只 PATCH 一个插件不冲掉其他插件."""
        mgr.update({"plugins": {"acme.a": {"enabled": True}, "acme.b": {"enabled": True}}})
        mgr.update({"plugins": {"acme.a": {"enabled": False}}})
        assert mgr.hot.plugins["acme.a"].enabled is False
        assert mgr.hot.plugins["acme.b"].enabled is True

    def test_patch_one_site_config_entry_keeps_other_sites(self, mgr: ConfigManager):
        mgr.update({"scraping": {"site_config": {"javlibrary": {"use_proxy": False}}}})
        mgr.update({"scraping": {"site_config": {"javdb": {"use_proxy": False}}}})
        assert mgr.hot.scraping.site_config["javlibrary"].use_proxy is False
        assert mgr.hot.scraping.site_config["javdb"].use_proxy is False

    def test_empty_patch_noop(self, mgr: ConfigManager):
        """空 patch 不产生任何变化"""
        original = mgr.hot.model_dump()
        mgr.update({})
        assert mgr.hot.model_dump() == original

    def test_invalid_value_rejected(self, mgr: ConfigManager):
        """无效值应抛出 ValidationError, 状态保持不变"""
        original_concurrency = mgr.hot.worker.concurrency
        with pytest.raises(ValidationError):
            mgr.update({"worker": {"concurrency": 99}})
        # 更新失败后状态不变
        assert mgr.hot.worker.concurrency == original_concurrency

    def test_type_coercion(self, mgr: ConfigManager):
        """字符串值由 Pydantic 强制转换为正确类型"""
        mgr.update({"worker": {"concurrency": "5"}})
        assert mgr.hot.worker.concurrency == 5
        assert isinstance(mgr.hot.worker.concurrency, int)

    def test_null_clears_optional(self, mgr: ConfigManager):
        """设置 None 可清除 optional 字段"""
        mgr.update({"network": {"proxy": "http://x"}})
        assert mgr.hot.network.proxy == "http://x"
        mgr.update({"network": {"proxy": None}}, confirm_clear=["network.proxy"])
        assert mgr.hot.network.proxy is None

    def test_empty_section_noop(self, mgr: ConfigManager):
        """空 section 字典不产生任何变化"""
        original = mgr.hot.model_dump()
        mgr.update({"network": {}})
        assert mgr.hot.model_dump() == original

    def test_sequential_updates_accumulate(self, mgr: ConfigManager):
        """多次顺序更新累积变更"""
        mgr.update({"network": {"proxy": "http://a"}})
        mgr.update({"worker": {"concurrency": 6}})
        mgr.update({"scraping": {"crop_poster": False}})

        assert mgr.hot.network.proxy == "http://a"
        assert mgr.hot.worker.concurrency == 6
        assert mgr.hot.scraping.crop_poster is False

    def test_persists_to_toml(self, mgr: ConfigManager):
        """更新会写入 TOML 文件"""
        mgr.update({"network": {"proxy": "socks5://127.0.0.1:7890"}})

        config_path = mgr.cold.config_path
        assert config_path.exists()

        with open(config_path, "rb") as f:
            data = tomllib.load(f)

        assert data["network"]["proxy"] == "socks5://127.0.0.1:7890"

    def test_unknown_section_ignored(self, mgr: ConfigManager):
        """未知 section 被 Pydantic extra=forbid 拒绝"""
        with pytest.raises(ValidationError):
            mgr.update({"nonexistent_section": {"key": "value"}})


# ---------------------------------------------------------------------------
# ConfigManager.load()
# ---------------------------------------------------------------------------


class TestConfigManagerLoad:
    """ConfigManager.load() - 文件创建, 读取"""

    def test_creates_default_toml_if_missing(self, tmp_path: Path):
        """config.toml 不存在时, 使用默认值创建"""
        with patch.dict(os.environ, {"AMANE_DATA_DIR": str(tmp_path)}, clear=False):
            cold = ColdSettings()

        ConfigManager.with_cold(cold)

        config_path = tmp_path / "config.toml"
        assert config_path.exists()

        with open(config_path, "rb") as f:
            data = tomllib.load(f)

        # 默认值不写入 TOML; 只有新装专用的两项明写 (D-01, Q583 ④)
        assert data == {"worker": {"held_types": ["organize"]}, "forum": {"cron": "0 4 * * *", "cron_local": True}}

    def test_reads_existing_toml(self, tmp_path: Path):
        """从已有 TOML 文件读取配置值"""
        config_path = tmp_path / "config.toml"
        config_path.write_text('[network]\nproxy = "http://myproxy:3128"\n\n[worker]\nconcurrency = 10\n')

        with patch.dict(os.environ, {"AMANE_DATA_DIR": str(tmp_path)}, clear=False):
            cold = ColdSettings()

        mgr = ConfigManager.with_cold(cold)

        assert mgr.hot.network.proxy == "http://myproxy:3128"
        assert mgr.hot.worker.concurrency == 10
        # 未指定的字段使用默认值
        assert mgr.hot.scraping.crop_poster is True

    def test_legacy_partial_frozen_dicts_fill_canonical_keys(self, tmp_path: Path):
        """已有 frozen dict 但缺 key 时, 加载后按代码枚举补齐."""
        config_path = tmp_path / "config.toml"
        config_path.write_text(
            "[scraping.site_config.javdb]\n"
            "use_proxy = false\n"
            "\n"
            "[scraping.content_routes]\n"
            'censored = ["javbus"]\n'
            "\n"
            "[scraping.field_language]\n"
            'title = "jp"\n'
        )

        with patch.dict(os.environ, {"AMANE_DATA_DIR": str(tmp_path)}, clear=False):
            cold = ColdSettings()

        mgr = ConfigManager.with_cold(cold)
        scraping = mgr.hot.scraping
        defaults = ScrapingConfig()
        assert set(scraping.site_config) == set(SiteName)
        assert scraping.site_config[SiteName.JAVDB].use_proxy is False
        assert scraping.site_config[SiteName.GFRIENDS].use_proxy is True
        assert set(scraping.content_routes) == set(ContentType)
        assert scraping.content_routes[ContentType.CENSORED] == [
            SiteName.JAVBUS,
            SiteName.SOD_SELECT,
        ]  # 旧落盘路由并入新增的默认站
        assert scraping.content_routes[ContentType.FC2] == defaults.content_routes[ContentType.FC2]
        assert set(scraping.field_language) == set(defaults.field_language)
        assert scraping.field_language[MetadataField.TITLE] == Language.JP
        assert scraping.field_language[MetadataField.PLOT] == Language.ZH_CN

    def test_legacy_paths_section_dropped(self, tmp_path: Path):
        """旧 TOML 的 [paths] 被忽略, extra=forbid 不因此失败."""
        config_path = tmp_path / "config.toml"
        config_path.write_text('[paths]\nmove_mode = "hardlink"\n\n[worker]\nconcurrency = 4\n')

        with patch.dict(os.environ, {"AMANE_DATA_DIR": str(tmp_path)}, clear=False):
            cold = ColdSettings()

        mgr = ConfigManager.with_cold(cold)
        assert mgr.hot.worker.concurrency == 4

    def test_round_trip_preserves_values(self, tmp_path: Path):
        """load → update → load 往返保留所有值"""
        with patch.dict(os.environ, {"AMANE_DATA_DIR": str(tmp_path)}, clear=False):
            cold = ColdSettings()

        mgr1 = ConfigManager.with_cold(cold)
        mgr1.update(
            {
                "network": {"proxy": "socks5://roundtrip:1080"},
                "worker": {"concurrency": 7, "poll_interval": 5.0},
                "scraping": {"crop_poster": False},
                "watcher": {"use_polling": True},
            }
        )

        # 从相同路径重新加载
        mgr2 = ConfigManager.with_cold(cold)

        assert mgr2.hot.network.proxy == "socks5://roundtrip:1080"
        assert mgr2.hot.worker.concurrency == 7
        assert mgr2.hot.worker.poll_interval == 5.0
        assert mgr2.hot.scraping.crop_poster is False
        assert mgr2.hot.watcher.use_polling is True


class TestLLMConfig:
    """llm 配置: 自定义提示词的持久化与归一, api_type 的默认值与往返."""

    def test_round_trip_preserves_prompts(self, mgr: ConfigManager):
        mgr.update({"llm": {"system_prompt": "只用中性词汇.", "field_prompts": {"title": "标题不超过 30 字."}}})

        reloaded = ConfigManager.with_cold(mgr.cold)

        assert reloaded.hot.llm.system_prompt == "只用中性词汇."
        assert reloaded.hot.llm.field_prompts == {MetadataField.TITLE: "标题不超过 30 字."}

    def test_clearing_prompts_restores_builtin(self, mgr: ConfigManager):
        mgr.update({"llm": {"system_prompt": "只用中性词汇.", "field_prompts": {"title": "标题不超过 30 字."}}})
        mgr.update({"llm": {"system_prompt": None, "field_prompts": {}}})

        reloaded = ConfigManager.with_cold(mgr.cold)

        assert reloaded.hot.llm.system_prompt is None
        assert reloaded.hot.llm.field_prompts == {}

    def test_blank_prompts_not_persisted(self, mgr: ConfigManager):
        """空白提示词归一为未配置, 配置段回到全默认时不写入 TOML."""
        mgr.update({"llm": {"system_prompt": "   ", "field_prompts": {"plot": "  "}}})

        with open(mgr.cold.config_path, "rb") as f:
            data = tomllib.load(f)

        assert "llm" not in data
        assert mgr.hot.llm.system_prompt is None
        assert mgr.hot.llm.field_prompts == {}

    def test_unsupported_translate_fields_rejected_on_patch_dropped_on_load(self, mgr: ConfigManager):
        """PATCH 带系列等不支持的字段报错; 旧文件里已有的取值加载时去掉, 下次保存后文件里不再出现."""
        with pytest.raises(ValidationError):
            mgr.update({"llm": {"translate_fields": ["title", "series", "tags"]}})

        mgr.cold.config_path.write_text('[llm]\ntranslate_fields = ["series", "plot"]\n', encoding="utf-8")
        reloaded = ConfigManager.with_cold(mgr.cold)
        assert reloaded.hot.llm.translate_fields == [MetadataField.PLOT]

        reloaded.update({"llm": {"translate_fields": ["title", "tags"]}})
        with open(mgr.cold.config_path, "rb") as f:
            assert tomllib.load(f)["llm"]["translate_fields"] == ["title", "tags"]

    def test_api_type_default_and_round_trip(self, mgr: ConfigManager):
        """默认 chat 与原先固定走 Chat Completions 的语义一致; 未知协议拒绝."""
        assert mgr.hot.llm.api_type is ApiType.CHAT

        mgr.update({"llm": {"api_type": "anthropic"}})
        assert ConfigManager.with_cold(mgr.cold).hot.llm.api_type is ApiType.ANTHROPIC

        with pytest.raises(ValidationError, match=r"Input should be 'chat', 'response' or 'anthropic'"):
            mgr.update({"llm": {"api_type": "bogus"}})


class TestBskBackendAvailability:
    def test_missing_cli_rejects_global_backend(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr("amane.net.bsk.shutil.which", lambda name: None)

        with pytest.raises(ValidationError, match="未找到 bsk CLI"):
            BrowserConfig(backend=[BrowserBackendName.BSK])
        # 来源级覆盖看不到全局 bsk_path, 只在这一层放行, 运行期再报.
        assert SiteConfig(browser_backend=[BrowserBackendName.BSK]).browser_backend == [BrowserBackendName.BSK]

    def test_declared_path_is_enough(self, monkeypatch: pytest.MonkeyPatch, tmp_path):
        fake = tmp_path / "bsk"
        fake.write_text("", encoding="utf-8")
        monkeypatch.setattr("amane.net.bsk.shutil.which", lambda name: None)

        config = BrowserConfig(bsk_path=str(fake), backend=[BrowserBackendName.BSK])

        assert config.backend == [BrowserBackendName.BSK]

    def test_declared_path_must_exist_even_if_path_has_bsk(self, monkeypatch: pytest.MonkeyPatch, tmp_path):
        monkeypatch.setattr("amane.net.bsk.shutil.which", lambda name: "/usr/bin/bsk")

        with pytest.raises(ValidationError, match="未找到 bsk CLI"):
            BrowserConfig(bsk_path=str(tmp_path / "absent"), backend=[BrowserBackendName.BSK])


@pytest.mark.parametrize(
    ("category", "template", "error"),
    [
        # 合法
        ("definition", "分辨率:{value}", None),
        ("definition", "{value}P", None),
        ("frame_rate", "{value}fps", None),
        ("frame_rate", "帧率:{value}", None),
        ("subtitle", "中文字幕", None),
        ("genres", "{value}", None),
        ("definition", "", None),
        # 分辨率 / 帧率: 前后缀都为空 (只有 {value}) 会把真实类型标签认成自己的
        ("definition", "{value}", "前后加上文字"),
        ("definition", "  {value} ", "前后加上文字"),
        ("frame_rate", "{value}", "前后加上文字"),
        # 占位符次数
        ("definition", "分辨率", "恰好包含一次"),
        ("frame_rate", "{value}{value}x", "恰好包含一次"),
        # 中文字幕没有值
        ("subtitle", "{value}", "没有值"),
        ("subtitle", "中文{value}字幕", "没有值"),
        ("subtitle", "{other}", "{value} 以外的占位符"),
    ],
)
def test_nfo_tag_templates_validation(category: str, template: str, error: str | None) -> None:
    payload = {"tags": {category: {"element": "tag", "template": template}}}
    if error is None:
        NfoConfig.model_validate(payload)
        return
    with pytest.raises(ValidationError, match=error):
        NfoConfig.model_validate(payload)


@pytest.mark.parametrize(
    ("update", "ok"),
    [
        ({"recovery_percent": 0}, True),
        ({"recovery_percent": 10}, True),
        ({"recovery_percent": -1}, False),
        ({"recovery_percent": 11}, False),
        ({"rar_path": ""}, False),
        ({"rar_path": "   "}, False),
        ({"archive_root": ""}, True),
        ({"archive_root": "relative/dir"}, False),
        ({"archive_root": str(Path(os.sep).resolve())}, True),
        ({"password": "  pw  "}, True),
        ({"preset_reasons": ["a", " a ", "", "b"]}, True),
    ],
)
def test_discard_config_validation(update: dict, ok: bool) -> None:
    if ok:
        DiscardConfig.model_validate(update)
    else:
        with pytest.raises(ValidationError):
            DiscardConfig.model_validate(update)


def test_discard_config_cleans_values() -> None:
    config = DiscardConfig.model_validate({"password": "  pw  ", "preset_reasons": ["a", " a ", "", "b"]})

    assert config.password == "pw"
    assert config.preset_reasons == ["a", "b"]
    assert DiscardConfig().preset_reasons


@pytest.mark.parametrize(
    ("update", "ok"),
    [
        ({}, True),
        ({"min_confidence": 0}, True),
        ({"min_confidence": 1}, True),
        ({"min_confidence": 1.01}, False),
        ({"min_confidence": -0.1}, False),
        ({"auto_merge": False, "sync_nfo": False}, True),
    ],
)
def test_facet_dedup_config_validation(update: dict, ok: bool) -> None:
    if ok:
        FacetDedupConfig.model_validate(update)
    else:
        with pytest.raises(ValidationError):
            FacetDedupConfig.model_validate(update)


def test_facet_dedup_config_defaults() -> None:
    config = HotSettings().facet_dedup

    assert (config.min_confidence, config.auto_merge, config.sync_nfo) == (0.8, True, True)


@pytest.mark.parametrize(
    ("llm", "language", "expected"),
    [
        ({"enabled": True, "api_key": "k", "translate_fields": ["tags"]}, Language.ZH_CN, Language.ZH_CN),
        ({"enabled": True, "api_key": "k", "translate_fields": ["tags"]}, Language.ZH_TW, Language.ZH_TW),
        ({"enabled": True, "api_key": "k", "translate_fields": ["tags"]}, Language.JP, None),
        ({"enabled": True, "api_key": "k", "translate_fields": ["tags"]}, Language.EN, None),
        ({"enabled": True, "api_key": "k", "translate_fields": ["title"]}, Language.ZH_CN, None),
        ({"enabled": False, "api_key": "k", "translate_fields": ["tags"]}, Language.ZH_CN, None),
        ({"enabled": True, "api_key": None, "translate_fields": ["tags"]}, Language.ZH_CN, None),
    ],
)
def test_tag_glyph_target_requires_tag_translation_and_chinese_target(llm: dict, language: Language, expected) -> None:
    hot = HotSettings.model_validate({"llm": llm, "scraping": {"field_language": {"tags": language}}})
    assert hot.tag_glyph_target() == expected


def test_discard_password_change_keeps_old_one(mgr: ConfigManager) -> None:
    mgr.update({"discard": {"password": "A"}})
    assert [k.password for k in mgr.hot.discard.keys] == ["A"]

    mgr.update({"discard": {"password": "B"}})
    mgr.update({"discard": {"recovery_percent": 4}})  # 不动密码: 不再追加
    mgr.update({"discard": {"password": "A"}})
    mgr.update({"discard": {"password": "B"}})  # 回到旧值再换走: 不重复

    assert mgr.hot.discard.password == "B"
    assert [k.password for k in mgr.hot.discard.keys] == ["A", "B"]
    assert mgr.hot.discard.known_passwords() == ["B", "A"]


def test_discard_password_cleared_keeps_old_one_and_survives_reload(mgr: ConfigManager) -> None:
    mgr.update({"discard": {"password": "A"}})
    mgr.update({"discard": {"password": ""}}, confirm_clear=["discard.password"])

    ids = [k.id for k in mgr.hot.discard.keys]
    assert [k.password for k in mgr.hot.discard.keys] == ["A"]
    reloaded = ConfigManager.with_cold(mgr.cold)
    assert [(k.id, k.password) for k in reloaded.hot.discard.keys] == [(ids[0], "A")]


def test_discard_password_preview_does_not_touch_current(mgr: ConfigManager) -> None:
    mgr.update({"discard": {"password": "A"}})

    preview = mgr.preview({"discard": {"password": "B"}})

    assert [k.password for k in preview.discard.keys] == ["A", "B"]
    assert [k.password for k in mgr.hot.discard.keys] == ["A"]


def test_discard_previous_passwords_hidden_in_schema() -> None:
    schema = DiscardConfig.model_json_schema()["properties"]
    assert schema["previous_passwords"]["x-hidden"] is True
    assert "旧密码会自动保留" in schema["password"]["description"]


def test_unknown_birthday_tier_keys_are_removed_from_the_file_at_startup(tmp_path) -> None:
    """(fork) 旧版留下的档次键启动时清一次."""
    from amane.config import ColdSettings

    cold = ColdSettings(data_dir=tmp_path)
    cold.config_path.parent.mkdir(parents=True, exist_ok=True)
    cold.config_path.write_text('[actor_scraping.birthday_source_tiers]\ngone_site = "official"\n', encoding="utf-8")
    ConfigManager.with_cold(cold)
    assert "gone_site" not in cold.config_path.read_text(encoding="utf-8")


def test_xslist_default_interval_is_three_seconds() -> None:
    """(fork, Q372) xslist 默认约 3 秒一次; 用户已存的值照用."""
    assert HotSettings().scraping.site_config[SiteName.XSLIST].rate_limit == 0.34
    stored = HotSettings.load_lenient({"scraping": {"site_config": {"xslist": {"rate_limit": 0.2}}}})
    assert stored.scraping.site_config[SiteName.XSLIST].rate_limit == 0.2
