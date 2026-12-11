"""设置里的凭据: 标注完整性、脱敏与「占位认回」的单元测试. 全部用自造假值."""

from __future__ import annotations

from typing import Any

import pytest

from amane.config import HotSettings
from amane.config.secrets import (
    SECRET_PLACEHOLDER,
    iter_secret_paths,
    redact_by_key,
    redact_secrets,
    restore_by_key,
    restore_secrets,
    schema_secret_kind,
)
from amane.secret_scrub import is_secret_key

# 名字像凭据却不是: 无需标注 (写明原因, 新增条目要有理由).
NOT_CREDENTIALS: frozenset[str] = frozenset(
    {
        "cookie_expires",  # 数值: 过期时间
    }
)
_URL_SUFFIXES = ("url", "proxy", "dsn", "uri", "endpoint", "host")


def _resolve(schema: dict[str, Any], node: dict[str, Any]) -> dict[str, Any]:
    while "$ref" in node:
        node = schema["$defs"][node["$ref"].split("/")[-1]]
    return node


def _is_text(schema: dict[str, Any], node: dict[str, Any]) -> bool:
    node = _resolve(schema, node)
    if "anyOf" in node:
        return any(_is_text(schema, x) for x in node["anyOf"] if x.get("type") != "null")
    kind = node.get("type")
    if kind == "string":
        return "enum" not in node
    if kind == "array":
        return _is_text(schema, node.get("items", {}))
    if kind == "object" and isinstance(node.get("additionalProperties"), dict):
        return _is_text(schema, node["additionalProperties"])
    return False


def _marked(schema: dict[str, Any], node: dict[str, Any]) -> bool:
    """节点自身, 或其 anyOf 成员 / 数组元素 / 字典值上有 ``x-secret``."""
    if schema_secret_kind(node):
        return True
    resolved = _resolve(schema, node)
    if schema_secret_kind(resolved):
        return True
    children = [*resolved.get("anyOf", []), resolved.get("items"), resolved.get("additionalProperties")]
    return any(isinstance(c, dict) and _marked(schema, c) for c in children)


def _unmarked_credentials() -> list[str]:
    schema = HotSettings.model_json_schema()
    out: list[str] = []

    def visit(node: dict[str, Any], path: list[str]) -> None:
        resolved = _resolve(schema, node)
        for name, prop in resolved.get("properties", {}).items():
            here = [*path, name]
            looks = is_secret_key(name) or name.endswith(_URL_SUFFIXES)
            if looks and name not in NOT_CREDENTIALS and _is_text(schema, prop) and not _marked(schema, prop):
                out.append(".".join(here))
            visit(prop, here)
            for member in _resolve(schema, prop).get("anyOf", []):
                visit(member, here)
        extra = resolved.get("additionalProperties")
        if isinstance(extra, dict):
            visit(extra, [*path, "*"])
        if "items" in resolved and isinstance(resolved["items"], dict):
            visit(resolved["items"], [*path, "[]"])

    visit(schema, [])
    return out


def test_every_credential_like_field_is_annotated() -> None:
    """新加的字段只要名字像凭据 / 地址 (key / token / password / cookie / dsn / proxy / url ...) 就必须标 ``x-secret``."""
    assert _unmarked_credentials() == [], "这些设置字段像凭据却没标 x-secret (见 config/secrets.py)"


def test_known_secret_fields_are_annotated() -> None:
    paths = dict(iter_secret_paths(HotSettings))
    for path in (
        "scraping.site_config.*.cookie.*",
        "scraping.site_config.*.api_token",
        "media_server.api_key",
        "nfo_import.api_key",
        "agent.api_key",
        "llm.api_key",
        "r18.read_password",
        "discard.password",
        "discard.previous_passwords[]",
    ):
        assert paths.get(path) is True, path
    assert paths["r18.dsn"] == "dsn"
    assert paths["network.proxy"] == "url"
    assert paths["llm.local_service.env"] == "by-key"
    assert paths["plugins.*.config"] == "by-key"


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
}


def fake_hot() -> HotSettings:
    return HotSettings.model_validate(
        {
            "scraping": {
                "site_config": {
                    "javdb": {"cookie": {"sid": SECRETS["cookie"]}, "proxy": f"http://u:{SECRETS['proxy']}@h:1"},
                    "theporndb": {"api_token": SECRETS["token"]},
                }
            },
            "media_server": {"url": "http://emby:8096", "api_key": SECRETS["emby"]},
            "llm": {
                "api_key": SECRETS["llm"],
                "local_service": {"env": {"OLLAMA_MODELS": "D:/m", "API_KEY": SECRETS["env"]}},
            },
            "r18": {"dsn": f"postgresql://admin:{SECRETS['dsn']}@db:5432/r18", "read_password": SECRETS["read"]},
            "discard": {"password": SECRETS["rar"], "previous_passwords": [SECRETS["old"]]},
            "network": {"proxy": f"socks5://u:{SECRETS['proxy']}@127.0.0.1:1080"},
            "plugins": {"p": {"config": {"api_key": SECRETS["plugin"], "region": "us"}}},
        }
    )


