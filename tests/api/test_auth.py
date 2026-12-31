"""API token 鉴权测试 (信任模型见 docs/dev/config.md).

默认 conftest 关闭 token (AMANE_TOKEN=off); 本文件自建 app 开启 token.
"""

import os
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio
import tomli_w
from httpx2 import ASGITransport, AsyncClient
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from structlog.testing import capture_logs

from amane.api.app import create_app
from amane.api.middleware import API_TOKEN_COOKIE
from amane.api.routes import API_PREFIX
from amane.config.token import resolve_api_token, resolve_image_token
from amane.media import ResourceStore
from tests.api.conftest import hot_for_tests, ws_app
from tests.helpers import write_text
from tests.schema_template import copy_schema

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from fastapi import FastAPI

TOKEN = "test-token-value"
IMAGE_TOKEN = "test-image-token-value"


def make_token_app(tmp_path: Path, token_env: str | None, image_token_env: str | None = IMAGE_TOKEN) -> FastAPI:
    os.environ["AMANE_DATA_DIR"] = str(tmp_path / "data")
    os.environ["AMANE_SAFE_DIRS"] = str(tmp_path / "files")
    os.environ["AMANE_LOG_DIR"] = str(tmp_path / "logs")
    if token_env is None:
        # 空值覆盖 .env.dev 的 off, 走 auto 生成; pop 会让 dotenv 再次生效
        os.environ["AMANE_TOKEN"] = ""
    else:
        os.environ["AMANE_TOKEN"] = token_env
    # 与 token_env 相同: None 采用自动生成
    os.environ["AMANE_IMAGE_TOKEN"] = "" if image_token_env is None else image_token_env
    os.environ["AMANE_TRUSTED_ORIGINS"] = ""
    os.environ["AMANE_CORS_ORIGINS"] = ""
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    (tmp_path / "files").mkdir(parents=True, exist_ok=True)
    (tmp_path / "logs").mkdir(parents=True, exist_ok=True)
    copy_schema(tmp_path / "data" / "amane.db")
    write_text(
        tmp_path / "data" / "config.toml", tomli_w.dumps(hot_for_tests().model_dump(mode="json", exclude_none=True))
    )
    return create_app()


@pytest_asyncio.fixture
async def token_client(tmp_path: Path):
    app = make_token_app(tmp_path, TOKEN)
    ctx = app.router.lifespan_context(app)
    await ctx.__aenter__()
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url=f"http://test{API_PREFIX}/") as client:
            yield client, app
    finally:
        await ctx.__aexit__(None, None, None)


async def _derived_hash(app: FastAPI) -> str:
    """创建派生资源并返回 url hash, 供图片 token 测试使用."""

    async def producer(dest: Path) -> bool:
        dest.write_bytes(b"image-bytes")
        return True

    res = await app.state.runtime.resource_store.acquire_derived("https://s/crop.jpg", "crop", "box", producer)
    assert res is not None
    return ResourceStore.url_hash(res.url)


