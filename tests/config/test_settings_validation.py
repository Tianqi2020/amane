"""设置校验: 限速与扩展名规范化、子模型拒绝未知键、磁盘配置宽容加载、生效时机标注."""

from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from structlog.testing import capture_logs

from amane.config import ConfigManager, HotSettings, LLMConfig, NetworkConfig, ScrapingConfig, WatcherConfig
from amane.config.manager import ApplyTiming
from amane.enums import MetadataField
from amane.library.scan import LibraryFileKind, LibraryScan


class TestRateLimits:
    @pytest.mark.parametrize("rate", [0, -1, -0.5, 100.5, 1000])
    def test_rejects_non_positive_or_too_large(self, rate: float):
        with pytest.raises(ValidationError):
            NetworkConfig(rate_limits={"a.test": rate})

    @pytest.mark.parametrize(
        ("raw", "host"),
        [
            ("example.com", "example.com"),
            ("EXAMPLE.com", "example.com"),
            ("  Example.COM  ", "example.com"),
            ("https://Example.com/path/x?y=1", "example.com"),
            ("http://example.com:8080", "example.com"),
            ("example.com:443", "example.com"),
            ("//example.com/", "example.com"),
            ("http://127.0.0.1:8000/x", "127.0.0.1"),
        ],
    )
    def test_host_keys_are_normalized(self, raw: str, host: str):
        assert NetworkConfig(rate_limits={raw: 2}).rate_limits == {host: 2.0}

    @pytest.mark.parametrize("raw", ["", "   ", "https://", "http:///path", "a b/c:x"])
    def test_rejects_keys_without_host(self, raw: str):
        with pytest.raises(ValidationError):
            NetworkConfig(rate_limits={raw: 2})

    def test_normalized_key_hits_limiter_lookup(self):
        """规范化后的键与出站请求取限速器时用的主机写法一致."""
        import httpx

        from amane.net.http import RateLimiters

        net = NetworkConfig(rate_limits={"HTTPS://Img.Example.COM:8443/a": 1.5})
        limiters = RateLimiters.from_config(net.rate_limits, {}, {}, default_rate=net.default_rate_limit)
        host = httpx.URL("https://img.example.com:8443/pic.jpg").host
        assert limiters.get(host) is limiters.get("img.example.com")
        assert limiters.get(host).time_period == pytest.approx(1 / 1.5)


class TestMediaExtensions:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (["mp4"], [".mp4"]),
            (["MP4"], [".mp4"]),
            ([" .Mkv "], [".mkv"]),
            (["mp4", ".MP4", "Mp4"], [".mp4"]),
            ([".mp4", "mkv", ".ts"], [".mp4", ".mkv", ".ts"]),
            ([], []),
        ],
    )
    def test_normalized(self, raw: list[str], expected: list[str]):
        assert WatcherConfig(media_extensions=raw).media_extensions == expected

    @pytest.mark.parametrize("raw", ["", "   ", ".", "..", "a/b", "a\\b", ".mp4/"])
    def test_rejects_bad_entries(self, raw: str):
        with pytest.raises(ValidationError):
            WatcherConfig(media_extensions=[raw])

    def test_scan_matches_videos_after_normalization(self, tmp_path: Path):
        exts = WatcherConfig(media_extensions=["mp4", "MKV", " .Avi "]).media_extensions
        scan = LibraryScan(media_extensions=frozenset(exts))
        kinds = {name: scan.classify(tmp_path / name) for name in ("a.mp4", "b.MKV", "c.avi", "d.txt")}
        assert kinds["a.mp4"] is LibraryFileKind.MEDIA
        assert kinds["b.MKV"] is LibraryFileKind.MEDIA
        assert kinds["c.avi"] is LibraryFileKind.MEDIA
        assert kinds["d.txt"] is None


