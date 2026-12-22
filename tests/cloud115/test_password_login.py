"""账号密码登录 115: 公钥解析与密码加密、短信验证码、登录失效后自动重新登录. 应答全是假的, 不连 115."""

from __future__ import annotations

import base64
import hashlib
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest

from amane.cloud115 import password_login as module
from amane.cloud115 import web_api
from amane.cloud115.api import (
    Cloud115Error,
    Cloud115LoginApp,
    LoginLost,
    Rejected,
    Session,
    Throttled,
    TwoStepNeeded,
    Unreachable,
)
from amane.cloud115.session_store import DEVICE_FILE, device_id, load_session
from amane.cloud115.web_api import check
from amane.config.manager import Cloud115Config
from amane.handlers.cloud115 import build_web_api

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

# 只用于测试的 1024 位密钥: 公钥 (PEM) 与私钥指数.
PUBLIC_PEM = """-----BEGIN PUBLIC KEY-----
MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDRY51j0UPRHf0wAmDDMfv46osk
mohtsQii2TuQufWhXu8ZAuMFfAobBLVtIWgtUsth2eax5Q7bQyF+vuakW2Ck5DRV
FgT9jB+YiYGCIDdICNkNZrceq7CZd7BaDCT6lM8dRRsJsay4Wz2RVGHFza0YQM7y
7E17f1k3jemzapx7YwIDAQAB
-----END PUBLIC KEY-----
"""
PRIVATE_EXPONENT = int(
    "2151346df9924ce7f4ad7af3629bc57829f9d1ed34e01f573c724c640ef2e2a6746d0a648d2edb7cc9170532579d3e9b560a9206a467e4c3"
    "9dc4c92371eb8848eab509def52795d8211780d277afa281973f44a3895ebfafdb98a173464021798d831be76db7a4e1890fca9a79830b29"
    "04c433c25fd6e534bedcad4f17c93081",
    16,
)
CONFIG = Cloud115Config(login_username="tester", login_password="pass-word")
OLD = Session(
    cookies={"UID": "9_I1_old"},
    user_id="9",
    user_name="u",
    app=Cloud115LoginApp.TV,
    logged_in_at=datetime(2026, 1, 1, tzinfo=UTC),
)
LOGGED_IN = {"state": 1, "data": {"user_id": 9, "user_name": "u", "cookie": {"UID": "9_I1_new", "CID": "c"}}}
TWO_STEP = {"state": 0, "errno": 40101010, "error": "已开启两步验证登录！", "data": {"user_id": 9}}

type Sent = list[tuple[str, dict[str, Any]]]