class TestTokenAuth:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_bearer_cookie_and_exemptions(self, token_client):
        client, _ = token_client
        assert (await client.get("libraries")).status_code == 401
        assert (await client.post("webhooks/clouddrive", json={"data": []})).status_code == 401
        assert (await client.get("libraries", headers={"Authorization": "Bearer wrong"})).status_code == 401
        assert (await client.get("system/release")).status_code == 401
        unauthorized = await client.get("libraries")
        assert unauthorized.status_code == 401
        assert "set-cookie" not in unauthorized.headers
        assert (await client.get("health")).status_code == 200
        assert (await client.get("libraries", headers={"Cookie": f"amane_token={TOKEN}"})).status_code == 200
        assert (await client.get("libraries", headers={"Cookie": "amane_token=wrong"})).status_code == 401

        ok = await client.get("libraries", headers={"Authorization": f"Bearer {TOKEN}"})
        assert ok.status_code == 200
        set_cookie = ok.headers.get("set-cookie", "")
        assert f"amane_token={TOKEN}" in set_cookie
        assert "HttpOnly" in set_cookie
        assert "SameSite=lax" in set_cookie
        assert "Path=/api" in set_cookie
        # header 认证落下 cookie 后, jar 里的后续裸请求通过
        assert (await client.get("libraries")).status_code == 200

    @pytest.mark.asyncio(loop_scope="function")
    async def test_llm_service_detect_requires_token(self, token_client):
        client, _ = token_client
        assert (await client.get("llm/service/detect")).status_code == 401
        assert (await client.get("llm/service/detect", headers={"Authorization": "Bearer wrong"})).status_code == 401
        ok = await client.get("llm/service/detect", headers={"Authorization": f"Bearer {TOKEN}"})
        assert ok.status_code == 200

    @pytest.mark.asyncio(loop_scope="function")
    async def test_image_token_scope(self, token_client):
        client, app = token_client
        h = await _derived_hash(app)
        bearer = {"Authorization": f"Bearer {IMAGE_TOKEN}"}

        # query 与 Bearer 两种传递方式; 图片 token 不下发 cookie
        for params, headers in (({"token": IMAGE_TOKEN}, None), (None, bearer)):
            ok = await client.get(f"resources/{h}", params=params, headers=headers)
            assert ok.status_code == 200
            assert "set-cookie" not in ok.headers

        # 端点范围与非法输入: 错误 / 空 / 非 ASCII 一律 401, 不因 token 比较抛错变成 500
        rejected: list[tuple[str, dict[str, str] | None, dict[str, str] | None]] = [
            ("libraries", {"token": IMAGE_TOKEN}, None),
            ("libraries", None, bearer),
            (f"resources/{h}", {"token": "wrong"}, None),
            (f"resources/{h}", {"token": ""}, None),
            (f"resources/{h}", {"token": "中文"}, None),
        ]
        for path, params, headers in rejected:
            assert (await client.get(path, params=params, headers=headers)).status_code == 401

    @pytest.mark.asyncio(loop_scope="function")
    async def test_image_token_off(self, tmp_path: Path):
        app = make_token_app(tmp_path, TOKEN, image_token_env="off")
        ctx = app.router.lifespan_context(app)
        await ctx.__aenter__()
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url=f"http://test{API_PREFIX}/") as client:
                assert app.state.runtime.image_token is None
                h = await _derived_hash(app)
                assert (await client.get(f"resources/{h}", params={"token": IMAGE_TOKEN})).status_code == 401
                # 主 token 不受影响
                assert (
                    await client.get(f"resources/{h}", headers={"Authorization": f"Bearer {TOKEN}"})
                ).status_code == 200
        finally:
            await ctx.__aexit__(None, None, None)

    def test_ws_token_enforced(self):
        """WS 校验用最小 app 测 (TestClient 与完整中间件链的 WS 交互有已知
        怪癖, 现有 test_ws.py 同法避开; 生产路径由 uvicorn 实测)."""
        with TestClient(ws_app(token="tok-123")) as client:
            # 无 cookie → 1008 拒绝
            with pytest.raises(WebSocketDisconnect) as exc_info, client.websocket_connect("ws"):
                pass
            assert exc_info.value.code == 1008
            # 正确 cookie → 建立 (握手即 HTTP, 同源自动携带)
            with client.websocket_connect("ws", headers={"Cookie": f"{API_TOKEN_COOKIE}=tok-123"}):
                pass

    def test_ws_token_off_passes(self):
        with TestClient(ws_app(token=None)) as client, client.websocket_connect("ws"):
            pass

    @pytest.mark.asyncio(loop_scope="function")
    async def test_off_mode_disables_auth(self, tmp_path: Path):
        app = make_token_app(tmp_path, "off")
        ctx = app.router.lifespan_context(app)
        await ctx.__aenter__()
        try:
            # 校验关闭时资源端点免鉴权, 不生成图片 token
            assert app.state.runtime.image_token is None
            async with AsyncClient(transport=ASGITransport(app=app), base_url=f"http://test{API_PREFIX}/") as client:
                resp = await client.get("libraries")
                assert resp.status_code == 200
        finally:
            await ctx.__aexit__(None, None, None)

    @pytest.mark.parametrize("content", ["", " \n"])
    @pytest.mark.parametrize(("resolve", "name"), [(resolve_api_token, "token"), (resolve_image_token, "image_token")])
    def test_empty_token_file_keeps_auth_on(
        self, tmp_path: Path, resolve: Callable[[str | None, Path], str | None], name: str, content: str
    ) -> None:
        """(fork) 空 token 文件不关鉴权: 重新生成并记警告; ``off`` 仍然关闭."""
        path = tmp_path / name
        path.write_text(content, encoding="utf-8")
        assert resolve("off", tmp_path) is None
        with capture_logs() as logs:
            token = resolve(None, tmp_path)
        assert token
        assert path.read_text(encoding="utf-8") == token
        assert [(log["event"], log["log_level"]) for log in logs] == [("empty token file, regenerating", "warning")]
        assert token not in repr(logs)
        assert resolve(None, tmp_path) == token

    def test_env_token_leaves_empty_file_alone(self, tmp_path: Path) -> None:
        """(fork) 设了环境变量时用它, 不读也不改空文件."""
        path = tmp_path / "token"
        path.write_text("", encoding="utf-8")
        assert resolve_api_token(TOKEN, tmp_path) == TOKEN
        assert path.read_text(encoding="utf-8") == ""

    def test_unwritable_token_file_says_why(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """(fork) 空文件写不回时仍然不放开鉴权, 错误里写明原因."""
        (tmp_path / "token").write_text("", encoding="utf-8")

        def deny(*_: object, **__: object) -> int:
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr("pathlib.Path.write_text", deny)
        with pytest.raises(RuntimeError, match=r"无法写入 token 文件.*AMANE_TOKEN"):
            resolve_api_token(None, tmp_path)

    @pytest.mark.asyncio(loop_scope="function")
    async def test_auto_mode_persists_token(self, tmp_path: Path):
        app = make_token_app(tmp_path, None, image_token_env=None)
        token = resolve_api_token(None, tmp_path / "data")
        image_token = resolve_image_token(None, tmp_path / "data")
        assert token is not None
        assert image_token is not None
        assert (tmp_path / "data" / "token").is_file()
        assert (tmp_path / "data" / "image_token").is_file()
        # 再次解析 (模拟重启) 返回同一 token
        assert resolve_api_token(None, tmp_path / "data") == token
        assert resolve_image_token(None, tmp_path / "data") == image_token
        ctx = app.router.lifespan_context(app)
        await ctx.__aenter__()
        try:
            assert app.state.runtime.image_token == image_token
            async with AsyncClient(transport=ASGITransport(app=app), base_url=f"http://test{API_PREFIX}/") as client:
                resp = await client.get("libraries", headers={"Authorization": f"Bearer {token}"})
                assert resp.status_code == 200
                # 模拟新会话 (无 cookie jar): 裸请求仍须 401
                client.cookies.clear()
                resp = await client.get("libraries")
                assert resp.status_code == 401
        finally:
            await ctx.__aexit__(None, None, None)