def test_redact_hides_every_secret_and_keeps_the_rest() -> None:
    hot = fake_hot()
    out = redact_secrets(HotSettings, hot.model_dump(mode="json"))
    text = repr(out)
    for value in SECRETS.values():
        assert value not in text
    assert out["scraping"]["site_config"]["javdb"]["cookie"] == {"sid": SECRET_PLACEHOLDER}
    assert out["scraping"]["site_config"]["theporndb"]["api_token"] == SECRET_PLACEHOLDER
    assert out["media_server"]["api_key"] == SECRET_PLACEHOLDER
    assert out["media_server"]["url"] == "http://emby:8096"
    assert out["r18"]["dsn"] == "postgresql://admin:***@db:5432/r18"
    assert out["r18"]["read_password"] == SECRET_PLACEHOLDER
    assert out["discard"]["previous_passwords"] == [SECRET_PLACEHOLDER]
    assert out["network"]["proxy"] == "socks5://***@127.0.0.1:1080"
    assert out["llm"]["local_service"]["env"] == {"OLLAMA_MODELS": "D:/m", "API_KEY": SECRET_PLACEHOLDER}
    assert out["plugins"]["p"]["config"] == {"api_key": SECRET_PLACEHOLDER, "region": "us"}
    # 未设置的保持空, 不会被说成「已设置」
    assert out["agent"]["api_key"] is None
    assert out["nfo_import"]["api_key"] is None
    assert out["scraping"]["site_config"]["javbus"]["cookie"] == {}


def test_redacted_dump_round_trips_to_identical_settings() -> None:
    """GET 出来的内容原样 PATCH 回去 (前端没动任何东西) 不改变配置."""
    hot = fake_hot()
    current = hot.model_dump(mode="json")
    redacted = redact_secrets(HotSettings, current)
    restored = restore_secrets(HotSettings, redacted, current)
    assert restored == current


def test_restore_new_value_replaces_and_clear_is_explicit() -> None:
    current = fake_hot().model_dump(mode="json")
    patch = {
        "llm": {"api_key": "FAKE-NEW-KEY"},
        "media_server": {"api_key": ""},
        "discard": {"password": SECRET_PLACEHOLDER},
        "scraping": {
            "site_config": {"javdb": {"cookie": {"sid": SECRET_PLACEHOLDER, "new": "FAKE-NEW-COOKIE"}}},
        },
        "r18": {"dsn": "postgresql://admin:***@other:5432/r18"},
    }
    out = restore_secrets(HotSettings, patch, current)
    assert out["llm"]["api_key"] == "FAKE-NEW-KEY"
    assert out["media_server"]["api_key"] == ""
    assert out["discard"]["password"] == SECRETS["rar"]
    assert out["scraping"]["site_config"]["javdb"]["cookie"] == {"sid": SECRETS["cookie"], "new": "FAKE-NEW-COOKIE"}
    assert out["r18"]["dsn"] == f"postgresql://admin:{SECRETS['dsn']}@other:5432/r18"
    assert patch["discard"]["password"] == SECRET_PLACEHOLDER  # 不改动传入的补丁


def test_placeholder_without_original_is_dropped_not_written() -> None:
    current = HotSettings().model_dump(mode="json")
    out = restore_secrets(
        HotSettings,
        {
            "agent": {"api_key": SECRET_PLACEHOLDER},
            "scraping": {"site_config": {"javdb": {"cookie": {"a": SECRET_PLACEHOLDER}}}},
        },
        current,
    )
    assert "api_key" not in out["agent"]
    assert out["scraping"]["site_config"]["javdb"]["cookie"] == {}


def test_by_key_helpers() -> None:
    value = {"api_key": "FAKE-X-KEY", "nested": {"token": "FAKE-Y-TOKEN", "n": 1}, "url": "http://u:FAKE-Z-PW@h/"}
    red = redact_by_key(value)
    assert "FAKE" not in repr(red) and red["nested"]["n"] == 1
    assert restore_by_key(red, value) == value
    assert restore_by_key({**red, "api_key": "FAKE-NEW"}, value)["api_key"] == "FAKE-NEW"


@pytest.mark.parametrize("bad", [None, 5, ["x"]])
def test_non_string_values_pass_through(bad: object) -> None:
    out = restore_secrets(HotSettings, {"llm": {"api_key": bad}}, HotSettings().model_dump(mode="json"))
    assert out["llm"]["api_key"] == bad
