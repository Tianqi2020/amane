"""(fork) 远程应答的 JSON 不经 orjson (GHSA-8w9h-qcf8-jg86), 出错类型与原来一致."""

import ast
import json
from pathlib import Path
from typing import Any

import pytest
from curl_cffi.requests import Headers, Response
from curl_cffi.requests import models as curl_models

from amane.net import remote_json
from amane.net.errors import RequestError
from amane.net.http import RateLimiters, WebClient

URL = "https://api.example.invalid/x"


@pytest.fixture(autouse=True)
def _no_orjson(monkeypatch: pytest.MonkeyPatch) -> None:
    """curl_cffi 导入时就绑定了解析函数, 打桩要打它那一份; 装了 orjson 时连本体一起打."""

    def refuse(*_: object, **__: object) -> Any:
        raise AssertionError("orjson must not parse remote JSON")

    monkeypatch.setattr(curl_models, "loads", refuse)
    try:
        import orjson
    except ImportError:
        return
    monkeypatch.setattr(orjson, "loads", refuse)


def _response(body: bytes, content_type: str = "application/json") -> Response:
    response = Response()
    response.content = body
    response.status_code = 200
    response.headers = Headers({"Content-Type": content_type})
    return response


def _client(monkeypatch: pytest.MonkeyPatch, body: bytes) -> WebClient:
    client = WebClient(limiters=RateLimiters(default_rate=1000), max_retries=0)

    async def request(*_: object, **__: object) -> Response:
        return _response(body)

    monkeypatch.setattr(client, "request", request)
    return client


def test_stub_catches_curl_cffi_json() -> None:
    with pytest.raises(AssertionError):
        _response(b"{}").json()


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("method", ["get_json", "post_json"])
async def test_web_client_parses_without_orjson(monkeypatch: pytest.MonkeyPatch, method: str) -> None:
    client = _client(monkeypatch, '{"title": "題名", "emoji": "\\ud83d\\ude00", "n": 1.5}'.encode())
    assert await getattr(client, method)(URL) == {"title": "題名", "emoji": "\U0001f600", "n": 1.5}


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("method", ["get_json", "post_json"])
@pytest.mark.parametrize("body", [b"", b"<html>blocked</html>", b'{"a": "\xff"}'])
async def test_web_client_keeps_error_type(monkeypatch: pytest.MonkeyPatch, method: str, body: bytes) -> None:
    client = _client(monkeypatch, body)
    with pytest.raises(RequestError, match="JSON parse error") as caught:
        await getattr(client, method)(URL)
    assert isinstance(caught.value.__cause__, json.JSONDecodeError)


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16", "utf-32"])
def test_unicode_encodings(encoding: str) -> None:
    assert remote_json.response_json(_response('{"a": "あ"}'.encode(encoding))) == {"a": "あ"}


def test_declared_legacy_charset() -> None:
    body = '{"a": "あ"}'.encode("euc-jp")
    response = _response(body, "application/json; charset=EUC-JP")
    assert remote_json.response_json(response) == {"a": "あ"}


def test_native_encodings_match_curl_cffi() -> None:
    assert remote_json._NATIVE_ENCODINGS == curl_models.JSON_NATIVE_ENCODINGS


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"   ",
        b"not json",
        b"[1,]",
        b'{"a": "\xff"}',
        b'"\xed\xa0\x80"',
        b"NaN",
        b'{"a": -Infinity}',
        b'{"a": "\\ud800"}',
        b'{"\\udc00": 1}',
        b"1" * 10_000,
    ],
)
def test_rejects_as_decode_error(body: bytes) -> None:
    with pytest.raises(json.JSONDecodeError):
        remote_json.loads(body)


def test_too_deep_nesting_is_a_decode_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """几层算过深随平台的栈大小变, 这里直接让标准库报 ``RecursionError``."""

    def too_deep(*_: object, **__: object) -> Any:
        raise RecursionError("maximum recursion depth exceeded")

    with monkeypatch.context() as patch:
        patch.setattr(remote_json.json, "loads", too_deep)
        with pytest.raises(json.JSONDecodeError):
            remote_json.loads(b"[]")


def test_no_new_curl_cffi_json_calls() -> None:
    """无参 ``.json()`` 只许出现在应答本来就用标准库解析的文件里 (httpx2、115 的 ``RawReply``、回放应答).

    合并上游后这里失败: 新增处若是 curl_cffi 的应答, 改用 ``response_json``; 否则登记进下面的集合.
    """
    stdlib_parsed = {
        "cloud115/cloud_download/api.py",
        "cloud115/transfer/api.py",
        "dependencies/items/ollama.py",
        "llm/local_service.py",
        "media_server.py",
        "net/backends.py",
        "observability/replay.py",
        "release.py",
        "sr/gpu_guard.py",
    }
    root = Path(remote_json.__file__).parent.parent
    found = {
        path.relative_to(root).as_posix()
        for path in root.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_bytes()))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "json"
        and not node.args
    }
    assert found == stdlib_parsed