class TestStrictSubmodels:
    @pytest.mark.parametrize(
        "patch",
        [
            {"network": {"no_such": 1}},
            {"network": {"browser": {"no_such": 1}}},
            {"scraping": {"site_config": {"javdb": {"no_such": 1}}}},
            {"nfo_import": {"typo": True}},
            {"nfo": {"tags": {"genres": {"no_such": 1}}}},
            {"worker": {"concurency": 3}},
            {"no_such_section": {}},
        ],
    )
    def test_nested_unknown_keys_fail_preview(self, mgr: ConfigManager, patch: dict[str, Any]):
        before = mgr.hot.model_copy(deep=True)
        with pytest.raises(ValidationError):
            mgr.preview(patch)
        with pytest.raises(ValidationError):
            mgr.update(patch)
        assert mgr.hot == before

    @pytest.mark.parametrize(
        "patch",
        [
            {"llm": {"field_prompts": {"actors": "x"}}},
            {"llm": {"translate_fields": ["title", "series"]}},
            {"llm": {"translate_fields": ["actors"]}},
        ],
    )
    def test_unsupported_translation_fields_fail(self, mgr: ConfigManager, patch: dict[str, Any]):
        with pytest.raises(ValidationError):
            mgr.preview(patch)

    def test_translation_fields_dedupe_and_keep_order(self):
        cfg = LLMConfig(
            translate_fields=[MetadataField.PLOT, MetadataField.TITLE, MetadataField.PLOT],
            field_prompts={MetadataField.TAGS: "  t  ", MetadataField.TITLE: "  "},
        )
        assert cfg.translate_fields == [MetadataField.PLOT, MetadataField.TITLE]
        assert cfg.field_prompts == {MetadataField.TAGS: "t"}

    @pytest.mark.parametrize(
        ("dotted", "present"),
        [
            ("network.chunk_size", False),
            ("network.chunked_threshold", False),
            ("network.concurrency", False),
            ("agent.rate_limit", False),
            ("media_server.kind", False),
        ],
    )
    def test_removed_fields_are_gone(self, dotted: str, present: bool):
        section, key = dotted.split(".")
        assert (key in type(getattr(HotSettings(), section)).model_fields) is present


class TestLenientLoad:
    def test_old_config_file_loads_and_logs_removed_keys(self, tmp_path: Path, mgr: ConfigManager):
        path = mgr.cold.config_path
        path.write_text(
            "[network]\n"
            "proxy = 'http://p:1'\n"
            "chunk_size = 8388608\n"
            "chunked_threshold = 2097152\n"
            "concurrency = 10\n"
            "[media_server]\n"
            "kind = 'emby'\n"
            "url = 'http://m.local:8096'\n"
            "[agent]\n"
            "rate_limit = 3\n"
            "[llm]\n"
            "translate_fields = ['title', 'series', 'plot']\n"
            "[llm.field_prompts]\n"
            "actors = 'x'\n"
            "plot = 'keep'\n"
            "[no_such_section]\n"
            "a = 1\n"
            "[scraping.site_config.javdb]\n"
            "bogus = 1\n"
            "use_proxy = false\n",
            encoding="utf-8",
        )
        with capture_logs() as logs:
            loaded = ConfigManager.with_cold(mgr.cold)

        hot = loaded.hot
        assert hot.network.proxy == "http://p:1"
        assert hot.media_server.url == "http://m.local:8096"
        assert hot.llm.translate_fields == [MetadataField.TITLE, MetadataField.PLOT]
        assert hot.llm.field_prompts == {MetadataField.PLOT: "keep"}
        assert hot.scraping.site_config["javdb"].use_proxy is False
        removed = {entry["key"] for entry in logs if entry["event"] == "config key removed on load"}
        assert removed == {
            "network.chunk_size",
            "network.chunked_threshold",
            "network.concurrency",
            "media_server.kind",
            "agent.rate_limit",
            "llm.translate_fields",
            "llm.field_prompts.actors",
            "no_such_section",
            "scraping.site_config.javdb.bogus",
        }
        assert all(entry["log_level"] == "warning" for entry in logs if entry["event"] == "config key removed on load")

    def test_removed_keys_disappear_on_next_save(self, mgr: ConfigManager):
        path = mgr.cold.config_path
        path.write_text("[network]\nchunk_size = 8388608\nproxy = 'http://p:1'\n", encoding="utf-8")
        loaded = ConfigManager.with_cold(mgr.cold)
        loaded.update({"worker": {"concurrency": 3}})
        text = path.read_text(encoding="utf-8")
        assert "chunk_size" not in text
        assert "http://p:1" in text

    def test_real_validation_errors_still_raise(self, mgr: ConfigManager):
        mgr.cold.config_path.write_text("[worker]\nconcurrency = 9999\n", encoding="utf-8")
        with pytest.raises(ValidationError):
            ConfigManager.with_cold(mgr.cold)


