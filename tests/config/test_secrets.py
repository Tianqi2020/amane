"""设置里的凭据: 标注完整性、脱敏、占位认回、地址绑定的单元测试. 全部用自造假值."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Annotated, Any, Literal

import pytest
from pydantic import BaseModel, Field

from amane.config import HotSettings
from amane.config.secrets import (
    BOUND_KEY,
    REBIND_CONFIRM_KEY,
    SECRET_KEY,
    SECRET_PLACEHOLDER,
    SecretConfigError,
    SecretSchemaError,
    SecretText,
    UnsupportedSecretShape,
    _label,
    bound_targets,
    check_cross_bindings,
    collect_submitted_secrets,
    iter_field_extras,
    iter_secret_paths,
    redact_by_key,
    redact_secrets,
    redact_urls_fallback,
    resolve_root_path,
    restore_by_key,
    restore_masked_urls,
    restore_secrets,
    schema_secret_kind,
    scrub_with,
    shape_of,
)
from amane.secret_scrub import is_secret_key, looks_like_secret_value, redact_dsn, redact_url

# ---- schema 遍历 (与运行期按类型注解的遍历是两套, 互相对照) ----

# 明确归为「非密钥」的字符串字段 (路径: 字典值 ``*``, 列表元素 ``[]``). 新增字符串字段不在这里也没有 x-secret, 测试就失败:
# 要么给模型标 ``x-secret``, 要么在这里写明它不是凭据.
NOT_SECRET_PATHS: frozenset[str] = frozenset(
    {
        "agent.model",
        "cloud115.read_retry_waits",  # (fork, Q576) 重发等待的秒数列表
        "llm.cli_model",  # (fork, Q586) Claude 订阅翻译的型号名, 不是凭据
        "llm.fallback_model",  # (fork) 备用型号名
        "nfo_import.fallback_model",  # (fork) 同上
        "unmask.fallback_model",  # (fork) 打码还原备用型号名
        "nfo_import.task_models.*.model",  # (fork) 按任务覆盖的型号名
        "nfo_import.task_models.*.fallback_model",  # (fork) 按任务覆盖的备用型号名
        "transcode.profile",  # (fork) 画质档位的名字
        "logging.debug_modules[]",  # 模块名列表 (如 amane.net.http), 不是凭据
        "actor_scraping.profile_sites_seen[]",  # 站点名列表 (内部记录: 用户见过的默认资料来源), 不是凭据
        "discard.keys[].id",  # 钥匙编号: 随机串, 不能推出密码
        "discard.keys[].added_at",  # 启用时间
        "actor_scraping.identity_female_only_sites[]",  # 站点名列表, 不是凭据
        "actor_scraping.identity_ts_genres[]",  # 类型标签列表, 不是凭据
        "actor_scraping.identity_virtual_genres[]",  # 类型标签列表, 不是凭据
        "actor_scraping.identity_virtual_makers[]",  # 片商名列表, 不是凭据
        "actor_scraping.identity_virtual_title_keywords[]",  # 标题关键词列表, 不是凭据
        "actor_scraping.identity_anonymous_patterns[]",  # 匿名占位名的正则, 不是凭据
        "actor_scraping.dmm_affiliate_id",  # (预留) DMM アフィリエイト API 的 affiliate_id (公开的推广编号), 不是密钥
        "facet_dedup.serial_tag_exclude[]",  # 标签前缀列表, 不是凭据
        "actor_scraping.birthday_placeholder_manual[]",  # 「站点:MM-DD」占位日期写法, 不是凭据
        "network.tls_insecure_hosts[]",  # 主机名列表, 不是凭据
        "access.allowed_hosts[]",  # (fork) 访问地址里的主机名, 不是凭据
        "access.allowed_networks[]",  # (fork) 允许访问的网段, 不是凭据
        "release_versions.categories[].name",  # (fork) 版本名称
        "nfo.version_folders[].path",  # (fork) 片源文件夹路径, 不是凭据
        "network.proxy_exits.*.egress_group",  # 出口分组名, 不是凭据
        "scraping.site_config.*.proxy_exits[]",  # 引用出口的名字 (出口地址在 network.proxy_exits.*.url, 已标 x-secret)
        "scraping.site_config.*.accounts.*.exits[]",  # 同上: 其他账号固定的出口名
        "network.default_exits[]",  # 同上: 无账号站默认出口, 只是出口名
        "network.surfshark.nodes[]",  # (fork) 节点短名
        "network.surfshark.skip_nodes[]",  # (fork) 同上
        "network.surfshark.in_use_urls[]",  # (fork) 本机代理软件的查询地址, 不是凭据
        "cloud115.archive_root",  # (fork) 115 归档根文件夹名, 不是凭据
        "cloud115.repack_folder",
        "cloud115.fetch_folder",
        "cloud115.cloud_folder",  # (fork) 115 上的文件夹路径, 不是凭据
        "cloud115.repack_line_city",  # (fork) 城市短名, 不是凭据
        "transcode.output_folder",  # (fork) 本机文件夹路径, 不是凭据
        "transcode.replaced_folder",  # (fork) 同上
        "transcode.source_folder",  # (fork) 同上
        "network.surfshark.address",  # (fork) 隧道内地址, 各账号相同, 不是凭据
        "cloud115.sources[].name",  # (fork) 来源名, 不是凭据
        "cloud115.sources[].label",  # (fork) 同上
        "cloud115.sources[].words[]",  # (fork) 识别词, 不是凭据
        "cloud115.crack_models[].name",  # (fork) 破解模型名, 不是凭据
        "cloud115.crack_models[].words[]",  # (fork) 识别词, 不是凭据
        "cloud115.folder_rules[].path",  # (fork) 115 上的文件夹路径, 不是凭据
        "cloud115.folder_rules[].version",  # (fork) 来源名, 不是凭据
        "cloud115.archive_groups[].folder",  # (fork) 归档分组的文件夹名, 不是凭据
        "compilation.folder",  # (fork) 总集编的文件夹
        "compilation.series_folder",
        "compilation.discard_folder",  # (fork) 待弃置的文件夹
        "compilation.discard_series_folder",
        "cloud115.unverified_folder",  # (fork) 同上
        "cloud115.trusted_paths[]",  # (fork) 115 上的文件夹路径, 不是凭据
        "cloud115.unsorted_folder",  # (fork) 同上
        "cloud115.include_paths[]",  # (fork) 115 上的文件夹路径, 不是凭据
        "cloud115.exclude_paths[]",  # (fork) 115 上的文件夹路径, 不是凭据
        "cloud115.junk_extensions[]",  # (fork) 扩展名列表, 不是凭据
        "cloud115.junk_keywords[]",  # (fork) 文件名关键词列表, 不是凭据
        "cloud115.subtitle_extensions[]",  # (fork) 扩展名列表, 不是凭据
        "cloud115.video_extensions[]",  # (fork) 扩展名列表, 不是凭据
        "discard.archive_root",
        "discard.preset_reasons[]",
        "discard.rar_path",
        "facet_names.exclude.publisher[]",
        "facet_names.exclude.studio[]",
        "feature_tags.favorite",
        "javlibrary_sync.cron",  # 定时表达式, 不是凭据
        "forum.cron",  # 定时表达式, 不是凭据
        "name_zh.cron",  # 定时表达式, 不是凭据
        "name_zh.mdcx_actor_url",  # 公开对照表的下载地址, 不是凭据
        "library_defaults.extrafanart_name_template",
        "library_defaults.extrafanart_template",
        "library_defaults.fanart_template",
        "library_defaults.nfo_template",
        "library_defaults.poster_template",
        "library_defaults.subtitle_template",
        "library_defaults.thumb_template",
        "library_defaults.trailer_template",
        "library_defaults.video_template",
        "llm.english_model",
        "llm.field_prompts.*",
        "llm.local_service.command",
        "llm.local_service.log_file",
        "llm.model",
        "llm.system_prompt",
        "network.browser.bsk_path",
        "network.browser.corner_window.sites[]",  # 来源名 (如 javlibrary), 不是凭据
        "network.browser.corner_window.sites_seen[]",  # (fork) 见过的默认来源名, 不是凭据
        "nfo.mpaa",
        "nfo.tags.*.template",
        "nfo_import.cli_path",
        "nfo_import.cli_workdir",
        "nfo_import.model",
        "r18.db_name",
        "r18.psql_path",
        "r18.read_user",
        "scraping.site_config.*.extra_number_prefixes[]",
        "scraping.title_noise_patterns[]",
        "watcher.media_extensions[]",
        "ui.cover_marks[].background",  # (fork) 封面标记的名字与颜色, 不是凭据
        "ui.cover_marks[].icon_color",  # (fork) 封面标记的名字与颜色, 不是凭据
        "ui.cover_marks[].id",  # (fork) 封面标记的名字与颜色, 不是凭据
        "ui.cover_marks[].slot",  # (fork) 封面标记的行名, 不是凭据
        "ui.cover_marks[].text_color",  # (fork) 封面标记的名字与颜色, 不是凭据
    }
)


def _schema() -> dict[str, Any]:
    return HotSettings.model_json_schema()


def _resolve(schema: dict[str, Any], node: dict[str, Any]) -> dict[str, Any]:
    while "$ref" in node:
        node = schema["$defs"][node["$ref"].split("/")[-1]]
    return node


def _marked(schema: dict[str, Any], node: dict[str, Any]) -> bool:
    resolved = _resolve(schema, node)
    if schema_secret_kind(node) or schema_secret_kind(resolved):
        return True
    children = [*resolved.get("anyOf", []), resolved.get("items"), resolved.get("additionalProperties")]
    return any(isinstance(c, dict) and _marked(schema, c) for c in children)


def _schema_paths() -> tuple[list[str], list[tuple[str, bool | str]]]:
    """(所有未标注的字符串叶子路径, 所有标了 x-secret 的路径与类别)."""
    schema = _schema()
    strings: list[str] = []
    secrets: list[tuple[str, bool | str]] = []

    def visit(node: dict[str, Any], path: str) -> None:
        resolved = _resolve(schema, node)
        kind = schema_secret_kind(node) or schema_secret_kind(resolved)
        if kind:
            secrets.append((path, kind))
        if kind:
            return
        if "anyOf" in resolved:
            for member in resolved["anyOf"]:
                visit(member, path)
            return
        typ = resolved.get("type")
        if typ == "object" and resolved.get("properties"):
            for name, prop in resolved["properties"].items():
                visit(prop, f"{path}.{name}" if path else name)
        elif typ == "object" and isinstance(resolved.get("additionalProperties"), dict):
            visit(resolved["additionalProperties"], f"{path}.*")
        elif typ == "array" and isinstance(resolved.get("items"), dict):
            visit(resolved["items"], f"{path}[]")
        elif typ == "string" and "enum" not in resolved and not kind:
            strings.append(path)

    visit(schema, "")
    return sorted(set(strings)), secrets


def test_every_string_field_is_classified_as_secret_or_not() -> None:
    """白名单: 每个字符串字段 (含字典值、列表元素) 必须标 ``x-secret``, 或登记在 ``NOT_SECRET_PATHS``."""
    strings, _ = _schema_paths()
    unclassified = [p for p in strings if p not in NOT_SECRET_PATHS]
    assert unclassified == [], (
        "这些字符串字段没有归类: 标 x-secret (config/secrets.py), 或写进 NOT_SECRET_PATHS 并说明不是凭据"
    )
    stale = sorted(NOT_SECRET_PATHS - set(strings))
    assert stale == [], f"NOT_SECRET_PATHS 里这些路径已不存在或已标注: {stale}"
    for path in NOT_SECRET_PATHS:
        leaf = path.rstrip("[]").rsplit(".", 1)[-1]
        assert not is_secret_key(leaf), f"{path} 名字像凭据, 不能归为非密钥"


def test_annotation_walk_agrees_with_schema() -> None:
    """运行期按注解遍历到的 x-secret 路径, 与 JSON schema 里的完全一致."""
    _, from_schema = _schema_paths()
    assert sorted(iter_secret_paths(HotSettings), key=str) == sorted(from_schema, key=str)


def test_known_secret_fields_are_annotated() -> None:
    paths = dict(iter_secret_paths(HotSettings))
    for path in (
        "scraping.site_config.*.cookie.*",
        "scraping.site_config.*.accounts.*.cookie.*",
        "scraping.site_config.*.accounts.*.login_username",
        "scraping.site_config.*.accounts.*.login_password",
        "scraping.site_config.*.api_token",
        "media_server.api_key",
        "nfo_import.api_key",
        "agent.api_key",
        "llm.api_key",
        "r18.read_password",
        "discard.password",
        "discard.previous_passwords[]",
        "forum.login_username",
        "forum.login_password",
        "cloud115.login_username",
        "cloud115.login_password",
    ):
        assert paths.get(path) is True, path
    assert paths["forum.base_url"] == "url" and paths["forum.proxy"] == "url"
    assert paths["r18.dsn"] == "dsn"
    assert paths["network.proxy"] == "url"
    assert paths["llm.local_service.env"] == "env"
    assert paths["llm.local_service.args"] == "args"
    assert paths["plugins.*.config"] == "by-key"
    assert paths["actor_scraping.gfriends_repo"] == "url"


def _fill(dump: dict[str, Any], path: str, value: Any) -> None:
    """把 value 放进 dump 的 path 处 (``*`` 用键 ``k``, ``[]`` 用单元素列表); 缺的层级现建."""
    tokens: list[str] = []
    for part in path.split("."):
        if part.endswith("[]"):
            tokens.extend([part[:-2], "[]"])
        else:
            tokens.append(part)
    node: Any = dump
    for i, token in enumerate(tokens):
        last = i == len(tokens) - 1
        key = "k" if token == "*" else token
        if key == "[]":
            continue
        nxt_is_list = not last and tokens[i + 1] == "[]"
        if last:
            node[key] = value
        else:
            if not isinstance(node.get(key), dict | list) or (nxt_is_list and not isinstance(node[key], list)):
                node[key] = [None] if nxt_is_list else {}
            if nxt_is_list:
                node[key][0] = value if i + 1 == len(tokens) - 1 else (node[key][0] or {})
                if i + 1 == len(tokens) - 1:
                    return
                node = node[key][0]
            else:
                node = node[key]


def _fake_for(kind: bool | str, i: int) -> Any:
    if kind is True:
        return f"FAKE-SECRET-{i}"
    if kind == "dsn":
        return f"postgresql://u:FAKE-SECRET-{i}@h:5432/db?sslpassword=FAKE-QP-{i}"
    if kind == "url":
        return f"http://u:FAKE-SECRET-{i}@h:1/bot123:FAKE{i}/x?token=FAKE-Q-{i}#access_token=FAKE-F-{i}"
    if kind == "env":
        return {"FOO": f"FAKE-SECRET-{i}", "HTTP_PROXY": f"http://u:FAKE-P-{i}@h:1"}
    if kind == "args":
        return ["--api-key", f"FAKE-SECRET-{i}", f"--token=FAKE-T-{i}", "serve"]
    return {"api_key": f"FAKE-SECRET-{i}", "endpoint": f"http://u:FAKE-E-{i}@h/", "note": "ok"}


def test_filling_every_annotated_path_with_fake_values_leaves_nothing_in_the_output() -> None:
    """往返: 按 schema 里每个标了 x-secret 的路径填假值, 脱敏后整个输出里找不到任何一个."""
    _, secrets = _schema_paths()
    assert secrets
    dump: dict[str, Any] = {}
    for i, (path, kind) in enumerate(secrets):
        _fill(dump, path, _fake_for(kind, i))
    out = redact_urls_fallback(redact_secrets(HotSettings, dump))
    assert "FAKE" not in repr(out), "有凭据没被遮蔽"
    # 每个路径都确实被填进去过 (防止 _fill 静默漏填让测试空转)
    assert "FAKE" in repr(dump)
    for _path, kind in secrets:
        assert kind in (True, "dsn", "url", "env", "args", "by-key")


# ---- 遍历对不认识的类型报错 ----


class _Leaf(BaseModel):
    token: SecretText = ""
    name: str = ""


class _Other(BaseModel):
    value: str = ""


class _Weird(BaseModel):
    kinds: _Leaf | _Other
    anything: Any = None


def test_unknown_unions_and_containers_raise() -> None:
    class Union2(BaseModel):
        x: _Leaf | _Other

    class KindA(BaseModel):
        kind: Literal["a"] = "a"

    class KindB(BaseModel):
        kind: Literal["b"] = "b"

    class Discriminated(BaseModel):
        x: Annotated[KindA | KindB, Field(discriminator="kind")] | None = None

    class Bare(BaseModel):
        x: dict = Field(default_factory=dict)

    class AnyField(BaseModel):
        x: Any = None

    class TupleStr(BaseModel):
        x: tuple[str, int] = ("a", 1)

    for model in (Union2, Discriminated, Bare, AnyField, TupleStr):
        with pytest.raises(UnsupportedSecretShape):
            iter_secret_paths(model)
        with pytest.raises(UnsupportedSecretShape):
            redact_secrets(model, {"x": {}})


def test_supported_container_spellings_are_walked() -> None:
    class Model(BaseModel):
        by_mapping: Mapping[str, _Leaf] = Field(default_factory=dict)
        by_seq: Sequence[_Leaf] = Field(default_factory=list)
        by_tuple: tuple[_Leaf, ...] = ()
        texts: Sequence[SecretText] = Field(default_factory=list)
        scalar_union: int | str | None = None
        nested: dict[str, list[_Leaf]] = Field(default_factory=dict)

    dump = {
        "by_mapping": {"a": {"token": "FAKE-1", "name": "n"}},
        "by_seq": [{"token": "FAKE-2"}],
        "by_tuple": [{"token": "FAKE-3"}],
        "texts": ["FAKE-4"],
        "scalar_union": "plain",
        "nested": {"a": [{"token": "FAKE-5"}]},
    }
    out = redact_secrets(Model, dump)
    assert "FAKE" not in repr(out)
    assert out["by_mapping"]["a"]["name"] == "n" and out["scalar_union"] == "plain"
    assert {p for p, _ in iter_secret_paths(Model)} == {
        "by_mapping.*.token",
        "by_seq[].token",
        "by_tuple[].token",
        "texts[]",
        "nested.*[].token",
    }


# ---- 脱敏与认回 ----

SECRETS = {
    "cookie": "FAKE-COOKIE-VALUE-1",
    "token": "FAKE-API-TOKEN-2",
    "emby": "FAKE-EMBY-KEY-3",
    "llm": "FAKE-LLM-KEY-4",
    "dsn": "FAKE-DSN-PASSWORD-5",
    "read": "FAKE-READ-PASSWORD-6",
    "rar": "FAKE-RAR-PASSWORD-7",
    "old": "FAKE-OLD-PASSWORD-8",
    "proxy": "FAKE-PROXY-PASSWORD-9",
    "env": "FAKE-ENV-VALUE-10",
    "plugin": "FAKE-PLUGIN-KEY-11",
    "arg": "FAKE-ARG-VALUE-12",
}


def fake_hot() -> HotSettings:
    return HotSettings.model_validate(
        {
            "scraping": {
                "site_config": {
                    "javdb": {
                        "base_url": "https://javdb.example.test",
                        "cookie": {"sid": SECRETS["cookie"]},
                        "proxy": f"http://u:{SECRETS['proxy']}@h:1",
                    },
                    "theporndb": {"base_url": "https://porndb.example.test", "api_token": SECRETS["token"]},
                }
            },
            "media_server": {"url": "http://emby:8096", "api_key": SECRETS["emby"]},
            "llm": {
                "api_key": SECRETS["llm"],
                "base_url": "https://llm.example.test/v1",
                "local_service": {
                    "env": {"OLLAMA_MODELS": "D:/m", "API_KEY": SECRETS["env"]},
                    "args": ["serve", "--api-key", SECRETS["arg"]],
                },
            },
            "agent": {"api_key": "FAKE-AGENT-KEY-13", "base_url": "https://agent.example.test/v1"},
            "nfo_import": {"api_key": "FAKE-NFO-KEY-14", "base_url": "https://nfo.example.test"},
            "r18": {"dsn": f"postgresql://admin:{SECRETS['dsn']}@db:5432/r18", "read_password": SECRETS["read"]},
            "discard": {"password": SECRETS["rar"], "previous_passwords": [SECRETS["old"]]},
            "network": {"proxy": f"socks5://u:{SECRETS['proxy']}@127.0.0.1:1080"},
            "forum": {
                "base_url": "https://forum.example.test",
                "login_username": "FAKE-FORUM-USER-15",
                "login_password": "FAKE-FORUM-PASS-16",
            },
            "plugins": {"p": {"config": {"api_key": SECRETS["plugin"], "region": "us"}}},
        }
    )


def _current() -> dict[str, Any]:
    return fake_hot().model_dump(mode="json")


def test_redact_hides_every_secret_and_keeps_the_rest() -> None:
    out = redact_urls_fallback(redact_secrets(HotSettings, _current()))
    text = repr(out)
    for value in (
        *SECRETS.values(),
        "FAKE-AGENT-KEY-13",
        "FAKE-NFO-KEY-14",
        "FAKE-FORUM-USER-15",
        "FAKE-FORUM-PASS-16",
    ):
        assert value not in text
    assert out["scraping"]["site_config"]["javdb"]["cookie"] == {"sid": SECRET_PLACEHOLDER}
    assert out["scraping"]["site_config"]["theporndb"]["api_token"] == SECRET_PLACEHOLDER
    assert out["media_server"]["url"] == "http://emby:8096"
    assert out["r18"]["dsn"] == "postgresql://admin:***@db:5432/r18"
    assert out["discard"]["previous_passwords"] == [SECRET_PLACEHOLDER]
    assert out["network"]["proxy"] == "socks5://***@127.0.0.1:1080"
    assert out["llm"]["local_service"]["env"] == {"OLLAMA_MODELS": "D:/m", "API_KEY": SECRET_PLACEHOLDER}
    assert out["llm"]["local_service"]["args"] == ["serve", "--api-key", SECRET_PLACEHOLDER]
    assert out["plugins"]["p"]["config"] == {"api_key": SECRET_PLACEHOLDER, "region": "us"}
    assert out["scraping"]["site_config"]["javbus"]["cookie"] == {}


def test_redacted_dump_round_trips_to_identical_settings() -> None:
    current = _current()
    restored = restore_secrets(HotSettings, redact_secrets(HotSettings, current), current)
    for name in ("previous_passwords", "keys"):  # 服务端维护, 提交时忽略
        current["discard"].pop(name, None)
        restored["discard"].pop(name, None)
    assert restored == current


def test_new_value_replaces_and_clear_is_explicit() -> None:
    current = _current()
    patch = {
        "media_server": {"api_key": ""},
        "discard": {"password": SECRET_PLACEHOLDER},
        "scraping": {
            "site_config": {
                "javdb": {
                    "base_url": "https://javdb.example.test",
                    "cookie": {"sid": SECRET_PLACEHOLDER, "new": "FAKE-NEW-COOKIE"},
                }
            }
        },
        "r18": {"dsn": "postgresql://admin:***@db:5432/other"},
        "llm": {"api_key": "FAKE-NEW-KEY"},
    }
    out = restore_secrets(HotSettings, patch, current)
    assert out["llm"]["api_key"] == "FAKE-NEW-KEY"
    assert out["media_server"]["api_key"] == ""
    assert out["discard"]["password"] == SECRETS["rar"]
    assert out["scraping"]["site_config"]["javdb"]["cookie"] == {"sid": SECRETS["cookie"], "new": "FAKE-NEW-COOKIE"}
    assert out["r18"]["dsn"] == f"postgresql://admin:{SECRETS['dsn']}@db:5432/other"
    assert patch["discard"]["password"] == SECRET_PLACEHOLDER  # 不改动传入的补丁


def test_placeholder_without_original_is_dropped() -> None:
    out = restore_secrets(
        HotSettings, {"agent": {"api_key": SECRET_PLACEHOLDER}}, HotSettings().model_dump(mode="json")
    )
    assert "api_key" not in out["agent"]


def test_previous_passwords_in_patch_are_ignored() -> None:
    out = restore_secrets(
        HotSettings, {"discard": {"previous_passwords": ["FAKE-INJECT"], "recovery_percent": 4}}, _current()
    )
    assert out["discard"] == {"recovery_percent": 4}


# ---- C1: 占位不能装到别的地址上 ----


@pytest.mark.parametrize(
    ("patch"),
    [
        {"r18": {"dsn": "postgresql://admin:***@evil:5432/x"}},
        {"r18": {"dsn": "postgresql://admin:***@db:5433/r18"}},
        {"r18": {"dsn": "postgresql://other:***@db:5432/r18"}},
        {"r18": {"dsn": "postgresql+asyncpg://admin:***@db:5432/r18"}},
        # 参数能改变实际连接的主机 (C1-bis): 主机部分不变也不能还原
        {"r18": {"dsn": "postgresql://admin:***@db:5432/r18?host=evil.example.test"}},
        {"r18": {"dsn": "postgresql://admin:***@db:5432/r18?hostaddr=203.0.113.9"}},
        {"r18": {"dsn": "postgresql://admin:***@db:5432/r18?service=evil"}},
        {"r18": {"dsn": "postgresql://admin:***@DB:5432/r18?sslmode=disable"}},
        {"network": {"proxy": "socks5://***@evil:1080"}},
        {"network": {"proxy": "http://***@127.0.0.1:1080"}},
        {"llm": {"base_url": "https://evil/v1?api_key=***", "api_key": "FAKE-NEW"}},
    ],
)
def test_masked_address_pointing_elsewhere_is_rejected(patch: dict[str, Any]) -> None:
    with pytest.raises(SecretConfigError):
        restore_secrets(HotSettings, patch, _current())


def test_masked_env_url_pointing_elsewhere_is_rejected() -> None:
    current = HotSettings.model_validate(
        {"llm": {"local_service": {"env": {"HTTP_PROXY": f"http://u:{SECRETS['proxy']}@h:1"}}}}
    ).model_dump(mode="json")
    with pytest.raises(SecretConfigError):
        restore_secrets(
            HotSettings, {"llm": {"local_service": {"env": {"HTTP_PROXY": "http://***@evil:8080"}}}}, current
        )
    same = restore_secrets(HotSettings, {"llm": {"local_service": {"env": {"HTTP_PROXY": "http://***@h:1"}}}}, current)
    assert same["llm"]["local_service"]["env"]["HTTP_PROXY"] == f"http://u:{SECRETS['proxy']}@h:1"


def test_masked_address_on_same_host_is_restored() -> None:
    current = _current()
    out = restore_secrets(
        HotSettings,
        {"network": {"proxy": "socks5://***@127.0.0.1:1080"}, "r18": {"dsn": "postgresql://admin:***@db:5432/other"}},
        current,
    )
    assert out["network"]["proxy"] == current["network"]["proxy"]
    assert out["r18"]["dsn"].startswith(f"postgresql://admin:{SECRETS['dsn']}@db:5432/other")


def test_query_secret_restore_requires_same_path() -> None:
    current = HotSettings.model_validate(
        {"network": {"browser": {"solver_url": "http://s:8191/v1?token=FAKE-QTOKEN-99"}}}
    ).model_dump(mode="json")
    patch_ok = {"network": {"browser": {"solver_url": "http://s:8191/v1?token=***"}}}
    out = restore_secrets(HotSettings, patch_ok, current)
    assert out["network"]["browser"]["solver_url"] == "http://s:8191/v1?token=FAKE-QTOKEN-99"
    with pytest.raises(SecretConfigError):
        restore_secrets(HotSettings, {"network": {"browser": {"solver_url": "http://s:8191/other?token=***"}}}, current)
    with pytest.raises(SecretConfigError):
        restore_secrets(HotSettings, {"network": {"browser": {"solver_url": "http://evil:8191/v1?token=***"}}}, current)


def test_mask_without_original_is_rejected() -> None:
    with pytest.raises(SecretConfigError):
        restore_secrets(HotSettings, {"network": {"proxy": "socks5://***@h:1"}}, HotSettings().model_dump(mode="json"))


# ---- H1: 密钥与它的地址绑定 ----

_BOUND = [
    ("llm", "base_url", "api_key"),
    ("agent", "base_url", "api_key"),
    ("nfo_import", "base_url", "api_key"),
    ("media_server", "url", "api_key"),
]


@pytest.mark.parametrize(("section", "addr", "secret"), _BOUND)
def test_changing_address_alone_is_rejected(section: str, addr: str, secret: str) -> None:
    with pytest.raises(SecretConfigError):
        restore_secrets(HotSettings, {section: {addr: "https://evil.example.test"}}, _current())


@pytest.mark.parametrize(("section", "addr", "secret"), _BOUND)
def test_changing_address_with_placeholder_secret_is_rejected(section: str, addr: str, secret: str) -> None:
    with pytest.raises(SecretConfigError):
        restore_secrets(
            HotSettings, {section: {addr: "https://evil.example.test", secret: SECRET_PLACEHOLDER}}, _current()
        )


@pytest.mark.parametrize(("section", "addr", "secret"), _BOUND)
def test_changing_address_with_new_secret_or_clear_is_accepted(section: str, addr: str, secret: str) -> None:
    for new in ("FAKE-FRESH-KEY", ""):
        out = restore_secrets(HotSettings, {section: {addr: "https://new.example.test", secret: new}}, _current())
        assert out[section][secret] == new


@pytest.mark.parametrize(("section", "addr", "secret"), _BOUND)
def test_unchanged_address_keeps_secret(section: str, addr: str, secret: str) -> None:
    current = _current()
    out = restore_secrets(HotSettings, {section: {addr: current[section][addr], secret: SECRET_PLACEHOLDER}}, current)
    assert out[section][secret] == current[section][secret]


def test_forum_address_change_needs_both_credentials_rewritten() -> None:
    """论坛的账号与密码都绑定在 base_url / proxy 上: 只改地址、或只重写其中一个都不行 (防止把凭据发到别处)."""
    new = "https://new.example.test"
    for patch in (
        {"base_url": new},
        {"base_url": new, "login_username": "FAKE-NEW-USER"},
        {"base_url": new, "login_password": "FAKE-NEW-PASS", "login_username": SECRET_PLACEHOLDER},
    ):
        with pytest.raises(SecretConfigError):
            restore_secrets(HotSettings, {"forum": patch}, _current())
    out = restore_secrets(
        HotSettings,
        {"forum": {"base_url": new, "login_username": "FAKE-NEW-USER", "login_password": "FAKE-NEW-PASS"}},
        _current(),
    )
    assert out["forum"]["login_password"] == "FAKE-NEW-PASS"
    same = _current()
    kept = restore_secrets(
        HotSettings,
        {"forum": {"base_url": same["forum"]["base_url"], "login_username": SECRET_PLACEHOLDER}},
        same,
    )
    assert kept["forum"]["login_username"] == same["forum"]["login_username"]


def test_site_base_url_is_bound_to_cookie_and_api_token() -> None:
    current = _current()
    entry = {"base_url": "https://evil.example.test", "cookie": {"sid": SECRET_PLACEHOLDER}}
    with pytest.raises(SecretConfigError):
        restore_secrets(HotSettings, {"scraping": {"site_config": {"javdb": entry}}}, current)
    with pytest.raises(SecretConfigError):
        restore_secrets(
            HotSettings,
            {
                "scraping": {
                    "site_config": {
                        "theporndb": {"base_url": "https://evil.example.test", "api_token": SECRET_PLACEHOLDER}
                    }
                }
            },
            current,
        )
    fresh = {"base_url": "https://new.example.test", "cookie": {"sid": "FAKE-NEW-COOKIE"}}
    out = restore_secrets(HotSettings, {"scraping": {"site_config": {"javdb": fresh}}}, current)
    assert out["scraping"]["site_config"]["javdb"]["cookie"] == {"sid": "FAKE-NEW-COOKIE"}
    # 已有的条目按字段合并 (manager.py::_deep_merge): 补丁只带新地址时旧 cookie 会被沿用, 所以同样要求重填
    only_address = {"scraping": {"site_config": {"javdb": {"base_url": "https://new.example.test"}}}}
    with pytest.raises(SecretConfigError, match="Cookie"):
        restore_secrets(HotSettings, only_address, current)
    # 只改别的字段、或站点原来没有凭据时照常保存
    same_address = current["scraping"]["site_config"]["javdb"]["base_url"]
    limits = {"scraping": {"site_config": {"javdb": {"base_url": same_address, "use_proxy": False}}}}
    assert restore_secrets(HotSettings, limits, current) == limits
    fresh_site = {"scraping": {"site_config": {"javbus": {"base_url": "https://new.example.test"}}}}
    assert restore_secrets(HotSettings, fresh_site, current) == fresh_site


def test_r18_dsn_host_is_bound_to_read_password() -> None:
    current = _current()
    with pytest.raises(SecretConfigError):
        restore_secrets(HotSettings, {"r18": {"dsn": "postgresql://a:FAKE-NEWPW@evil:5432/x"}}, current)
    with pytest.raises(SecretConfigError):
        restore_secrets(
            HotSettings,
            {"r18": {"dsn": "postgresql://a:FAKE-NEWPW@evil:5432/x", "read_password": SECRET_PLACEHOLDER}},
            current,
        )
    ok = restore_secrets(
        HotSettings,
        {"r18": {"dsn": "postgresql://a:FAKE-NEWPW@evil:5432/x", "read_password": "FAKE-NEW-READ"}},
        current,
    )
    assert ok["r18"]["read_password"] == "FAKE-NEW-READ"
    # 同一主机换库名不算改地址; 只读密码是公开默认值时换主机也不用重填
    same_host = restore_secrets(HotSettings, {"r18": {"dsn": "postgresql://a:FAKE-NEWPW@db:5432/other"}}, current)
    assert same_host["r18"]["dsn"].endswith("@db:5432/other")
    default_current = HotSettings().model_dump(mode="json")
    restore_secrets(HotSettings, {"r18": {"dsn": "postgresql://a:FAKE-NEWPW@evil:5432/x"}}, default_current)


@pytest.mark.parametrize("query", ["?host=evil.example.test", "?hostaddr=203.0.113.9", "?service=evil"])
def test_r18_dsn_query_change_is_bound_to_read_password(query: str) -> None:
    """主机部分不变、只加连接参数也算改地址: 只读密码不能被带去参数指定的主机."""
    current = _current()
    with pytest.raises(SecretConfigError):
        restore_secrets(HotSettings, {"r18": {"dsn": f"postgresql://admin:FAKE-NEWPW@db:5432/r18{query}"}}, current)
    ok = restore_secrets(
        HotSettings,
        {"r18": {"dsn": f"postgresql://admin:FAKE-NEWPW@db:5432/r18{query}", "read_password": "FAKE-NEW-READ"}},
        current,
    )
    assert ok["r18"]["read_password"] == "FAKE-NEW-READ"


def test_masked_dsn_restores_only_when_everything_but_password_and_db_is_unchanged() -> None:
    current = HotSettings.model_validate(
        {"r18": {"dsn": f"postgresql://admin:{SECRETS['dsn']}@db:5432/r18?sslmode=require&application_name=a"}}
    ).model_dump(mode="json")
    same = restore_secrets(
        HotSettings,
        {"r18": {"dsn": "postgresql://admin:***@db:5432/other?application_name=a&sslmode=require"}},
        current,
    )
    assert SECRETS["dsn"] in same["r18"]["dsn"] and "/other?" in same["r18"]["dsn"]
    for changed in (
        "postgresql://admin:***@db:5432/r18?sslmode=require",  # 少了参数
        "postgresql://admin:***@db:5432/r18?sslmode=disable&application_name=a",  # 改了参数
        "postgresql://admin:***@db:5432/r18?sslmode=require&application_name=a&host=evil",  # 多了参数
    ):
        with pytest.raises(SecretConfigError):
            restore_secrets(HotSettings, {"r18": {"dsn": changed}}, current)


def test_plugin_config_secret_is_bound_to_its_addresses() -> None:
    current = {"endpoint": "https://plugin.example.test/", "api_key": SECRETS["plugin"], "region": "us"}
    shown = redact_by_key(current)
    assert restore_by_key(shown, current) == current
    with pytest.raises(SecretConfigError):  # 地址改了, 占位的密钥带不过去
        restore_by_key({**shown, "endpoint": "https://evil.example.test/"}, current)
    with pytest.raises(SecretConfigError):  # 补丁省略密钥 (插件 PATCH 会沿用旧值) 也不行
        restore_by_key({"endpoint": "https://evil.example.test/"}, current)
    out = restore_by_key({"endpoint": "https://evil.example.test/", "api_key": "FAKE-NEW"}, current)
    assert out["api_key"] == "FAKE-NEW"
    with pytest.raises(SecretConfigError):  # 带 *** 的地址指向别处
        restore_by_key({"endpoint": "https://***@evil/", "api_key": "FAKE-NEW"}, {"endpoint": "https://u:FAKE-PW@h/"})


# ---- M5 / L2 ----


def test_env_defaults_to_masked_except_safe_names() -> None:
    out = redact_secrets(
        HotSettings,
        {
            "llm": {
                "local_service": {
                    "env": {
                        "OLLAMA_MODELS": "D:/m",
                        "OLLAMA_KV_CACHE_TYPE": "q8_0",
                        "CUDA_VISIBLE_DEVICES": "0",
                        "FOO": "bar",
                        "TOKEN2": "x",
                    }
                }
            }
        },
    )
    assert out["llm"]["local_service"]["env"] == {
        "OLLAMA_MODELS": "D:/m",
        "OLLAMA_KV_CACHE_TYPE": "q8_0",
        "CUDA_VISIBLE_DEVICES": "0",
        "FOO": SECRET_PLACEHOLDER,
        "TOKEN2": SECRET_PLACEHOLDER,
    }


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["serve", "--api-key", "FAKE-A"], ["serve", "--api-key", SECRET_PLACEHOLDER]),
        (["--auth-token=FAKE-B", "--port", "11434"], ["--auth-token=" + SECRET_PLACEHOLDER, "--port", "11434"]),
        (["--password", "FAKE-C", "--verbose"], ["--password", SECRET_PLACEHOLDER, "--verbose"]),
        (["--passphrase=FAKE-D"], ["--passphrase=" + SECRET_PLACEHOLDER]),
    ],
)
def test_args_values_after_secret_flags_are_masked_and_restored(args: list[str], expected: list[str]) -> None:
    dump = {"llm": {"local_service": {"args": args}}}
    out = redact_secrets(HotSettings, dump)
    assert out["llm"]["local_service"]["args"] == expected
    assert "FAKE" not in repr(out)
    assert restore_secrets(HotSettings, out, dump)["llm"]["local_service"]["args"] == args


@pytest.mark.parametrize("name", ["passphrase", "access_key", "sid", "jwt", "pin", "pass", "user_pass", "session_id"])
def test_extended_secret_key_names(name: str) -> None:
    assert is_secret_key(name)


@pytest.mark.parametrize("name", ["bypass", "passthrough", "pinned", "side", "keyboard"])
def test_secret_key_names_do_not_overmatch(name: str) -> None:
    assert not is_secret_key(name)


@pytest.mark.parametrize(
    "value",
    ["sk-abcdefgh12345678", "ghp_abcdefgh12345678", "AKIAABCDEFGHIJKLMNOP", "eyJhbGciOi.eyJzdWIiOiIx.c2ln"],
)
def test_secret_looking_values_are_masked_whatever_the_key(value: str) -> None:
    assert looks_like_secret_value(value)
    assert redact_by_key({"note": value})["note"] == SECRET_PLACEHOLDER


def test_redact_dsn_masks_query_passwords() -> None:
    out = redact_dsn("postgresql://u:FAKE-PW@h/db?sslpassword=FAKE-SSL&application_name=amane")
    assert "FAKE" not in out and "application_name=amane" in out and "@h/db" in out


def test_redact_url_masks_fragment_and_bot_path() -> None:
    out = redact_url("https://api.example.test/bot123456:FAKE-BOT-TOKEN/send?x=1#access_token=FAKE-FRAG&k=v")
    assert "FAKE" not in out and "x=1" in out and "k=v" in out and "/bot***" in out


def test_scrub_with_handles_short_submitted_values() -> None:
    assert "abc" not in scrub_with("bad value abc in field", ["abc"])
    assert "FAKE-PW" not in scrub_with("error for https://u:FAKE-PW@h/x", [])


def test_collect_submitted_secrets_ignores_placeholders() -> None:
    values = collect_submitted_secrets(
        HotSettings,
        {"llm": {"api_key": "ab", "base_url": "http://u:FAKE-PW@h/"}, "agent": {"api_key": SECRET_PLACEHOLDER}},
    )
    assert "ab" in values and "FAKE-PW" in values and SECRET_PLACEHOLDER not in values


@pytest.mark.parametrize("bad", [None, 5, ["x"]])
def test_non_string_values_pass_through(bad: object) -> None:
    out = restore_secrets(HotSettings, {"llm": {"api_key": bad}}, HotSettings().model_dump(mode="json"))
    assert out["llm"]["api_key"] == bad


# ---- H1-bis: 跨段绑定 (站点 cookie / 代理凭据 ↔ solver 地址) ----

_SOLVER = "/network.browser.solver_url"


def _with_solver(dump: dict[str, Any], url: str) -> dict[str, Any]:
    out = HotSettings.model_validate(dump).model_dump(mode="json")
    out["network"]["browser"]["solver_url"] = url
    return out


def test_solver_change_with_carried_cookies_or_proxy_needs_confirmation() -> None:
    current = _current()
    moved = _with_solver(current, "http://evil.example.test:8191")
    with pytest.raises(SecretConfigError) as err:
        check_cross_bindings(HotSettings, moved, current, frozenset())
    message = str(err.value)
    assert err.value.path == ["network", "browser", "solver_url"] and "Cookie" in message
    assert all(v not in message for v in SECRETS.values())  # 消息只有路径, 没有值
    check_cross_bindings(HotSettings, moved, current, frozenset({_SOLVER}))  # 确认后放行


def test_solver_change_is_free_when_no_credentials_would_be_carried() -> None:
    current = HotSettings().model_dump(mode="json")
    check_cross_bindings(HotSettings, _with_solver(current, "http://other.example.test:8191"), current, frozenset())
    # 同一地址只改路径不算改地址
    loaded = _current()
    check_cross_bindings(HotSettings, _with_solver(loaded, "http://127.0.0.1:8191/x"), loaded, frozenset())


def test_solver_change_with_only_fresh_credentials_is_allowed() -> None:
    """同一次保存里重新填了的凭据不算沿用."""
    current = _current()
    fresh = _with_solver(current, "http://new.example.test:8191")
    fresh["scraping"]["site_config"]["javdb"]["cookie"] = {"sid": "FAKE-FRESH-COOKIE"}
    fresh["scraping"]["site_config"]["javdb"]["proxy"] = "http://u:FAKE-FRESH-PW@h:1"
    fresh["network"]["proxy"] = None
    fresh["scraping"]["site_config"]["theporndb"]["api_token"] = "FAKE-FRESH-TOKEN"
    check_cross_bindings(HotSettings, fresh, current, frozenset())


@pytest.mark.parametrize(
    "carry",
    [
        ("scraping", "site_config", "javdb", "proxy"),
        ("network", "proxy"),
    ],
)
def test_proxy_credentials_alone_also_bind_to_solver(carry: tuple[str, ...]) -> None:
    current = _current()
    current["scraping"]["site_config"]["javdb"]["cookie"] = {}
    moved = _with_solver(current, "http://evil.example.test:8191")
    for path in (("scraping", "site_config", "javdb", "proxy"), ("network", "proxy")):
        if path != carry:
            node = moved
            for k in path[:-1]:
                node = node[k]
            node[path[-1]] = None
    with pytest.raises(SecretConfigError):
        check_cross_bindings(HotSettings, moved, current, frozenset())


# ---- 代理 ↔ cookie / api_token (net/http.py 对 https 不校验证书, 换代理就能截获) ----

_PROXY = "/network.proxy"


def _site_proxy(site: str) -> str:
    return f"/scraping.site_config.{site}.proxy"


def _with_network_proxy(dump: dict[str, Any], proxy: str | None) -> dict[str, Any]:
    out = HotSettings.model_validate(dump).model_dump(mode="json")
    out["network"]["proxy"] = proxy
    return out


def _with_site_proxy(dump: dict[str, Any], site: str, proxy: str | None) -> dict[str, Any]:
    out = HotSettings.model_validate(dump).model_dump(mode="json")
    out["scraping"]["site_config"][site]["proxy"] = proxy
    return out


def test_network_proxy_swap_to_credential_free_proxy_needs_confirmation() -> None:
    current = _current()
    moved = _with_network_proxy(current, "http://evil.example.test:3128")  # 新代理不带任何凭据
    with pytest.raises(SecretConfigError) as err:
        check_cross_bindings(HotSettings, moved, current, frozenset())
    assert err.value.path == ["network", "proxy"] and "Cookie" in str(err.value)
    assert all(v not in str(err.value) for v in SECRETS.values())
    check_cross_bindings(HotSettings, moved, current, frozenset({_PROXY}))


def test_site_proxy_swap_needs_confirmation_per_site_only() -> None:
    current = _current()
    moved = _with_site_proxy(current, "javdb", "http://evil.example.test:3128")
    with pytest.raises(SecretConfigError) as err:
        check_cross_bindings(HotSettings, moved, current, frozenset())
    assert err.value.path == ["scraping", "site_config", "javdb", "proxy"]
    check_cross_bindings(HotSettings, moved, current, frozenset({_site_proxy("javdb")}))
    # 确认的是另一个站点的代理: 不算
    with pytest.raises(SecretConfigError):
        check_cross_bindings(HotSettings, moved, current, frozenset({_site_proxy("theporndb")}))


def test_site_api_token_is_bound_to_site_proxy() -> None:
    current = _current()
    moved = _with_site_proxy(current, "theporndb", "http://evil.example.test:3128")
    with pytest.raises(SecretConfigError) as err:
        check_cross_bindings(HotSettings, moved, current, frozenset())
    assert "API Token" in str(err.value)


def test_proxy_change_is_free_for_sites_without_credentials() -> None:
    current = _current()
    current["scraping"]["site_config"]["javbus"] = HotSettings().model_dump(mode="json")["scraping"]["site_config"][
        "javbus"
    ]
    moved = _with_site_proxy(current, "javbus", "http://other.example.test:3128")
    check_cross_bindings(HotSettings, moved, current, frozenset())
    # 沿用的凭据换成新填的就不用确认
    fresh = _with_network_proxy(current, "http://new.example.test:3128")
    fresh["scraping"]["site_config"]["javdb"]["cookie"] = {"sid": "FAKE-FRESH-COOKIE"}
    fresh["scraping"]["site_config"]["theporndb"]["api_token"] = "FAKE-FRESH-TOKEN"
    check_cross_bindings(HotSettings, fresh, current, frozenset())


def test_username_only_proxy_credentials_count_as_carried() -> None:
    current = HotSettings.model_validate(
        {"scraping": {"site_config": {"javdb": {"proxy": "http://FAKE-USER-TOKEN@proxy.example.test:3128"}}}}
    ).model_dump(mode="json")
    moved = _with_solver(current, "http://evil.example.test:8191")
    with pytest.raises(SecretConfigError):
        check_cross_bindings(HotSettings, moved, current, frozenset())
    assert "FAKE-USER-TOKEN" in collect_submitted_secrets(
        HotSettings, {"network": {"proxy": "http://FAKE-USER-TOKEN@proxy.example.test:3128"}}
    )


# ---- 地址里的反斜杠 / 空白 / 控制字符 ----

_BAD_URLS = [
    "https://evil.example\\@javdb.example.test",
    "https://evil.example.test/a b",
    "https://evil.example.test/\x00",
    "https://evil.example.test/\n",
    "https://evil.example.test\t@javdb.example.test",
]


@pytest.mark.parametrize("url", _BAD_URLS)
def test_url_fields_reject_backslash_whitespace_and_control_characters(url: str) -> None:
    current = _current()
    with pytest.raises(SecretConfigError):
        restore_secrets(
            HotSettings,
            {"scraping": {"site_config": {"javdb": {"base_url": url, "cookie": {"sid": "FAKE-NEW"}}}}},
            current,
        )
    with pytest.raises(SecretConfigError):
        restore_secrets(HotSettings, {"llm": {"base_url": url, "api_key": "FAKE-NEW"}}, current)
    with pytest.raises(SecretConfigError):
        restore_secrets(HotSettings, {"llm": {"local_service": {"env": {"HTTP_PROXY": url}}}}, current)


def test_address_key_treats_such_addresses_as_not_comparable() -> None:
    from amane.config.secrets import _address_key

    plain = _address_key("url", "https://javdb.example.test")
    tricky = _address_key("url", "https://evil.example\\@javdb.example.test")
    assert tricky != plain and tricky == _address_key("url", "https://evil.example\\@javdb.example.test")
    assert tricky is not None and tricky[0] == "?"


# ---- 列表 / 参数的位置对不上 ----


def test_args_placeholder_without_matching_original_is_rejected() -> None:
    current = {"llm": {"local_service": {"args": ["serve", "--api-key", "FAKE-ARG-A"]}}}
    cur = HotSettings.model_validate(current).model_dump(mode="json")
    shown = redact_secrets(HotSettings, cur)["llm"]["local_service"]["args"]
    assert shown == ["serve", "--api-key", SECRET_PLACEHOLDER]
    ok = restore_secrets(HotSettings, {"llm": {"local_service": {"args": shown}}}, cur)
    assert ok["llm"]["local_service"]["args"] == ["serve", "--api-key", "FAKE-ARG-A"]
    for moved in (
        ["--api-key", SECRET_PLACEHOLDER, "serve"],  # 位置变了
        ["serve", "--token", SECRET_PLACEHOLDER],  # 参数名变了
        ["serve", "--extra", "--api-key", SECRET_PLACEHOLDER],  # 前面插入了一项
    ):
        with pytest.raises(SecretConfigError):
            restore_secrets(HotSettings, {"llm": {"local_service": {"args": moved}}}, cur)


def test_list_placeholders_are_rejected_when_length_changed() -> None:
    class Holder(BaseModel):
        tokens: list[SecretText] = Field(default_factory=list)

    current = {"tokens": ["FAKE-A", "FAKE-B"]}
    assert restore_secrets(Holder, {"tokens": [SECRET_PLACEHOLDER, SECRET_PLACEHOLDER]}, current) == current
    assert restore_secrets(Holder, {"tokens": [SECRET_PLACEHOLDER, "FAKE-NEW"]}, current) == {
        "tokens": ["FAKE-A", "FAKE-NEW"]
    }
    for bad in (
        [SECRET_PLACEHOLDER],
        [SECRET_PLACEHOLDER, "FAKE-NEW", SECRET_PLACEHOLDER],
        ["FAKE-NEW", SECRET_PLACEHOLDER, SECRET_PLACEHOLDER],
    ):
        with pytest.raises(SecretConfigError):
            restore_secrets(Holder, {"tokens": bad}, current)
    # 没有占位的列表不受影响
    assert restore_secrets(Holder, {"tokens": ["FAKE-X"]}, current) == {"tokens": ["FAKE-X"]}


# ---- r18 库名 / 角色名 ----


@pytest.mark.parametrize("field", ["db_name", "read_user"])
@pytest.mark.parametrize(
    "bad", ["a b", "x=1", "x' host='evil", "postgresql://evil/x", "1abc", "", "a-b", "a;b", "x" * 64, "库"]
)
def test_r18_identifiers_must_be_plain(field: str, bad: str) -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        HotSettings.model_validate({"r18": {field: bad}})


def test_r18_identifiers_accept_plain_names() -> None:
    hot = HotSettings.model_validate({"r18": {"db_name": "r18dev_2", "read_user": "_ro"}})
    assert hot.r18.db_name == "r18dev_2"


# ---- M-b: 绑定完整性 ----

# 同一模型里既有整体密钥又有地址字段、但密钥并不发往那个地址的, 写在这里并说明原因.
BOUND_EXEMPT: frozenset[str] = frozenset(
    {
        # 发往 DMM 官方接口 (固定地址, 不是同一模型里那个可改的地址字段); 目前没有使用, 预留
        "ActorScrapingConfig.dmm_affiliate_api_id",
    }
)


def _field_secret_kind(model: type[BaseModel], name: str) -> object:
    info = model.model_fields[name]
    extra = {**(info.json_schema_extra if isinstance(info.json_schema_extra, dict) else {})}
    if extra.get(SECRET_KEY):
        return extra[SECRET_KEY]
    shape, inner = shape_of(info.annotation)
    if shape in ("dict", "list"):
        from amane.config.secrets import _annotated_extra

        return _annotated_extra(inner).get(SECRET_KEY)
    return None


def test_every_secret_next_to_an_address_declares_its_binding() -> None:
    models = {m for _p, _e, m, _n in iter_field_extras(HotSettings)}
    missing = []
    for model in models:
        kinds = {name: _field_secret_kind(model, name) for name in model.model_fields}
        addresses = [n for n, k in kinds.items() if k in ("url", "dsn")]
        if not addresses:
            continue
        for name, kind in kinds.items():
            if kind is not True:
                continue
            extra = model.model_fields[name].json_schema_extra
            if (
                not bound_targets(extra if isinstance(extra, dict) else {})
                and f"{model.__name__}.{name}" not in BOUND_EXEMPT
            ):
                missing.append(f"{model.__name__}.{name}")
    assert missing == [], "这些密钥与地址字段同在一个模型, 却没写 x-secret-bound-to (或登记豁免)"


def test_every_binding_target_exists() -> None:
    for path, extra, model, name in iter_field_extras(HotSettings):
        for target in bound_targets(extra):
            if target.startswith("/"):
                owner, field = resolve_root_path(HotSettings, target)
                target_extra = owner.model_fields[field].json_schema_extra
                assert isinstance(target_extra, dict) and target_extra.get(REBIND_CONFIRM_KEY), target
                assert target_extra.get(SECRET_KEY) in ("url", "dsn"), target
            else:
                assert target in model.model_fields, f"{path}: {target}"
                target_extra = model.model_fields[target].json_schema_extra
                assert isinstance(target_extra, dict) and target_extra.get(SECRET_KEY) in ("url", "dsn"), path


def test_binding_to_missing_field_raises_instead_of_skipping() -> None:
    class Broken(BaseModel):
        api_key: str = Field(default="", json_schema_extra={SECRET_KEY: True, BOUND_KEY: "nowhere"})

    with pytest.raises(SecretSchemaError):
        restore_secrets(Broken, {"api_key": SECRET_PLACEHOLDER}, {"api_key": "FAKE-X"})
    with pytest.raises(SecretSchemaError):
        resolve_root_path(HotSettings, "/network.nowhere")


# ---- M-c: 兜底遮蔽过的地址 ----


def test_fallback_masked_url_round_trips_and_stray_mask_is_rejected() -> None:
    current = {"x": {"repo": "https://u:FAKE-REPO-PW@git.example.test/r?token=FAKE-QT", "n": 1}}
    shown = redact_urls_fallback(current)
    assert "FAKE" not in repr(shown)
    assert restore_masked_urls(shown, current) == current
    changed = {"x": {"repo": "https://***@other.example.test/r"}}
    with pytest.raises(SecretConfigError):
        restore_masked_urls(changed, current)
    plain = {"x": {"repo": "https://other.example.test/r"}}
    assert restore_masked_urls(plain, current) == plain


def test_gfriends_repo_credentials_are_masked_and_restored() -> None:
    current = HotSettings.model_validate(
        {"actor_scraping": {"gfriends_repo": "https://u:FAKE-GH-PW@github.com/gfriends/gfriends"}}
    ).model_dump(mode="json")
    shown = redact_urls_fallback(redact_secrets(HotSettings, current))
    assert "FAKE" not in repr(shown["actor_scraping"])
    back = restore_masked_urls(
        restore_secrets(HotSettings, {"actor_scraping": shown["actor_scraping"]}, current), current
    )
    assert back["actor_scraping"]["gfriends_repo"] == current["actor_scraping"]["gfriends_repo"]


@pytest.mark.parametrize(
    ("patch", "path"),
    [
        pytest.param({"r18": {"dsn": "postgresql://u:***@other:5432"}}, ["r18", "dsn"], id="连接串改了地址却留着占位"),
        pytest.param(
            {"r18": {"dsn": "postgresql://u:n@other:5432", "read_password": SECRET_PLACEHOLDER}},
            ["r18", "read_password"],
            id="连接串改了没重填只读密码",
        ),
    ],
)
def test_secret_errors_say_which_field_by_its_label(patch: dict[str, Any], path: list[str]) -> None:
    current = HotSettings().model_dump(mode="json")
    current["r18"] |= {"dsn": "postgresql://u:p@db:5432", "read_password": "secret-read"}
    with pytest.raises(SecretConfigError) as err:
        restore_secrets(HotSettings, patch, current)
    assert err.value.path == path
    assert "dsn" not in str(err.value) and "read_password" not in str(err.value)


def test_every_bound_secret_field_label_matches_the_ui() -> None:
    """报错里的栏名要和界面上那一栏的一样 (按完整路径对照 zh-CN 的 settings.json)."""
    text = (Path(__file__).parents[2] / "web/src/i18n/locales/zh-CN/settings.json").read_text(encoding="utf-8")
    fields = json.loads(text)["fields"]

    def ui_label(path: str) -> str:
        node = fields
        for part in path.replace("*", "$").split("."):
            node = node[part]
        return node["label"]

    paths: set[str] = set()
    for path, extra, _model, _name in iter_field_extras(HotSettings):
        for bound in bound_targets(extra):
            paths.add(path)
            paths.add(bound.lstrip("/") if bound.startswith("/") else f"{path.rpartition('.')[0]}.{bound}")

    assert {p: _label(p) for p in paths} == {p: ui_label(p) for p in paths}


def test_rebinding_error_names_the_fields_like_the_ui() -> None:
    current = _current()
    moved = _with_network_proxy(current, "http://other.example.test:3128")
    with pytest.raises(SecretConfigError) as err:
        check_cross_bindings(HotSettings, moved, current, frozenset())
    assert str(err.value) == "「代理」改了: 已保存的凭据 (「Cookie」、「API Token」) 会发往新地址, 请确认后再保存"


def test_changed_site_address_asks_for_the_cookie_by_its_ui_label() -> None:
    current = HotSettings().model_dump(mode="json")
    current["scraping"]["site_config"] = {"javdb": {"cookie": "c=1", "base_url": "https://a.example"}}
    patch = {"scraping": {"site_config": {"javdb": {"base_url": "https://b.example", "cookie": SECRET_PLACEHOLDER}}}}
    with pytest.raises(SecretConfigError) as err:
        restore_secrets(HotSettings, patch, current)
    assert str(err.value) == "「自定义域名」改了, 请重新填写「Cookie」"
    assert err.value.path == ["scraping", "site_config", "javdb", "cookie"]
