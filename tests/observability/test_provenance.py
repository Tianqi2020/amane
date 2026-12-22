"""刮削来历的指纹口径: 步骤表归属、脱敏、稳定性."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

import pytest

from amane.config import HotSettings
from amane.observability.provenance import (
    STAGE_RULES,
    ProvenanceStage,
    StageJudge,
    changed_keys,
    fingerprint_of,
    snapshots,
)

S = ProvenanceStage


def _with(patch: dict[tuple[str, ...], Any], base: HotSettings | None = None) -> HotSettings:
    dump = (base or HotSettings()).model_dump(mode="json")
    for path, value in patch.items():
        node = dump
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = deepcopy(value)
    return HotSettings.model_validate(dump)


def _fingerprints(hot: HotSettings) -> dict[ProvenanceStage, str]:
    return {stage: snap.fingerprint for stage, snap in snapshots(hot).items()}


def _changed_stages(before: HotSettings, after: HotSettings) -> set[ProvenanceStage]:
    old, new = _fingerprints(before), _fingerprints(after)
    return {stage for stage in ProvenanceStage if old[stage] != new[stage]}


_WITH_SECRETS = _with(
    {
        ("llm", "api_key"): "key-1",
        ("nfo_import", "api_key"): "key-1",
        ("scraping", "site_config", "javdb", "cookie"): {"sid": "1"},
        ("plugins",): {"demo": {"enabled": True, "config": {"api_key": "p1", "lang": "ja"}}},
    }
)

CASES: list[tuple[str, dict[tuple[str, ...], Any], set[ProvenanceStage]]] = [
    ("llm 模型名", {("llm", "model"): "gpt-x"}, {S.TRANSLATE}),
    ("llm 开关", {("llm", "enabled"): True}, {S.TRANSLATE}),
    ("llm 提示词", {("llm", "system_prompt"): "请直译"}, {S.TRANSLATE}),
    ("llm 限速不进指纹", {("llm", "rate_limit"): 9.0}, set()),
    ("llm 超时不进指纹", {("llm", "timeout"): 5.0}, set()),
    ("llm 并发不进指纹", {("llm", "max_concurrency"): 7}, set()),
    ("网络超时不进指纹", {("network", "timeout"): 99.0}, set()),
    ("全局代理不进指纹", {("network", "proxy"): "http://127.0.0.1:1"}, set()),
    ("worker 并发不进指纹", {("worker", "concurrency"): 3}, set()),
    ("日志级别不进指纹", {("logging", "level"): "DEBUG"}, set()),
    ("站点域名", {("scraping", "site_config", "javdb", "base_url"): "https://example.test"}, {S.AGGREGATE}),
    ("站点限速不进指纹", {("scraping", "site_config", "javdb", "rate_limit"): 9}, set()),
    ("站点代理不进指纹", {("scraping", "site_config", "javdb", "use_proxy"): False}, set()),
    ("站点 cookie 不进指纹", {("scraping", "site_config", "javdb", "cookie"): {"sid": "2"}}, set()),
    ("站点番号路由", {("scraping", "site_config", "mgstage", "route_by_number"): False}, {S.AGGREGATE}),
    ("类型路由", {("scraping", "content_routes", "censored"): ["dmm"]}, {S.AGGREGATE}),
    ("字段优先级", {("scraping", "field_priority"): {"title": ["dmm"]}}, {S.AGGREGATE}),
    ("字段排除", {("scraping", "field_blacklist"): {"title": ["javdb"]}}, {S.AGGREGATE}),
    ("标题简介首选来源", {("scraping", "preferred_sites", "censored"): ["javdb"]}, {S.AGGREGATE}),
    ("标题目标语言", {("scraping", "field_language", "title"): "jp"}, {S.AGGREGATE, S.TRANSLATE}),
    ("导演目标语言", {("scraping", "field_language", "directors"): "jp"}, {S.AGGREGATE}),
    ("下载资源", {("scraping", "download_resources"): ["thumb"]}, {S.IMAGES}),
    ("海报裁剪", {("scraping", "crop_poster"): False}, {S.IMAGES}),
    ("jpeg 质量", {("scraping", "jpeg_quality"): 80}, {S.IMAGES}),
    ("水印开关", {("watermark", "enabled"): True}, {S.IMAGES}),
    ("刮削不再超分, 超分阈值不进指纹", {("sr", "max_dim_threshold"): 800}, set()),
    ("超分并发不进指纹", {("sr", "concurrency"): 4}, set()),
    ("裁决把握度不进指纹", {("nfo_import", "min_confidence"): 0.5}, set()),
    ("裁决模型不进指纹", {("nfo_import", "model"): "m2"}, set()),
    ("旧 NFO 限速不进指纹", {("nfo_import", "rate_limit"): 9.0}, set()),
    ("旧 NFO 自动读取不进指纹", {("nfo_import", "auto_on_scrape"): True}, set()),
    ("NFO 分级", {("nfo", "mpaa"): "R18"}, {S.NFO_WRITE}),
    ("NFO 合集", {("nfo", "write_set"): False}, {S.NFO_WRITE}),
    ("NFO 备份不进指纹", {("nfo", "backup_existing"): False}, set()),
    ("整理查重不进指纹", {("nfo", "duplicate_check"): False}, set()),
    ("落盘前确认不进指纹", {("nfo", "gate_disabled_kinds"): ["image"]}, set()),
    ("插件启用", {("plugins",): {"demo": {"enabled": False, "config": {}}}}, {S.AGGREGATE}),
    ("r18 数据库名", {("r18", "db_name"): "other"}, {S.AGGREGATE}),
    ("打码还原", {("unmask", "maker_masks"): False}, {S.AGGREGATE}),
    ("r18 导入超时不进指纹", {("r18", "read_timeout"): 5}, set()),
    ("助理设置不进指纹", {("agent", "model"): "other"}, set()),
]


@pytest.mark.parametrize(("patch", "expected"), [(c[1], c[2]) for c in CASES], ids=[c[0] for c in CASES])
def test_only_owning_stages_change(patch: dict[tuple[str, ...], Any], expected: set[ProvenanceStage]) -> None:
    base = HotSettings()
    assert _changed_stages(base, _with(patch, base)) == expected


SECRET_ROTATIONS: list[tuple[str, dict[tuple[str, ...], Any]]] = [
    ("llm 密钥", {("llm", "api_key"): "key-2"}),
    ("旧 NFO 密钥", {("nfo_import", "api_key"): "key-2"}),
    ("站点 cookie", {("scraping", "site_config", "javdb", "cookie"): {"sid": "2"}}),
    ("插件密钥", {("plugins",): {"demo": {"enabled": True, "config": {"api_key": "p2", "lang": "ja"}}}}),
]


@pytest.mark.parametrize("patch", [c[1] for c in SECRET_ROTATIONS], ids=[c[0] for c in SECRET_ROTATIONS])
def test_rotating_a_secret_keeps_fingerprints(patch: dict[tuple[str, ...], Any]) -> None:
    assert _changed_stages(_WITH_SECRETS, _with(patch, _WITH_SECRETS)) == set()


def test_configuring_a_secret_changes_the_owning_stage() -> None:
    """密钥从无到有: 翻译原先不可用, 之后可用, 该步骤的结果会变; 裁决的密钥不属于任何步骤."""
    base = HotSettings()
    assert _changed_stages(base, _with({("llm", "api_key"): "k"}, base)) == {S.TRANSLATE}
    assert _changed_stages(base, _with({("nfo_import", "api_key"): "k"}, base)) == set()


def test_fingerprint_is_stable_and_twelve_hex() -> None:
    first, second = snapshots(HotSettings()), snapshots(HotSettings())
    assert {k: v.fingerprint for k, v in first.items()} == {k: v.fingerprint for k, v in second.items()}
    for snap in first.values():
        assert len(snap.fingerprint) == 12
        int(snap.fingerprint, 16)


def test_fingerprint_ignores_key_order() -> None:
    assert fingerprint_of({"a": 1, "b": [2, 3]}) == fingerprint_of({"b": [2, 3], "a": 1})
    assert fingerprint_of({"b": [3, 2]}) != fingerprint_of({"b": [2, 3]})


def test_every_rule_resolves_against_defaults() -> None:
    dump_keys = {stage: set(snap.values) for stage, snap in snapshots(HotSettings()).items()}
    prefixes = {
        "scraping.site_config.*.base_url": "scraping.site_config.javdb.base_url",
        "scraping.site_config.*.official_routes": "scraping.site_config.official.official_routes",
        "scraping.site_config.*.route_by_number": "scraping.site_config.mgstage.route_by_number",
        "scraping.site_config.*.fallback_route": "scraping.site_config.mgstage.fallback_route",
        "scraping.site_config.*.extra_number_prefixes": "scraping.site_config.mgstage.extra_number_prefixes",
    }
    for stage, rules in STAGE_RULES.items():
        for rule in rules:
            probe = prefixes.get(rule, rule)
            assert any(key == probe or key.startswith(f"{probe}.") for key in dump_keys[stage]), (
                f"{stage}: {rule} 没有匹配任何设置"
            )


def test_values_are_redacted_and_flat() -> None:
    hot = _with(
        {
            ("llm", "api_key"): "secret-key",
            ("scraping", "site_config", "javdb", "cookie"): {"sid": "secret-cookie"},
            ("plugins",): {"demo": {"enabled": True, "config": {"api_key": "secret-plugin", "lang": "ja"}}},
        }
    )
    snaps = snapshots(hot)
    assert snaps[S.TRANSLATE].values["llm.api_key"] == "***"
    assert snaps[S.AGGREGATE].values["plugins.demo.config.api_key"] == "***"
    assert snaps[S.AGGREGATE].values["plugins.demo.config.lang"] == "ja"
    blob = repr([s.values for s in snaps.values()])
    assert "secret" not in blob
    assert "cookie" not in blob


def test_changed_keys_reports_leaf_paths() -> None:
    old = snapshots(HotSettings())[S.TRANSLATE].values
    new = snapshots(_with({("llm", "model"): "m", ("scraping", "field_language", "title"): "jp"}))[S.TRANSLATE].values
    assert changed_keys(old, new) == ["llm.model", "scraping.field_language.title"]
    assert changed_keys(old, old) == []
    assert changed_keys({"a": 1}, {"b": 2}) == ["a", "b"]


_CUSTOM = _with(
    {
        ("llm", "model"): "claude-opus-5-5",
        ("llm", "field_prompts"): {"title": "直译"},
        ("scraping", "field_blacklist"): {"title": ["javdb"]},
        ("unmask", "maker_masks"): False,
    }
)

JUDGED: list[tuple[str, ProvenanceStage, dict[str, Any], dict[tuple[str, ...], Any], list[str]]] = [
    # (说明, 步骤, 记录里要改的键 (None = 当时没有这个键), 之后改的设置, 算「改过」的路径)
    ("什么都没改", S.TRANSLATE, {}, {}, []),
    ("同一档型号升级", S.TRANSLATE, {}, {("llm", "model"): "claude-opus-5-6"}, []),
    ("改成最新型号的写法", S.TRANSLATE, {}, {("llm", "model"): "claude-opus-latest"}, []),
    ("换了一档", S.TRANSLATE, {}, {("llm", "model"): "claude-sonnet-5-6"}, ["llm.model"]),
    ("换成别家模型", S.TRANSLATE, {}, {("llm", "model"): "qwen3:14b"}, ["llm.model"]),
    ("新增的设置仍是默认值", S.TRANSLATE, {"llm.english_model": None}, {}, []),
    (
        "新增的设置已改成别的值",
        S.TRANSLATE,
        {"llm.english_model": None},
        {("llm", "english_model"): "m"},
        ["llm.english_model"],
    ),
    ("新增的设置早先就不是默认值", S.AGGREGATE, {"unmask.maker_masks": None}, {}, ["unmask.maker_masks"]),
    ("程序删掉的设置", S.AGGREGATE, {"unmask.retired_option": True}, {}, []),
    ("程序删掉的站点", S.AGGREGATE, {"scraping.site_config.retired.base_url": "https://x.test"}, {}, []),
    ("固定键字典里不再有的键", S.AGGREGATE, {"scraping.content_routes.retired": ["dmm"]}, {}, []),
    ("离开步骤表的设置", S.LEGACY_NFO, {"nfo_import.model": "m", "nfo_import.order_fields": ["title"]}, {}, []),
    (
        "用户删掉自己加的提示词",
        S.TRANSLATE,
        {},
        {("llm", "field_prompts"): {}},
        ["llm.field_prompts.title"],
    ),
    (
        "用户删掉自己加的排除规则",
        S.AGGREGATE,
        {},
        {("scraping", "field_blacklist"): {"plot": ["dmm"]}},
        ["scraping.field_blacklist.plot", "scraping.field_blacklist.title"],
    ),
]


@pytest.mark.parametrize(
    ("stage", "recorded_patch", "patch", "expected"), [c[1:] for c in JUDGED], ids=[c[0] for c in JUDGED]
)
def test_judge_counts_only_changes_that_affect_results(
    stage: ProvenanceStage, recorded_patch: dict[str, Any], patch: dict[tuple[str, ...], Any], expected: list[str]
) -> None:
    recorded = dict(snapshots(_CUSTOM, [stage])[stage].values)
    for key, value in recorded_patch.items():
        if value is None:
            del recorded[key]
        else:
            recorded[key] = value
    assert StageJudge(_with(patch, _CUSTOM)).affecting_keys(stage, recorded) == expected


def test_snapshot_subset() -> None:
    assert set(snapshots(HotSettings(), [S.IMAGES])) == {S.IMAGES}


def _changed_paths_full_dump(old: HotSettings, new: HotSettings, scopes: tuple[str, ...]) -> list[str]:
    """优化前的口径: 整份导出、整份脱敏再按 scopes 取值."""
    from amane.observability.provenance import _extract
    from amane.observability.redact import redact_hot

    return changed_keys(
        _extract(redact_hot(old.model_dump(mode="json")), scopes),
        _extract(redact_hot(new.model_dump(mode="json")), scopes),
    )


@pytest.mark.parametrize(("patch", "expected"), [(c[1], c[2]) for c in CASES], ids=[c[0] for c in CASES])
def test_changed_paths_matches_full_dump(patch: dict[tuple[str, ...], Any], expected: set[ProvenanceStage]) -> None:
    """只导出相关分节的 ``changed_paths`` 与整份导出的结果逐条相同 (各步骤的 scopes 与刮削用的 scopes 都比)."""
    from amane.handlers.hot_source import IMAGES_SCOPES, TRANSLATE_SCOPES
    from amane.observability.provenance import changed_paths

    base, changed = HotSettings(), _with(patch)
    for scopes in (*(tuple(r) for r in STAGE_RULES.values()), TRANSLATE_SCOPES, IMAGES_SCOPES, ("*",)):
        assert changed_paths(base, changed, scopes) == _changed_paths_full_dump(base, changed, scopes)
        assert changed_paths(changed, base, scopes) == _changed_paths_full_dump(changed, base, scopes)


def test_changed_paths_same_object_is_empty() -> None:
    from amane.observability.provenance import changed_paths

    hot = HotSettings()
    assert changed_paths(hot, hot, ("*",)) == []
