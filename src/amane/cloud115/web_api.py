"""115 网页接口 (登录 cookie) 的实现. 接口地址与参数按 p115client (MIT) 的文档整理, 不引入该库.

只用到目录列表、新建目录、移动、改名、删到回收站、回收站列表与还原、账号信息, 以及扫码登录的四个接口; 账号密码登录见 ``password_login.py``.
每个实例串行发请求, 相邻两次之间随机等待 ``gap`` 秒 (扫码登录不等待). cookie 只放在请求头里, 不写日志.
"""

from __future__ import annotations

import asyncio
import json
import random
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import structlog
from curl_cffi.requests import AsyncSession
from curl_cffi.requests.exceptions import RequestException, Timeout

from ..live_setting import live
from ..net.remote_json import response_json  # (fork) 远程 JSON 不经 orjson
from . import retry_notice  # (fork)
from .api import (
    ROOT_ID,
    Account,
    Cloud115ListApi,
    Cloud115LoginApp,
    Cloud115QrStatus,
    Entry,
    LoginLost,
    Page,
    QrToken,
    RecycledEntry,
    Rejected,
    Session,
    Throttled,
    TwoStepNeeded,
    Unreachable,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

logger = structlog.get_logger()

_WEBAPI = "https://webapi.115.com"
_PROAPI = "https://proapi.115.com"
QR_API = "https://qrcodeapi.115.com"
_MY = "https://my.115.com"
_HEADERS = {"accept": "*/*", "user-agent": "Mozilla/5.0"}
_TIMEOUT = 30.0
_QR_STATUS_TIMEOUT = 40.0
"""二维码状态接口会挂起到状态变化或约 30 秒后才应答."""
RETRY_WAITS = (5.0, 15.0, 45.0, 90.0, 180.0, 300.0)
"""后台任务的只读请求连不上时, 每次重发之前等待的秒数 (共约 10 分钟, 115 偶尔连续几分钟不应答); 用完仍连不上才报 ``Unreachable``."""

_LOGIN_CODES = frozenset({99, 911, 990001, 40101032})
"""请重新登录 / 请验证账号 / 登录超时 / 请重新登录."""
_BUSY_CODES = frozenset({590075, 990005, 990009, 990019, 40101004})
"""操作太频繁 / 有类似任务在处理 / 删除、还原、移动尚未完成 / IP 登录异常, 请稍候再登录."""
_TWO_STEP_CODE = 40101010
"""账号开了两步验证, 要短信验证码."""
_QR_STATES = {
    0: Cloud115QrStatus.WAITING,
    1: Cloud115QrStatus.SCANNED,
    2: Cloud115QrStatus.CONFIRMED,
    -1: Cloud115QrStatus.EXPIRED,
    -2: Cloud115QrStatus.CANCELED,
}


def _waits(value: str | tuple[float, ...]) -> tuple[float, ...]:
    if isinstance(value, str):
        return tuple(float(part) for part in value.split(",") if part.strip())
    return value


def _int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return None


def _str(value: object) -> str | None:
    if isinstance(value, str) and value:
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return None


def _when(value: object) -> datetime | None:
    seconds = _int(value)
    return datetime.fromtimestamp(seconds, UTC) if seconds else None


def _error_code(body: Mapping[str, Any]) -> int | str | None:
    for key in ("errno", "errNo", "errcode", "errCode", "code", "msg_code"):
        value = body.get(key)
        if value not in (None, "", 0):
            return _int(value) if _int(value) is not None else str(value)
    return None


def _error_text(body: Mapping[str, Any]) -> str:
    for key in ("error", "msg", "error_msg", "message"):
        value = body.get(key)
        if isinstance(value, str) and value:
            return value
    return "115 拒绝了请求"


def check(body: object, *, status: int = 200) -> dict[str, Any]:
    """按 HTTP 状态与应答的 ``state`` / 错误码分类; 成功时返回应答 JSON."""
    if status == 401:
        raise LoginLost("115 要求重新登录", code=status)
    if status in (403, 405, 429):
        raise Throttled("115 拒绝了请求 (风控)", code=status)
    if status >= 500:
        raise Unreachable("115 服务端出错", code=status)
    if not isinstance(body, dict):
        raise Unreachable("115 的应答不是 JSON 对象", code=status if status != 200 else None)
    if body.get("state", True) not in (False, 0):
        return body
    code = _error_code(body)
    text = _error_text(body)
    if code in _LOGIN_CODES:
        raise LoginLost(text, code=code)
    if code in _BUSY_CODES:
        raise Throttled(text, code=code)
    if code == _TWO_STEP_CODE:
        data = body.get("data")
        raise TwoStepNeeded(text, code=code, user_id=_str(data.get("user_id")) if isinstance(data, dict) else None)
    raise Rejected(text, code=code)


def parse_web_entry(item: Mapping[str, Any]) -> Entry | None:
    """网页接口 (``webapi.115.com/files``) 的一项: 目录用 ``cid`` / ``pid``, 文件用 ``fid`` / ``cid``."""
    name = _str(item.get("n")) or _str(item.get("fn")) or _str(item.get("file_name"))
    if name is None:
        return None
    fid = _str(item.get("fid"))
    if fid is None:
        dir_id, parent = _str(item.get("cid")), _str(item.get("pid"))
        if dir_id is None or parent is None:
            return None
        return Entry(id=dir_id, parent_id=parent, name=name, is_dir=True, created_at=_when(item.get("tp")))
    parent = _str(item.get("cid"))
    if parent is None:
        return None
    sha1 = _str(item.get("sha")) or _str(item.get("sha1"))
    return Entry(
        id=fid,
        parent_id=parent,
        name=name,
        is_dir=False,
        size=_int(item.get("s")) or _int(item.get("fs")) or 0,
        sha1=sha1.upper() if sha1 else None,
        pick_code=_str(item.get("pc")),
        duration_s=_int(item.get("play_long")),
        definition=_int(item.get("vdi")),
        created_at=_when(item.get("tp")),
    )


def parse_app_entry(item: Mapping[str, Any]) -> Entry | None:
    """客户端接口 (``proapi.115.com/android/2.0/ufile/files``) 的一项: ``fc`` 为 0 的是目录."""
    entry_id, parent = _str(item.get("fid")), _str(item.get("pid"))
    name = _str(item.get("fn")) or _str(item.get("n"))
    if entry_id is None or parent is None or name is None:
        return None
    is_dir = str(item.get("fc", "1")) == "0"
    sha1 = None if is_dir else _str(item.get("sha1"))
    return Entry(
        id=entry_id,
        parent_id=parent,
        name=name,
        is_dir=is_dir,
        size=0 if is_dir else _int(item.get("fs")) or 0,
        sha1=sha1.upper() if sha1 else None,
        pick_code=_str(item.get("pc")),
        duration_s=_int(item.get("play_long")),
        definition=_int(item.get("def")),
        created_at=_when(item.get("uppt")),
    )


def _trail(body: Mapping[str, Any]) -> tuple[tuple[str, str], ...] | None:
    """应答里的上级链; 根只按 ``cid`` 等于 0 认 (app 接口给的是整数 0, 名字也不一样)."""
    path = body.get("path")
    if not isinstance(path, list):
        return None
    chain: list[tuple[str, str]] = []
    rooted = False
    for item in path:
        if not isinstance(item, dict):
            return None
        cid = item.get("cid")
        node = _str(item.get("file_id")) if cid is None else _str(cid)
        if node == ROOT_ID:
            chain.clear()
            rooted = True
            continue
        if not rooted:  # 链不是从根开始的: 拼出来的路径是错的
            return None
        name = _str(item.get("name")) or _str(item.get("file_name"))
        if node is None or name is None:
            return None
        chain.append((node, name))
    return tuple(chain)


def parse_page(body: Mapping[str, Any], dir_id: str, api: Cloud115ListApi) -> Page:
    """一页目录列表. 115 把不存在的目录当根目录列出: 应答的目录链末端或条目的上级对不上所请求的目录时, 按目录不存在处理."""
    data = body.get("data")
    items = data.get("list") if isinstance(data, dict) else data
    if not isinstance(items, list):
        raise Unreachable("115 目录列表的格式认不出")
    if dir_id != ROOT_ID:
        trail = body.get("path")
        if isinstance(trail, list) and trail and isinstance(trail[-1], dict):
            last = _str(trail[-1].get("cid")) or _str(trail[-1].get("file_id"))
            if last is not None and last != dir_id:
                raise Rejected("115 上没有这个目录")
    parse = parse_web_entry if api is Cloud115ListApi.WEB else parse_app_entry
    entries: list[Entry] = []
    for item in items:
        entry = parse(item) if isinstance(item, dict) else None
        if entry is None:
            continue
        if entry.parent_id != dir_id:
            raise Rejected("115 上没有这个目录")
        entries.append(entry)
    total = _int(body.get("count"))
    if total is None and isinstance(data, dict):
        total = _int(data.get("count"))
    trail = _trail(body)
    if trail is not None and dir_id != ROOT_ID and (not trail or trail[-1][0] != dir_id):
        trail = None
    return Page(entries=entries, total=total if total is not None else len(entries), trail=trail)


def parse_recycled(item: Mapping[str, Any]) -> RecycledEntry | None:
    recycle_id = _str(item.get("id")) or _str(item.get("rid"))
    name = _str(item.get("file_name")) or _str(item.get("n")) or _str(item.get("fn"))
    if recycle_id is None or name is None:
        return None
    return RecycledEntry(
        recycle_id=recycle_id,
        file_id=_str(item.get("file_id")) or _str(item.get("fid")),
        name=name,
        size=_int(item.get("file_size")) or _int(item.get("size")) or _int(item.get("s")) or 0,
        parent_id=_str(item.get("cid")),
        deleted_at=_when(item.get("dtime")),
    )


def _cookie_header(cookies: Mapping[str, str]) -> str:
    return "; ".join(f"{name}={value}" for name, value in cookies.items())


@dataclass(frozen=True, slots=True)
class RawReply:
    status: int
    content: bytes
    cookies: dict[str, str]
    """应答头下发的 cookie."""

    def json(self) -> dict[str, Any]:
        try:
            body: object = json.loads(self.content)
        except ValueError:
            body = None
        return check(body, status=self.status)


def offline(exc: RequestException, url: str) -> Unreachable:
    """写明哪个主机、断在连接时还是等应答时: 分辨是线路不通还是 115 不应答. 地址里的参数不写."""
    stage = "还没连上" if "connection time" in str(exc).lower() else "连上以后"
    where = f", {stage}" if isinstance(exc, Timeout) else ""
    return Unreachable(f"连不上 115: {type(exc).__name__} ({urlsplit(url).hostname}{where})")


async def request_json(
    http: AsyncSession[Any],
    method: str,
    url: str,
    *,
    params: Mapping[str, object] | None = None,
    data: Mapping[str, object] | None = None,
    headers: Mapping[str, str] | None = None,
    timeout: float = _TIMEOUT,
) -> dict[str, Any]:
    try:
        response = await http.request(
            "POST" if method == "POST" else "GET",
            url,
            params={key: str(value) for key, value in params.items()} if params else None,
            data={key: str(value) for key, value in data.items()} if data else None,
            headers={**_HEADERS, **(headers or {})},
            timeout=timeout,
        )
    except RequestException as exc:
        raise offline(exc, url) from None
    try:
        body: object = response_json(response)
    except ValueError:
        body = None
    return check(body, status=response.status_code)


class WebApi:
    """``Cloud115Api`` 的实现. 构造即带上登录信息; ``close`` 关闭底层连接.

    ``relogin`` 给出时, 第一次遇到登录失效会调用它重新登录并重发该请求 (登录失效的请求没有被执行, 重发安全); 每个实例只试一次.
    ``retry_waits`` 只用于只读请求. 移动、改名、删除、还原与新建目录连不上时不重发: 无法确定 115 是否已经执行, 由调用方核对 (``apply.py::Applier._sent``).
    """

    def __init__(
        self,
        session: Session,
        *,
        list_api: Cloud115ListApi = Cloud115ListApi.WEB,
        gap: tuple[float, float] = (2.0, 5.0),
        proxy: str | None = None,
        http: AsyncSession[Any] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: random.Random | None = None,
        relogin: Callable[[], Awaitable[Session]] | None = None,
        retry_waits: tuple[float, ...] = (),
    ) -> None:
        self._retry_waits = retry_waits
        self._relogin = relogin
        self._cookie = _cookie_header(session.cookies)
        self._user_id = session.user_id
        self._list_api = list_api
        self._gap = gap
        self._http = http if http is not None else AsyncSession(proxy=proxy or None)
        self._sleep = sleep
        self._rng = rng or random.Random()
        self._last: float | None = None
        self._turn = asyncio.Lock()
        self._logins = 0
        self._logging_in = asyncio.Lock()

    async def _pace(self) -> None:
        """几处同时调用时排队, 间隔照样成立."""
        async with self._turn:
            if self._last is not None:
                wait = self._rng.uniform(*self._gap) - (time.monotonic() - self._last)
                if wait > 0:
                    await self._sleep(wait)
            self._last = time.monotonic()

    async def _call(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, object] | None = None,
        data: Mapping[str, object] | None = None,
    ) -> dict[str, Any]:
        await self._pace()
        used = self._logins
        try:
            return await self._send(method, url, params, data)
        except LoginLost:
            if not await self.relogin(used):
                raise
        await self._pace()
        return await self._send(method, url, params, data)

    async def _get(self, url: str, *, params: Mapping[str, object] | None = None) -> dict[str, Any]:
        return await self.again(lambda: self._call("GET", url, params=params))

    async def again[T](self, read: Callable[[], Awaitable[T]]) -> T:
        """只读请求连不上时按 ``retry_waits`` 重发."""
        waits = self._retry_waits
        if waits:  # (fork, Q576) 要重发的请求按设置的等待
            waits = _waits(live("cloud115.read_retry_waits", waits))
        for attempt, wait in enumerate(waits, start=1):
            try:
                return await read()
            except Unreachable as exc:
                logger.warning("cloud115 request failed, retrying", error=str(exc), wait_s=wait)
                await retry_notice.retrying(attempt, len(waits), wait)  # (fork) 任务进度里写明
                await self._sleep(wait)
        return await read()

    async def _send(
        self, method: str, url: str, params: Mapping[str, object] | None, data: Mapping[str, object] | None
    ) -> dict[str, Any]:
        return await request_json(self._http, method, url, params=params, data=data, headers={"cookie": self._cookie})

    async def raw(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, object] | None = None,
        data: Mapping[str, object] | bytes | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> RawReply:
        """传输接口用: 与其他请求共用间隔与登录信息, 应答不解析 (部分应答是密文)."""
        await self._pace()
        try:
            response = await self._http.request(
                "POST" if method == "POST" else "GET",
                url,
                params={key: str(value) for key, value in params.items()} if params else None,
                data=data if data is None or isinstance(data, bytes) else {k: str(v) for k, v in data.items()},
                headers={**_HEADERS, **(headers or {}), "cookie": self._cookie},
                timeout=_TIMEOUT,
            )
        except RequestException as exc:
            raise offline(exc, url) from None
        return RawReply(response.status_code, response.content, dict(response.cookies))

    @property
    def logins(self) -> int:
        """第几次登录; 发请求之前取一下, 登录失效时交给 ``relogin``."""
        return self._logins

    async def relogin(self, used: int) -> bool:
        """登录失效后重新登录一次; 没有保存账号密码或已经试过时返回 ``False``. ``used``: 失效的那个请求用的是第几次登录.

        几个请求同时发现失效时只登录一次, 其余的直接用新的登录信息重发.
        """
        async with self._logging_in:
            if used != self._logins:
                return True
            if self._relogin is None:
                return False
            relogin, self._relogin = self._relogin, None
            self._cookie = _cookie_header((await relogin()).cookies)
            self._logins += 1
            return True

    @property
    def user_id(self) -> str:
        return self._user_id

    @property
    def http(self) -> AsyncSession[Any]:
        return self._http

    async def account(self) -> Account:
        nav = await self._get(_MY, params={"ct": "ajax", "ac": "nav"})
        info = nav.get("data") if isinstance(nav.get("data"), dict) else {}
        assert isinstance(info, dict)
        vip = info.get("vip")
        space_total = space_used = None
        try:
            index = await self._get(f"{_WEBAPI}/files/index_info")
        except Rejected:
            index = {}
        data = index.get("data")
        space = data.get("space_info") if isinstance(data, dict) else None
        if isinstance(space, dict):
            total, used = space.get("all_total"), space.get("all_use")
            space_total = _int(total.get("size")) if isinstance(total, dict) else None
            space_used = _int(used.get("size")) if isinstance(used, dict) else None
        return Account(
            user_id=_str(info.get("user_id")) or self._user_id,
            user_name=_str(info.get("user_name")),
            vip=_str(vip) if vip not in (None, 0, "0") else None,
            space_total=space_total,
            space_used=space_used,
        )

    async def list_page(self, dir_id: str, offset: int, limit: int) -> Page:
        params: dict[str, object] = {
            "aid": 1,
            "cid": dir_id,
            "offset": offset,
            "limit": limit,
            "show_dir": 1,
            "record_open_time": 0,
            "count_folders": 0,
            "o": "user_ptime",
            "asc": 1,
            "custom_order": 1,
        }
        url = f"{_WEBAPI}/files" if self._list_api is Cloud115ListApi.WEB else f"{_PROAPI}/android/2.0/ufile/files"
        body = await self._get(url, params=params)
        return parse_page(body, dir_id, self._list_api)

    async def mkdir(self, parent_id: str, name: str) -> str:
        body = await self._call("POST", f"{_WEBAPI}/files/add", data={"pid": parent_id, "cname": name})
        new_id = _str(body.get("cid")) or _str(body.get("file_id"))
        if new_id is None:
            raise Rejected("115 没有返回新目录的 id")
        return new_id

    async def move(self, file_id: str, to_dir_id: str) -> None:
        await self._call("POST", f"{_WEBAPI}/files/move", data={"fid[0]": file_id, "pid": to_dir_id})

    async def copy(self, file_id: str, to_dir_id: str) -> None:
        await self._call("POST", f"{_WEBAPI}/files/copy", data={"fid[0]": file_id, "pid": to_dir_id})

    async def rename(self, file_id: str, name: str) -> None:
        await self._call("POST", f"{_WEBAPI}/files/batch_rename", data={f"files_new_name[{file_id}]": name})

    async def delete(self, file_id: str) -> None:
        await self._call("POST", f"{_WEBAPI}/rb/delete", data={"fid[0]": file_id})

    async def recycled(self, offset: int, limit: int) -> list[RecycledEntry]:
        body = await self._get(f"{_WEBAPI}/rb", params={"aid": 7, "cid": 0, "offset": offset, "limit": limit})
        items = body.get("data")
        if not isinstance(items, list):
            raise Unreachable("115 回收站列表的格式认不出")
        return [entry for item in items if isinstance(item, dict) and (entry := parse_recycled(item)) is not None]

    async def restore(self, recycle_id: str) -> None:
        await self._call("POST", f"{_WEBAPI}/rb/revert", data={"rid[0]": recycle_id})

    async def close(self) -> None:
        await self._http.close()