class TestSnapshotRestore:
    def test_restore_returns_file_and_memory(self, mgr: ConfigManager):
        mgr.update({"worker": {"concurrency": 4}})
        path = mgr.cold.config_path
        before_bytes = path.read_bytes()
        snap = mgr.snapshot()
        mgr.update({"worker": {"concurrency": 7}})
        assert mgr.hot.worker.concurrency == 7
        mgr.restore(snap)
        assert mgr.hot.worker.concurrency == 4
        assert path.read_bytes() == before_bytes


class TestSchemaExtensions:
    def schema(self) -> dict[str, Any]:
        return HotSettings.model_json_schema()

    @pytest.mark.parametrize(
        ("model", "field", "timing"),
        [
            ("WatcherConfig", "use_polling", ApplyTiming.RESTART),
            ("WatcherConfig", "debounce_seconds", ApplyTiming.RESTART),
            ("WatcherConfig", "media_extensions", ApplyTiming.RESTART),
            ("R18Config", "read_user", ApplyTiming.NEXT_IMPORT),
            ("R18Config", "read_password", ApplyTiming.NEXT_IMPORT),
            ("R18Config", "read_timeout", ApplyTiming.NEXT_IMPORT),
            ("ScrapingConfig", "jpeg_quality", ApplyTiming.NEW_ITEMS),
            ("NfoConfig", "lockdata", ApplyTiming.NEW_ITEMS),
            ("NfoConfig", "mpaa", ApplyTiming.NEW_ITEMS),
            ("NfoConfig", "write_set", ApplyTiming.NEW_ITEMS),
            ("NfoConfig", "male_actors", ApplyTiming.NEW_ITEMS),
            ("NfoConfig", "tags", ApplyTiming.NEW_ITEMS),
        ],
    )
    def test_x_apply(self, model: str, field: str, timing: ApplyTiming):
        assert self.schema()["$defs"][model]["properties"][field]["x-apply"] == timing.value

    @pytest.mark.parametrize("field", ["cli_path", "cli_workdir", "cli_max_concurrency", "cli_timeout"])
    def test_x_visible_when_on_cli_fields(self, field: str):
        prop = self.schema()["$defs"]["NfoImportConfig"]["properties"][field]
        assert prop["x-visible-when"] == {"field": "provider", "in": ["claude_cli"]}

    def test_field_prompts_keys_limited_to_translatable(self):
        schema = self.schema()
        ref = schema["$defs"]["LLMConfig"]["properties"]["field_prompts"]["propertyNames"]["$ref"]
        assert schema["$defs"][ref.rsplit("/", 1)[-1]]["enum"] == ["title", "plot", "tags"]

    def test_schema_has_no_x_apply_on_unknown_value(self):
        allowed = {t.value for t in ApplyTiming}

        def walk(node: Any) -> None:
            if isinstance(node, dict):
                if "x-apply" in node:
                    assert node["x-apply"] in allowed
                for v in node.values():
                    walk(v)
            elif isinstance(node, list):
                for v in node:
                    walk(v)

        walk(self.schema())


class TestTitleNoisePatterns:
    def test_default_is_filled_and_blank_entries_dropped(self):
        assert ScrapingConfig().title_noise_patterns
        assert ScrapingConfig(title_noise_patterns=["", "  ", r"【x】"]).title_noise_patterns == [r"【x】"]

    @pytest.mark.parametrize("pattern", ["(", "[a-", "*abc", r"(?P<n"])
    def test_rejects_invalid_regex(self, pattern: str):
        with pytest.raises(ValidationError, match="正则不合法"):
            ScrapingConfig(title_noise_patterns=[pattern])


def test_default_translate_fields_leave_title_in_japanese() -> None:
    """(fork) 默认只翻简介与标签: 标题被译会写进 NFO (要求清单 A-01)."""
    assert LLMConfig().translate_fields == [MetadataField.PLOT, MetadataField.TAGS]
