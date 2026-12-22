"""账号密码登录 115: 取公钥、加密密码、登录; 115 要求时再走短信验证码. 接口按 p115client (MIT) 的文档整理.

账号密码只取自设置 (``cloud115.login_username`` / ``login_password``), 不写日志. 登录位与扫码登录相同.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import secrets
import time
from typing import TYPE_CHECKING, Any

import structlog

from .api import LoginLost, Rejected, TwoStepNeeded, Unreachable
from .session_store import device_id, save_session
from .web_api import QR_API, new_http, request_json, session_from_login

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

    from curl_cffi.requests import AsyncSession

    from ..config.manager import Cloud115Config
    from .api import Session

logger = structlog.get_logger()

_COOKIE_NAMES = ("UID", "CID", "SEID", "KID")


def has_credentials(cfg: Cloud115Config) -> bool:
    return bool(cfg.login_username and cfg.login_password)


# --- 密码加密 ---


def _tlv(data: bytes, offset: int) -> tuple[bytes, int]:
    """读一个 DER 项: 返回 ``(内容, 下一项的位置)``."""
    length = data[offset + 1]
    start = offset + 2
    if length & 0x80:
        size = length & 0x7F
        length = int.from_bytes(data[start : start + size])
        start += size
    end = start + length
    if end > len(data):
        raise ValueError("DER 数据不完整")
    return data[start:end], end


def parse_public_key(pem: str) -> tuple[int, int]:
    """PEM 公钥 (SubjectPublicKeyInfo) 里的 ``(n, e)``."""
    text = "".join(line.strip() for line in pem.splitlines() if not line.startswith("-----"))
    try:
        info, _ = _tlv(base64.b64decode(text, validate=True), 0)
        _, offset = _tlv(info, 0)
        bits, _ = _tlv(info, offset)
        key, _ = _tlv(bits[1:], 0)
        n, offset = _tlv(key, 0)
        e, _ = _tlv(key, offset)
    except (ValueError, IndexError) as exc:
        raise Unreachable("115 返回的公钥认不出") from exc
    modulus, exponent = int.from_bytes(n), int.from_bytes(e)
    if modulus.bit_length() < 512 or exponent < 3:
        raise Unreachable("115 返回的公钥认不出")
    return modulus, exponent


def rsa_encrypt(message: bytes, key: tuple[int, int]) -> bytes:
    """RSA PKCS#1 v1.5 加密 (115 登录接口要求的填充)."""
    modulus, exponent = key
    size = (modulus.bit_length() + 7) // 8
    if len(message) > size - 11:
        raise ValueError("内容比密钥长")
    padding = bytes(secrets.randbelow(255) + 1 for _ in range(size - 3 - len(message)))
    block = int.from_bytes(b"\x00\x02" + padding + b"\x00" + message)
    return pow(block, exponent, modulus).to_bytes(size)


def encrypt_password(password: str, key: tuple[int, int], *, now: int) -> str:
    """115 约定的密文: ``sha1(密码)_时间戳`` 加密后转 Base64."""
    text = f"{hashlib.sha1(password.encode('utf-8'), usedforsecurity=False).hexdigest()}_{now}"
    return base64.b64encode(rsa_encrypt(text.encode("ascii"), key)).decode("ascii")


# --- 登录 ---


def _login_url(cfg: Cloud115Config, path: str) -> str:
    return f"{QR_API}/app/1.0/{cfg.login_app.value}/1.0/{path}"


async def _public_key(http: AsyncSession[Any]) -> tuple[int, int]:
    body = await request_json(http, "GET", f"{QR_API}/app/1.0/web/1.0/login/getKey")
    data = body.get("data")
    encoded = data.get("key") if isinstance(data, dict) else None
    if not isinstance(encoded, str):
        raise Unreachable("115 没有返回公钥")
    try:
        pem = base64.b64decode(encoded, validate=True).decode("ascii")
    except (binascii.Error, UnicodeDecodeError) as exc:
        raise Unreachable("115 返回的公钥认不出") from exc
    return parse_public_key(pem)


def _response_cookies(http: AsyncSession[Any]) -> dict[str, str]:
    found = {name: http.cookies.get(name) for name in _COOKIE_NAMES}
    return {name: value for name, value in found.items() if value}


async def _with_http(
    cfg: Cloud115Config, http: AsyncSession[Any] | None, run: Callable[[AsyncSession[Any]], Awaitable[Session]]
) -> Session:
    client = http if http is not None else new_http(cfg.proxy)
    try:
        return await run(client)
    finally:
        await client.close()


async def password_login(cfg: Cloud115Config, data_dir: Path, *, http: AsyncSession[Any] | None = None) -> Session:
    """用设置里的账号密码登录, 返回会话 (不保存). 要短信验证码时抛 ``TwoStepNeeded``."""
    username, password = cfg.login_username, cfg.login_password
    if not username or not password:
        raise ValueError("没填 115 的账号或密码")

    async def run(client: AsyncSession[Any]) -> Session:
        key = await _public_key(client)
        body = await request_json(
            client,
            "POST",
            _login_url(cfg, "login/login"),
            data={
                "account": username,
                "passwd": encrypt_password(password, key, now=int(time.time())),
                "cipher_ver": 2,
                "device_id": device_id(data_dir),
            },
        )
        return session_from_login(body, cfg.login_app, fallback=_response_cookies(client))

    return await _with_http(cfg, http, run)


async def send_sms(cfg: Cloud115Config, user_id: str, *, http: AsyncSession[Any] | None = None) -> None:
    """请 115 往账号绑定的手机发登录验证码."""
    client = http if http is not None else new_http(cfg.proxy)
    try:
        await request_json(
            client,
            "POST",
            _login_url(cfg, "code/sms/login"),
            data={"user_id": user_id, "tpl": "login_from_two_step", "cv21": 2},
        )
    finally:
        await client.close()


async def sms_login(
    cfg: Cloud115Config, data_dir: Path, code: str, *, http: AsyncSession[Any] | None = None
) -> Session:
    """提交短信验证码完成登录, 返回会话 (不保存)."""
    username = cfg.login_username
    if not username:
        raise ValueError("没填 115 的账号")

    async def run(client: AsyncSession[Any]) -> Session:
        body = await request_json(
            client,
            "POST",
            _login_url(cfg, "login/vip"),
            data={"account": username, "code": code, "device_id": device_id(data_dir)},
        )
        return session_from_login(body, cfg.login_app, fallback=_response_cookies(client))

    return await _with_http(cfg, http, run)


async def relogin(cfg: Cloud115Config, data_dir: Path, previous: Session) -> Session:
    """登录失效后用设置里的账号密码自动重新登录并保存.

    115 明确拒绝时抛 ``LoginLost`` 写明原因, 等用户处理; 风控与断网原样抛出: 原会话保留, 下次任务再试.
    """
    try:
        session = await password_login(cfg, data_dir)
    except TwoStepNeeded:
        raise LoginLost("自动重新登录要短信验证码") from None
    except Rejected as exc:
        raise LoginLost(f"自动重新登录没成功: {exc}") from None
    if session.user_id != previous.user_id:
        raise LoginLost("设置里的账号和原来登录的不是同一个")
    save_session(data_dir, session)
    logger.info("cloud115 logged in again", app=session.app.value)
    return session
