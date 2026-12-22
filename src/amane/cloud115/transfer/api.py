"""115 的传输接口: 下载地址、上传初始化与续传、存储凭证. 地址与参数按 p115client / p115oss (MIT) 整理.

与 ``WebApi`` 共用请求间隔和登录信息. 这里只与 115 交换地址和凭证, 文件内容由 ``download.py`` / ``upload.py`` 传输.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from ..api import LoginLost, Rejected, Throttled, Unreachable
from . import cipher
from .download import DownloadLink
from .oss import OssObject, OssToken

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from ..web_api import WebApi

_APP_VERSION = "36.2.28"
_USER_AGENT = "Mozilla/5.0"
_UPLOAD_USER_AGENT = f"Mozilla/5.0 115disk/{_APP_VERSION} 115Browser/{_APP_VERSION} 115wangpan_android/{_APP_VERSION}"
_TOKEN_MARGIN = timedelta(minutes=5)
_INIT_ATTEMPTS = 3
"""上传初始化偶尔返回 401, 与登录无关, 重发即可."""


@dataclass(frozen=True, slots=True)
class Endpoints:
    downurl: str = "https://proapi.115.com/app/chrome/downurl"
    upload_key: str = "https://proapi.115.com/android/2.0/user/upload_key"
    init: str = "https://uplb.115.com/4.0/initupload.php"
    resume: str = "https://uplb.115.com/3.0/resumeupload.php"
    token: str = "https://uplb.115.com/3.0/gettoken.php"


@dataclass(frozen=True, slots=True)
class UploadTicket:
    """115 同意接收这个文件: 写到哪个对象, 写完后通知 115 用的参数."""

    pick_code: str
    target: OssObject
    callback: str
    callback_var: str


@dataclass(frozen=True, slots=True)
class AlreadyStored:
    """115 已有相同内容, 不用传数据就在目标文件夹里建好了文件 (秒传)."""

    pick_code: str


def _text(body: Mapping[str, Any], key: str) -> str:
    value = body.get(key)
    if isinstance(value, bool) or not isinstance(value, str | int) or value == "":
        raise Unreachable(f"115 的应答缺少 {key}")
    return str(value)


def _ticket(body: Mapping[str, Any], pick_code: str) -> UploadTicket:
    callback = body.get("callback")
    if not isinstance(callback, dict):
        raise Unreachable("115 的应答缺少 callback")
    return UploadTicket(
        pick_code=pick_code,
        target=OssObject(_text(body, "bucket"), _text(body, "object")),
        callback=_text(callback, "callback"),
        callback_var=_text(callback, "callback_var"),
    )


def parse_links(plain: bytes) -> dict[str, str]:
    """解密后的下载地址应答: 提取码 → 地址. 没有地址的 (违规、已删除) 不在结果里."""
    try:
        body: object = json.loads(plain)
    except ValueError:
        raise Unreachable("115 返回的下载地址认不出") from None
    if not isinstance(body, dict):
        raise Unreachable("115 返回的下载地址认不出")
    links: dict[str, str] = {}
    for item in body.values():
        if not isinstance(item, dict):
            continue
        url, code = item.get("url"), item.get("pick_code")
        address = url.get("url") if isinstance(url, dict) else None
        if isinstance(code, str) and isinstance(address, str) and address:
            links[code] = address
    return links


def parse_token(body: Mapping[str, Any]) -> OssToken:
    if str(body.get("StatusCode")) != "200":
        raise Unreachable("115 没有返回上传凭证", code=_status(body.get("StatusCode")))
    try:
        expires = datetime.strptime(_text(body, "Expiration"), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        raise Unreachable("115 返回的上传凭证认不出") from None
    return OssToken(
        key_id=_text(body, "AccessKeyId"),
        secret=_text(body, "AccessKeySecret"),
        security_token=_text(body, "SecurityToken"),
        expires_at=expires,
    )


def _status(value: object) -> int | str | None:
    return value if isinstance(value, int | str) else None


class TransferApi:
    def __init__(
        self, web: WebApi, *, endpoints: Endpoints | None = None, now: Callable[[], float] = time.time
    ) -> None:
        self._web = web
        self._to = endpoints or Endpoints()
        self._now = now
        self._user_key: str | None = None
        self._token: OssToken | None = None

    async def download_link(self, pick_code: str) -> DownloadLink:
        payload = json.dumps({"pickcode": pick_code, "user_id": self._web.user_id}, separators=(",", ":"))
        data = {"data": cipher.encrypt_request(payload.encode())}
        headers = {"user-agent": _USER_AGENT}
        used = self._web.logins
        reply = await self._web.raw("POST", self._to.downurl, data=data, headers=headers)
        try:
            body = reply.json()
        except LoginLost:
            if not await self._web.relogin(used):
                raise
            reply = await self._web.raw("POST", self._to.downurl, data=data, headers=headers)
            body = reply.json()
        secret = body.get("data")
        if not isinstance(secret, str) or not secret:
            raise Rejected("115 没有给下载地址")
        try:
            links = parse_links(cipher.decrypt_response(secret))
        except cipher.CipherError as exc:
            raise Unreachable(f"115 返回的下载地址认不出: {exc}") from None
        if pick_code not in links:
            raise Rejected("115 没有给下载地址 (文件可能已删除或被屏蔽)")
        if reply.cookies:
            headers["cookie"] = "; ".join(f"{name}={value}" for name, value in reply.cookies.items())
        return DownloadLink(links[pick_code], headers)

    async def _key(self) -> str:
        if self._user_key is None:
            body = (await self._web.raw("GET", self._to.upload_key, params={"app_id": 0})).json()
            data = body.get("data")
            if not isinstance(data, dict):
                raise Unreachable("115 没有返回上传密钥")
            self._user_key = _text(data, "userkey")
        return self._user_key

    async def start_upload(
        self, *, folder_id: str, name: str, size: int, sha1: str, read_range: Callable[[int, int], Awaitable[bytes]]
    ) -> UploadTicket | AlreadyStored:
        """向 115 登记要上传的文件. ``read_range(起, 止)`` 读取本机文件的一小段 (含两端), 115 用它确认手里确实有这个文件."""
        form = {
            "appid": "0",
            "appversion": _APP_VERSION,
            "fileid": sha1.upper(),
            "filename": name,
            "filesize": str(size),
            "target": f"U_1_{folder_id}",
            "topupload": "true",
            "userid": self._web.user_id,
            "userkey": await self._key(),
        }
        body = await self._init(form)
        if body.get("status") == 7:
            start, _, end = _text(body, "sign_check").partition("-")
            if not (start.isdigit() and end.isdigit() and int(start) <= int(end) < size):
                raise Unreachable("115 要求核对的位置不对")
            piece = await read_range(int(start), int(end))
            form["sign_key"] = _text(body, "sign_key")
            form["sign_val"] = cipher.sha1_hex(piece)
            body = await self._init(form)
        status = body.get("status")
        if status == 2:
            return AlreadyStored(_text(body, "pickcode"))
        if status == 1:
            return _ticket(body, _text(body, "pickcode"))
        message = body.get("statusmsg")
        raise Rejected(
            message if isinstance(message, str) and message else "115 不接收这个文件",
            code=_status(body.get("statuscode")) or _status(status),
        )

    async def _init(self, form: Mapping[str, str]) -> dict[str, Any]:
        for attempt in range(_INIT_ATTEMPTS):
            stamp = int(self._now())
            sign_key, sign_val = form.get("sign_key", ""), form.get("sign_val", "")
            fields = {
                **form,
                "t": str(stamp),
                "sig": cipher.form_signature(
                    user_id=form["userid"], user_key=form["userkey"], file_sha1=form["fileid"], target=form["target"]
                ),
                "token": cipher.form_token(
                    user_id=form["userid"],
                    file_sha1=form["fileid"],
                    size=int(form["filesize"]),
                    timestamp=stamp,
                    app_version=form["appversion"],
                    sign_key=sign_key,
                    sign_val=sign_val,
                ),
            }
            reply = await self._web.raw(
                "POST",
                self._to.init,
                params={"k_ec": cipher.key_token(stamp)},
                data=cipher.encrypt_form(urlencode(sorted(fields.items())).encode()),
                headers={"content-type": "application/x-www-form-urlencoded", "user-agent": _UPLOAD_USER_AGENT},
            )
            if reply.status == 401 and attempt + 1 < _INIT_ATTEMPTS:
                continue
            break
        if reply.status in (403, 405, 429):
            raise Throttled("115 拒绝了上传 (风控)", code=reply.status)
        if reply.status != 200:
            raise Unreachable("115 没有接受上传登记", code=reply.status)
        try:
            body: object = json.loads(cipher.decrypt_form(reply.content))
        except cipher.CipherError, ValueError:
            raise Unreachable("115 的上传应答认不出") from None
        if not isinstance(body, dict):
            raise Unreachable("115 的上传应答认不出")
        return body

    async def resume_upload(self, *, pick_code: str, folder_id: str, size: int, sha1: str) -> UploadTicket:
        """重新取得没传完的文件的写入位置与通知参数."""
        data = {
            "pickcode": pick_code,
            "target": f"U_1_{folder_id}",
            "userid": self._web.user_id,
            "fileid": sha1.upper(),
            "filesize": size,
        }
        return _ticket((await self._web.raw("POST", self._to.resume, data=data)).json(), pick_code)

    async def token(self, *, renew: bool = False) -> OssToken:
        cached = self._token
        now = datetime.fromtimestamp(self._now(), UTC)
        if renew or cached is None or cached.expires_at - _TOKEN_MARGIN <= now:
            cached = self._token = parse_token((await self._web.raw("GET", self._to.token)).json())
        return cached