# --- 扫码登录 (不带 cookie、不排间隔) ---


def new_http(proxy: str | None = None) -> AsyncSession[Any]:
    return AsyncSession(proxy=proxy or None)


async def qr_token(http: AsyncSession[Any]) -> QrToken:
    body = await request_json(http, "GET", f"{QR_API}/api/1.0/web/1.0/token/")
    data = body.get("data")
    if not isinstance(data, dict):
        raise Unreachable("115 没有返回二维码")
    uid, stamp, sign = _str(data.get("uid")), _int(data.get("time")), _str(data.get("sign"))
    if uid is None or stamp is None or sign is None:
        raise Unreachable("115 返回的二维码缺少字段")
    return QrToken(uid=uid, time=stamp, sign=sign, content=_str(data.get("qrcode")) or f"https://115.com/scan/dg-{uid}")


async def qr_status(http: AsyncSession[Any], token: QrToken) -> Cloud115QrStatus:
    body = await request_json(
        http,
        "GET",
        f"{QR_API}/get/status/",
        params={"uid": token.uid, "time": token.time, "sign": token.sign},
        timeout=_QR_STATUS_TIMEOUT,
    )
    data = body.get("data")
    status = _int(data.get("status")) if isinstance(data, dict) else None
    return _QR_STATES.get(status, Cloud115QrStatus.WAITING) if status is not None else Cloud115QrStatus.WAITING


