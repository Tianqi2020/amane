"""GET/PATCH /api/config 的凭据处理: 响应不含原值, 占位不写回, 新值替换. 全部用自造假值."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
import structlog

from amane.config.secrets import SECRET_PLACEHOLDER
from tests.config.test_secrets import SECRETS, fake_hot

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient


def _seed(app: FastAPI) -> None:
    data = fake_hot().model_dump(mode="json", exclude_defaults=True)
    data.pop("plugins")  # 假插件未安装, 保存会被拒; 插件配置的脱敏见 tests/api/test_plugins.py
    app.state.runtime.config.update(data)


def _hot(app: FastAPI) -> Any:
    return app.state.runtime.config.hot


def _assert_no_secret(text: str) -> None:
    for name, value in SECRETS.items():
        assert value not in text, name


@pytest.mark.asyncio(loop_scope="function")
async def test_get_config_contains_no_secret_values(client: AsyncClient, app: FastAPI) -> None:
    _seed(app)
    resp = await client.get("config")
    assert resp.status_code == 200
    _assert_no_secret(resp.text)
    body = resp.json()
    assert body["llm"]["api_key"] == SECRET_PLACEHOLDER
    assert body["scraping"]["site_config"]["javdb"]["cookie"] == {"sid": SECRET_PLACEHOLDER}
    assert body["r18"]["dsn"] == "postgresql://admin:***@db:5432/r18"
    assert body["scraping"]["site_config"]["javbus"]["api_token"] is None  # 没设置的不显示成已设置
    # 非敏感字段不受影响
    assert body["media_server"]["url"] == "http://emby:8096"


@pytest.mark.asyncio(loop_scope="function")
async def test_patch_response_and_schema_contain_no_secret_values(client: AsyncClient, app: FastAPI) -> None:
    _seed(app)
    patched = await client.patch("config", json={"worker": {"concurrency": 3}})
    assert patched.status_code == 200
    _assert_no_secret(patched.text)
    schema = await client.get("config/schema")
    _assert_no_secret(schema.text)


@pytest.mark.asyncio(loop_scope="function")
async def test_patch_with_placeholders_keeps_original_values(client: AsyncClient, app: FastAPI) -> None:
    _seed(app)
    before = _hot(app).model_dump(mode="json")
    body = (await client.get("config")).json()
    # 前端把 GET 到的整段设置原样提交回去
    resp = await client.patch(
        "config",
        json={
            "llm": body["llm"],
            "media_server": body["media_server"],
            "r18": body["r18"],
            "discard": body["discard"],
            "network": body["network"],
            "scraping": {"site_config": body["scraping"]["site_config"]},
        },
    )
    assert resp.status_code == 200, resp.text
    _assert_no_secret(resp.text)
    assert _hot(app).model_dump(mode="json") == before
    # 落盘的配置里也没有占位
    toml = app.state.runtime.config.cold.config_path.read_text(encoding="utf-8")
    assert SECRET_PLACEHOLDER not in toml


@pytest.mark.asyncio(loop_scope="function")
async def test_patch_new_value_replaces_and_empty_clears(client: AsyncClient, app: FastAPI) -> None:
    _seed(app)
    resp = await client.patch(
        "config",
        json={
            "llm": {"api_key": "FAKE-NEW-LLM-KEY"},
            "media_server": {"api_key": ""},
            "scraping": {
                "site_config": {
                    "javdb": {
                        "base_url": "https://javdb.example.test",
                        "proxy": "http://***@h:1",
                        "cookie": {"sid": SECRET_PLACEHOLDER, "extra": "FAKE-NEW-COOKIE"},
                    }
                }
            },
            "r18": {"dsn": "postgresql://admin:***@db:5432/other"},
            "discard": {"password": "FAKE-NEW-RAR"},
            "_confirm_clear": ["media_server.api_key"],
        },
    )
    assert resp.status_code == 200, resp.text
    assert "FAKE-NEW" not in resp.text
    hot = _hot(app)
    assert hot.llm.api_key == "FAKE-NEW-LLM-KEY"
    assert not hot.media_server.api_key
    assert hot.scraping.site_config["javdb"].cookie == {"sid": SECRETS["cookie"], "extra": "FAKE-NEW-COOKIE"}
    assert hot.r18.dsn == f"postgresql://admin:{SECRETS['dsn']}@db:5432/other"
    assert hot.discard.password == "FAKE-NEW-RAR"
    assert {k.password for k in hot.discard.keys} >= {
        SECRETS["old"],
        SECRETS["rar"],
        "FAKE-NEW-RAR",
    }  # 改密码仍保留旧密码


@pytest.mark.asyncio(loop_scope="function")
async def test_patch_validation_error_does_not_echo_secret(client: AsyncClient, app: FastAPI) -> None:
    _seed(app)
    resp = await client.patch("config", json={"network": {"proxy": f"ftp://u:{SECRETS['proxy']}@h"}})
    assert resp.status_code == 422
    _assert_no_secret(resp.text)
    assert (await client.get("config")).json()["network"]["proxy"] == "socks5://***@127.0.0.1:1080"


@pytest.mark.asyncio(loop_scope="function")
async def test_site_cookie_import_still_stores_real_values(client: AsyncClient, app: FastAPI) -> None:
    _seed(app)
    resp = await client.post(
        "config/sites/javdb/cookies/import", json={"text": "a=FAKE-COOKIE-A-VALUE; b=FAKE-B-VALUE"}
    )
    assert resp.status_code == 200, resp.text
    assert _hot(app).scraping.site_config["javdb"].cookie == {"a": "FAKE-COOKIE-A-VALUE", "b": "FAKE-B-VALUE"}
    assert _hot(app).scraping.site_config["javdb"].proxy == f"http://u:{SECRETS['proxy']}@h:1"


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    "patch",
    [
        {"r18": {"dsn": "postgresql://admin:***@evil:5432/x"}},
        {"network": {"proxy": "socks5://***@evil:1080"}},
        {"llm": {"base_url": "https://evil.example.test/v1"}},
        {"agent": {"base_url": "https://evil.example.test/v1", "api_key": "__REDACTED__"}},
        {"nfo_import": {"base_url": "https://evil.example.test"}},
        {"media_server": {"url": "http://evil:8096"}},
        {
            "scraping": {
                "site_config": {"javdb": {"base_url": "https://evil.example.test", "cookie": {"sid": "__REDACTED__"}}}
            }
        },
    ],
)
async def test_patch_that_would_send_old_secret_to_a_new_address_is_rejected(
    client: AsyncClient, app: FastAPI, patch: dict[str, Any]
) -> None:
    _seed(app)
    before = _hot(app).model_dump(mode="json")
    resp = await client.patch("config", json=patch)
    assert resp.status_code == 422, resp.text
    _assert_no_secret(resp.text)
    assert _hot(app).model_dump(mode="json") == before


@pytest.mark.asyncio(loop_scope="function")
async def test_changing_address_with_a_fresh_key_is_accepted(client: AsyncClient, app: FastAPI) -> None:
    _seed(app)
    resp = await client.patch(
        "config", json={"llm": {"base_url": "https://new.example.test/v1", "api_key": "FAKE-FRESH"}}
    )
    assert resp.status_code == 200, resp.text
    assert _hot(app).llm.api_key == "FAKE-FRESH" and _hot(app).llm.base_url == "https://new.example.test/v1"


@pytest.mark.asyncio(loop_scope="function")
async def test_rejected_patch_does_not_log_or_echo_short_submitted_secret(
    client: AsyncClient, app: FastAPI, caplog: pytest.LogCaptureFixture
) -> None:
    _seed(app)
    # 校验失败的错误文本会带出提交的原值; 短密钥 (低于登记门槛) 也不能出现在响应和日志里
    resp = await client.patch("config", json={"network": {"proxy": "ftp://u:qz9@h"}})
    assert resp.status_code == 422
    assert "qz9" not in resp.text and "qz9" not in caplog.text
    resp = await client.patch("config", json={"media_server": {"api_key": "w7k", "url": "not a url \x00"}})
    assert "w7k" not in resp.text and "w7k" not in caplog.text


@pytest.mark.asyncio(loop_scope="function")
async def test_previous_passwords_cannot_be_set_through_patch(client: AsyncClient, app: FastAPI) -> None:
    _seed(app)
    resp = await client.patch(
        "config",
        json={"discard": {"previous_passwords": ["FAKE-INJECTED"], "keys": [{"id": "x", "password": "FAKE-INJECTED"}]}},
    )
    assert resp.status_code == 200, resp.text
    assert "FAKE-INJECTED" not in _hot(app).discard.known_passwords()


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("query", ["?host=evil.example.test", "?hostaddr=203.0.113.9"])
async def test_masked_dsn_with_host_parameter_is_rejected(client: AsyncClient, app: FastAPI, query: str) -> None:
    _seed(app)
    before = _hot(app).r18.dsn
    resp = await client.patch("config", json={"r18": {"dsn": f"postgresql://admin:***@db:5432/r18{query}"}})
    assert resp.status_code == 422
    _assert_no_secret(resp.text)
    assert _hot(app).r18.dsn == before


@pytest.mark.asyncio(loop_scope="function")
async def test_solver_url_change_needs_confirmation_when_credentials_would_follow(
    client: AsyncClient, app: FastAPI
) -> None:
    _seed(app)
    body = (await client.get("config")).json()
    network = body["network"]
    network["browser"]["solver_url"] = "http://solver2.example.test:8191"
    resp = await client.patch("config", json={"network": network})
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"][0]["field_path"] == "network.browser.solver_url"
    _assert_no_secret(resp.text)
    assert _hot(app).network.browser.solver_url != "http://solver2.example.test:8191"

    bad = await client.patch("config", json={"network": network, "_confirm_rebind": "yes"})
    assert bad.status_code == 422

    ok = await client.patch("config", json={"network": network, "_confirm_rebind": ["/network.browser.solver_url"]})
    assert ok.status_code == 200, ok.text
    _assert_no_secret(ok.text)
    hot = _hot(app)
    assert hot.network.browser.solver_url == "http://solver2.example.test:8191"
    assert hot.scraping.site_config["javdb"].cookie == {"sid": SECRETS["cookie"]}  # 确认后凭据照旧


@pytest.mark.asyncio(loop_scope="function")
async def test_fallback_masked_unannotated_url_round_trips(client: AsyncClient, app: FastAPI) -> None:
    app.state.runtime.config.update(
        {"actor_scraping": {"gfriends_repo": "https://u:FAKE-GH-PW-77@github.com/gfriends/gfriends"}}
    )
    body = (await client.get("config")).json()
    assert "FAKE-GH-PW-77" not in str(body)
    resp = await client.patch("config", json={"actor_scraping": body["actor_scraping"]})
    assert resp.status_code == 200, resp.text
    assert _hot(app).actor_scraping.gfriends_repo == "https://u:FAKE-GH-PW-77@github.com/gfriends/gfriends"


@pytest.mark.asyncio(loop_scope="function")
async def test_proxy_swap_over_saved_credentials_needs_confirmation(client: AsyncClient, app: FastAPI) -> None:
    _seed(app)
    resp = await client.patch("config", json={"network": {"proxy": "http://new.example.test:3128"}})
    assert resp.status_code == 422 and "network.proxy" in resp.text
    _assert_no_secret(resp.text)
    assert _hot(app).network.proxy == f"socks5://u:{SECRETS['proxy']}@127.0.0.1:1080"
    ok = await client.patch(
        "config", json={"network": {"proxy": "http://new.example.test:3128"}, "_confirm_rebind": ["/network.proxy"]}
    )
    assert ok.status_code == 200, ok.text
    assert _hot(app).network.proxy == "http://new.example.test:3128"

    site = {
        "base_url": "https://javdb.example.test",
        "proxy": "http://other.example.test:3128",
        "cookie": {"sid": SECRET_PLACEHOLDER},
    }
    patch = {"scraping": {"site_config": {"javdb": site}}}
    assert (await client.patch("config", json=patch)).status_code == 422
    confirmed = await client.patch("config", json={**patch, "_confirm_rebind": ["/scraping.site_config.javdb.proxy"]})
    assert confirmed.status_code == 200, confirmed.text
    assert _hot(app).scraping.site_config["javdb"].cookie == {"sid": SECRETS["cookie"]}


@pytest.mark.asyncio(loop_scope="function")
async def test_login_credentials_are_masked_and_placeholder_keeps_them(client: AsyncClient, app: FastAPI) -> None:
    """站点登录账号密码 (login_username / login_password) 同 cookie 一样: GET 遮蔽, 占位提交不覆盖原值."""
    user, password = "FAKE-LOGIN-USER", "FAKE-LOGIN-PASSWORD"
    site = _hot(app).scraping.site_config["javlibrary"]
    entry = {**site.model_dump(mode="json"), "login_username": user, "login_password": password}
    saved = await client.patch("config", json={"scraping": {"site_config": {"javlibrary": entry}}})
    assert saved.status_code == 200, saved.text
    assert user not in saved.text and password not in saved.text

    resp = await client.get("config")
    assert user not in resp.text and password not in resp.text
    shown = resp.json()["scraping"]["site_config"]["javlibrary"]
    assert shown["login_username"] == SECRET_PLACEHOLDER and shown["login_password"] == SECRET_PLACEHOLDER
    assert resp.json()["scraping"]["site_config"]["javdb"]["login_password"] is None  # 没设置的不显示成已设置

    again = await client.patch("config", json={"scraping": {"site_config": {"javlibrary": shown}}})
    assert again.status_code == 200
    kept = _hot(app).scraping.site_config["javlibrary"]
    assert (kept.login_username, kept.login_password) == (user, password)


def test_login_credentials_visible_only_for_sites_with_login_form() -> None:
    """x-visible-keys 是写死的列表: 必须与各站 profile.login_form 的声明一致."""
    from amane.config.manager import SiteConfig
    from amane.crawlers.registry import registry

    declared = {
        str(site) for site in registry.sites() if (cls := registry.get(site)) and cls.profile().login_form is not None
    }
    props = SiteConfig.model_json_schema()["properties"]
    for field in ("login_username", "login_password"):
        assert {str(v) for v in props[field]["x-visible-keys"]} == declared


@pytest.mark.asyncio(loop_scope="function")
async def test_config_update_log_has_the_changed_key_names_but_no_values(client: AsyncClient, app: FastAPI) -> None:
    """排查「谁改了什么」要靠键名: 只记真正变了的键 (与当前值在内存里比), 值 (含凭据) 不进日志."""
    _seed(app)
    flipped = not _hot(app).forum.enabled
    with structlog.testing.capture_logs() as logs:
        resp = await client.patch(
            "config",
            json={
                "forum": {"enabled": flipped},
                "llm": {"api_key": "FAKE-NEW-LLM-KEY", "base_url": _hot(app).llm.base_url},  # base_url 没变
                "media_server": {"api_key": SECRET_PLACEHOLDER},  # 占位: 没变
                "scraping": {"site_config": {"javdb": {"cookie": {"sid": "FAKE-NEW-COOKIE"}}}},
            },
        )
    assert resp.status_code == 200, resp.text
    requested = next(entry for entry in logs if entry["event"] == "config update requested")
    assert requested["keys"] == ["forum.enabled", "llm.api_key", "scraping.site_config.javdb"]
    assert requested["keys_basis"] == "changed"
    assert requested["client"] and requested["user_agent"].startswith("python-httpx")  # (fork) 谁发的保存
    assert "FAKE-NEW" not in str(logs)


def test_config_log_falls_back_to_the_submitted_keys_when_it_cannot_compare() -> None:
    from amane.api.routes.config import log_keys

    patch = {"forum": {"enabled": True}, "llm": {"api_key": "FAKE-NEW-LLM-KEY"}}
    assert log_keys(patch, None) == {"keys": ["forum.enabled", "llm.api_key"], "keys_basis": "submitted"}
    assert log_keys(patch, {"forum": {"enabled": True}, "llm": {"api_key": "old"}}) == {
        "keys": ["llm.api_key"],
        "keys_basis": "changed",
    }


def test_only_a_fully_masked_value_counts_as_unchanged() -> None:
    from amane.api.routes.config import changed_keys

    current = {"net": {"proxy": "http://a", "note": "x"}}
    assert changed_keys({"net": {"proxy": "***", "note": "a***b"}}, current) == [
        "net.note"
    ]  # 碰巧含 *** 的值照常算改了


@pytest.mark.asyncio(loop_scope="function")
async def test_clearing_saved_credentials_needs_confirmation(client: AsyncClient, app: FastAPI) -> None:
    """(fork) 把已保存的凭据 / 站点出口清空: 没确认回 409 (只带路径, 不带值), 设置不变; 带 ``_confirm_clear`` 才清."""
    _seed(app)
    patch = {"media_server": {"api_key": ""}, "scraping": {"site_config": {"javdb": {"cookie": {}}}}}
    with structlog.testing.capture_logs() as logs:
        refused = await client.patch("config", json=patch)
    assert refused.status_code == 409, refused.text
    warned = next(entry for entry in logs if entry["event"] == "config update needs clear confirmation")
    assert warned["client"] and warned["user_agent"].startswith("python-httpx")
    detail = refused.json()["detail"]
    assert detail["code"] == "confirm_clear"
    assert detail["paths"] == ["media_server.api_key", "scraping.site_config.javdb.cookie"]
    _assert_no_secret(refused.text)
    assert _hot(app).media_server.api_key == SECRETS["emby"]
    assert _hot(app).scraping.site_config["javdb"].cookie == {"sid": SECRETS["cookie"]}

    bad = await client.patch("config", json={**patch, "_confirm_clear": "yes"})
    assert bad.status_code == 422
    partly = await client.patch("config", json={**patch, "_confirm_clear": ["media_server.api_key"]})
    assert partly.status_code == 409 and partly.json()["detail"]["paths"] == ["scraping.site_config.javdb.cookie"]

    ok = await client.patch("config", json={**patch, "_confirm_clear": ["media_server", "scraping.site_config.javdb"]})
    assert ok.status_code == 200, ok.text
    assert not _hot(app).media_server.api_key
    assert _hot(app).scraping.site_config["javdb"].cookie == {}


@pytest.mark.asyncio(loop_scope="function")
async def test_rejected_dsn_says_which_field(client: AsyncClient, app: FastAPI) -> None:
    """(fork) 连接串改了地址却留着占位: 422 带字段路径, 设置页挂到那一栏下面."""
    await client.patch("config", json={"r18": {"dsn": "postgresql://u:p@127.0.0.1:1/x"}})
    resp = await client.patch("config", json={"r18": {"dsn": "postgresql://u:***@127.0.0.2:1/x"}})
    assert resp.status_code == 422
    [item] = resp.json()["detail"]
    assert item["field_path"] == "r18.dsn" and "真实密码" in item["message"]