@pytest.fixture
def replies(monkeypatch: pytest.MonkeyPatch) -> Callable[[dict[str, Any]], Sent]:
    """按地址结尾给应答 (应答照常经 ``check`` 判定); 返回发出的请求."""

    def install(by_suffix: dict[str, Any]) -> Sent:
        sent: Sent = []

        async def fake(http: object, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
            sent.append((url, {**(kwargs.get("data") or {}), **(kwargs.get("headers") or {})}))
            reply = next(value for suffix, value in by_suffix.items() if url.endswith(suffix))
            return check(reply.pop(0) if isinstance(reply, list) else reply)

        monkeypatch.setattr(module, "request_json", fake)
        monkeypatch.setattr(web_api, "request_json", fake)
        return sent

    return install


def _key_reply(pem: str = PUBLIC_PEM) -> dict[str, Any]:
    return {"state": 1, "data": {"key": base64.b64encode(pem.encode()).decode()}}


def _decrypt(passwd: str) -> str:
    modulus, _ = module.parse_public_key(PUBLIC_PEM)
    block = pow(int.from_bytes(base64.b64decode(passwd)), PRIVATE_EXPONENT, modulus).to_bytes(128)
    assert block[:2] == b"\x00\x02" and 0 not in block[2:10]
    return block[block.index(0, 2) + 1 :].decode()


def test_password_is_encrypted_the_way_115_expects() -> None:
    key = module.parse_public_key(PUBLIC_PEM)
    first, second = (module.encrypt_password("pass-word", key, now=1700000000) for _ in range(2))
    assert first != second
    assert _decrypt(first) == _decrypt(second) == f"{hashlib.sha1(b'pass-word').hexdigest()}_1700000000"
    with pytest.raises(ValueError, match="比密钥长"):
        module.rsa_encrypt(b"x" * 118, key)


@pytest.mark.parametrize(
    "pem",
    ["", "not base64!", "MIGf", base64.b64encode(b"\x30\x03\x02\x01\x01").decode(), PUBLIC_PEM.replace("MIGf", "MIGe")],
)
def test_malformed_public_key_is_reported(pem: str) -> None:
    with pytest.raises(Unreachable, match="公钥认不出"):
        module.parse_public_key(pem)


@pytest.mark.parametrize(
    ("code", "kind"),
    [(40101004, Throttled), (40101009, Rejected), (40101010, TwoStepNeeded), (40101032, LoginLost)],
)
def test_login_error_codes(code: int, kind: type[Cloud115Error]) -> None:
    with pytest.raises(kind, match=str(code)):
        check({"state": 0, "errno": code, "error": "x", "data": []})


@pytest.mark.asyncio(loop_scope="function")
async def test_password_login_uses_settings(replies: Callable[[dict[str, Any]], Sent], tmp_path: Path) -> None:
    sent = replies({"getKey": _key_reply(), "login/login": LOGGED_IN})
    cfg = CONFIG.model_copy(update={"login_app": Cloud115LoginApp.WECHAT_MINI})
    session = await module.password_login(cfg, tmp_path)
    assert (session.user_id, session.app, session.cookies["UID"]) == ("9", Cloud115LoginApp.WECHAT_MINI, "9_I1_new")
    url, data = sent[-1]
    assert "/wechatmini/" in url and data["account"] == "tester"
    assert _decrypt(data["passwd"]).startswith(hashlib.sha1(b"pass-word").hexdigest())
    assert data["device_id"] == device_id(tmp_path) and len(data["device_id"]) == 40
    assert load_session(tmp_path) is None

    for missing in ({"login_username": None}, {"login_password": ""}):
        with pytest.raises(ValueError, match="没填"):
            await module.password_login(CONFIG.model_copy(update=missing), tmp_path)


@pytest.mark.asyncio(loop_scope="function")
async def test_two_step_login_by_sms(replies: Callable[[dict[str, Any]], Sent], tmp_path: Path) -> None:
    sent = replies({"getKey": _key_reply(), "login/login": TWO_STEP, "sms/login": {"state": 1}, "login/vip": LOGGED_IN})
    with pytest.raises(TwoStepNeeded) as caught:
        await module.password_login(CONFIG, tmp_path)
    assert caught.value.user_id == "9"
    await module.send_sms(CONFIG, "9")
    assert sent[-1][1]["user_id"] == "9"
    session = await module.sms_login(CONFIG, tmp_path, "123456")
    assert session.cookies["UID"] == "9_I1_new"
    # 登录位在每一步的地址里: 用默认的网页端会把 115浏览器 挤下线.
    assert all("/app/1.0/tv/" in url for url, _ in sent if not url.endswith("getKey"))


@pytest.mark.parametrize(
    "body",
    [{"state": 1}, {"state": 1, "data": {}}, {"state": 1, "data": {"cookie": {"CID": "c"}}}],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_login_reply_without_cookie_is_an_error(
    replies: Callable[[dict[str, Any]], Sent], tmp_path: Path, body: dict[str, Any]
) -> None:
    replies({"getKey": _key_reply(), "login/login": body})
    with pytest.raises(Unreachable):
        await module.password_login(CONFIG, tmp_path)


def test_device_id_is_stable_and_replaces_damage(tmp_path: Path) -> None:
    first = device_id(tmp_path)
    assert device_id(tmp_path) == first
    (tmp_path / DEVICE_FILE).write_text("broken", encoding="ascii")
    assert device_id(tmp_path) not in ("broken", first)


@pytest.mark.asyncio(loop_scope="function")
async def test_expired_login_is_renewed_once(replies: Callable[[dict[str, Any]], Sent], tmp_path: Path) -> None:
    expired = {"state": False, "errno": 990001, "error": "登录超时"}
    page = {"state": True, "data": [], "count": 0}
    cfg = CONFIG.model_copy(update={"request_gap_min_s": 0.0, "request_gap_max_s": 0.0})

    sent = replies({"/files": [expired, page, expired], "getKey": _key_reply(), "login/login": LOGGED_IN})
    api = build_web_api(OLD, cfg, tmp_path)
    try:
        assert (await api.list_page("0", 0, 10)).total == 0
        listed = [data["cookie"] for url, data in sent if url.endswith("/files")]
        assert listed == ["UID=9_I1_old", "UID=9_I1_new; CID=c"]
        saved = load_session(tmp_path)
        assert saved is not None and saved.cookies["UID"] == "9_I1_new"
        with pytest.raises(LoginLost):  # 同一次任务里只重新登录一次
            await api.list_page("0", 0, 10)
    finally:
        await api.close()


@pytest.mark.parametrize(
    ("changes", "login_reply", "kind", "reason"),
    [
        ({}, TWO_STEP, LoginLost, "短信验证码"),
        ({}, {"state": 0, "errno": 40101009, "error": "用户名或密码错误"}, LoginLost, "用户名或密码错误"),
        ({}, {"state": 1, "data": {"cookie": {"UID": "8_I1_x"}}}, LoginLost, "不是同一个"),
        ({"login_password": None}, LOGGED_IN, LoginLost, "登录超时"),
        ({}, {"state": 0, "errno": 40101004, "error": "IP登录异常"}, Throttled, "IP登录异常"),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_expired_login_that_cannot_be_renewed(
    replies: Callable[[dict[str, Any]], Sent],
    tmp_path: Path,
    changes: dict[str, Any],
    login_reply: dict[str, Any],
    kind: type[Cloud115Error],
    reason: str,
) -> None:
    replies(
        {
            "/files": {"state": False, "errno": 990001, "error": "登录超时"},
            "getKey": _key_reply(),
            "login/login": login_reply,
        }
    )
    api = build_web_api(OLD, CONFIG.model_copy(update=changes), tmp_path)
    try:
        with pytest.raises(kind, match=reason):
            await api.list_page("0", 0, 10)
    finally:
        await api.close()
    assert load_session(tmp_path) is None