async def qr_image(http: AsyncSession[Any], uid: str) -> bytes:
    try:
        response = await http.get(
            f"{QR_API}/api/1.0/web/1.0/qrcode", params={"uid": uid}, headers=_HEADERS, timeout=_TIMEOUT
        )
    except RequestException as exc:
        raise offline(exc, QR_API) from None
    if response.status_code != 200 or not response.content:
        raise Unreachable("115 没有返回二维码图片", code=response.status_code)
    return response.content


async def qr_login(http: AsyncSession[Any], uid: str, app: Cloud115LoginApp, *, now: datetime | None = None) -> Session:
    """用户在手机上确认之后取登录结果 (cookie); 绑定到 ``app`` 这个登录位."""
    body = await request_json(http, "POST", f"{QR_API}/app/1.0/{app.value}/1.0/login/qrcode/", data={"account": uid})
    return session_from_login(body, app, now=now)


def session_from_login(
    body: Mapping[str, Any],
    app: Cloud115LoginApp,
    *,
    fallback: Mapping[str, str] | None = None,
    now: datetime | None = None,
) -> Session:
    """登录成功的应答转成会话. cookie 取自应答正文, 正文没有时取 ``fallback`` (应答头下发的)."""
    data = body.get("data")
    if not isinstance(data, dict):
        raise Unreachable("115 没有返回登录信息")
    raw = data.get("cookie")
    if not isinstance(raw, dict):
        raw = fallback or {}
    cookies = {str(name): str(value) for name, value in raw.items() if isinstance(value, str | int) and str(value)}
    if "UID" not in cookies:
        raise Unreachable("115 返回的登录信息缺少 UID")
    user_id = _str(data.get("user_id")) or cookies["UID"].partition("_")[0]
    return Session(
        cookies=cookies,
        user_id=user_id,
        user_name=_str(data.get("user_name")),
        app=app,
        logged_in_at=now or datetime.now(UTC),
    )
