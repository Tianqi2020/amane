"""GET/PATCH /api/config 的凭据处理: 响应不含原值, 占位不写回, 新值替换. 全部用自造假值."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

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
    assert body["agent"]["api_key"] is None  # 没设置的不显示成已设置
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
            "scraping": {"site_config": {"javdb": {"cookie": {"sid": SECRET_PLACEHOLDER, "extra": "FAKE-NEW-COOKIE"}}}},
            "r18": {"dsn": "postgresql://admin:***@db2:5432/r18"},
            "discard": {"password": "FAKE-NEW-RAR"},
        },
    )
    assert resp.status_code == 200, resp.text
    assert "FAKE-NEW" not in resp.text
    hot = _hot(app)
    assert hot.llm.api_key == "FAKE-NEW-LLM-KEY"
    assert not hot.media_server.api_key
    assert hot.scraping.site_config["javdb"].cookie == {"sid": SECRETS["cookie"], "extra": "FAKE-NEW-COOKIE"}
    assert hot.r18.dsn == f"postgresql://admin:{SECRETS['dsn']}@db2:5432/r18"
    assert hot.discard.password == "FAKE-NEW-RAR"
    assert hot.discard.previous_passwords == [SECRETS["old"], SECRETS["rar"]]  # 改密码仍保留旧密码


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
