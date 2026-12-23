"""115 云下载的接口: 交链接、看进度、查配额、取消. 地址与参数按 p115client (MIT) 整理.

与 ``WebApi`` 共用请求间隔和登录信息. 取消只删任务, 不删已经下到网盘里的文件.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Protocol

from ..api import LoginLost, Rejected, Unreachable
from ..transfer import cipher
from ..web_api import RawReply

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from ..web_api import WebApi

_APP_VERSION = "36.2.28"
_USER_AGENT = f"Mozilla/5.0 115disk/{_APP_VERSION} 115Browser/{_APP_VERSION} 115wangpan_android/{_APP_VERSION}"
_PAGE_SIZE = 1000
"""列表常有几千个任务, 一页 30 个时要翻几十次. 实测 1000 个约 3 秒."""
_MAX_PAGES = 200


class AddOutcome(StrEnum):
    ADDED = "added"
    EXISTS = "exists"
    """115 上已有同一个任务."""
    BAD_LINK = "bad_link"
    NO_QUOTA = "no_quota"
    REFUSED = "refused"


_OUTCOMES = {10008: AddOutcome.EXISTS, 10004: AddOutcome.BAD_LINK, 10010: AddOutcome.NO_QUOTA}
VERIFY_CODE = 911
"""要用户先在 115 网页上验证账号, 才能再交链接."""


class CloudTaskStatus(StrEnum):
    WAITING = "waiting"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


_STATUSES = {
    -1: CloudTaskStatus.FAILED,
    0: CloudTaskStatus.WAITING,
    1: CloudTaskStatus.RUNNING,
    2: CloudTaskStatus.DONE,
}


@dataclass(frozen=True, slots=True)
class AddedLink:
    url: str
    outcome: AddOutcome
    info_hash: str | None = None
    """之后查进度与取消都用它; 已有同一个任务时 115 也可能给出."""
    message: str = ""
    code: int | None = None


@dataclass(frozen=True, slots=True)
class CloudTask:
    info_hash: str
    name: str
    status: CloudTaskStatus
    percent: float
    size: int
    url: str = ""
    entry_id: str | None = None
    """下好的文件或文件夹的 id."""
    folder_id: str | None = None
    """存到哪个文件夹."""
    added_at: datetime | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class CloudTaskPage:
    tasks: list[CloudTask]
    pages: int


@dataclass(frozen=True, slots=True)
class CloudQuota:
    total: int
    left: int


class CloudDownloadApi(Protocol):
    async def quota(self) -> CloudQuota: ...

    async def add(self, urls: Sequence[str], folder_id: str) -> list[AddedLink]: ...

    async def page(self, number: int) -> CloudTaskPage: ...

    async def cancel(self, info_hashes: Sequence[str]) -> None: ...


def _int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(float(value))
        except ValueError:
            return None
    return None


def _text(value: object) -> str | None:
    if isinstance(value, str) and value:
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return None


def _when(value: object) -> datetime | None:
    seconds = _int(value)
    return datetime.fromtimestamp(seconds, UTC) if seconds else None


def _failed(body: Mapping[str, Any]) -> bool:
    return body.get("state") in (False, 0)


def parse_added(body: Mapping[str, Any], urls: Sequence[str]) -> list[AddedLink]:
    """每条链接的结果, 次序与 ``urls`` 一致. 只交一条而没收下时, 115 把原因写在最外层, 没有逐条的结果."""
    items = body.get("result")
    rows = [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []
    if not rows and len(urls) == 1:
        rows = [dict(body)]
    elif not rows and _failed(body):
        rows = [{**body, "info_hash": None}] * len(urls)
    if len(rows) != len(urls):
        raise Unreachable(f"交了 {len(urls)} 条链接, 115 只回了 {len(rows)} 条结果")
    added: list[AddedLink] = []
    for url, row in zip(urls, rows, strict=True):
        code = _int(row.get("errcode")) or _int(row.get("errno"))
        info_hash = _text(row.get("info_hash"))
        if _failed(row) or info_hash is None:
            outcome = _OUTCOMES.get(code or 0, AddOutcome.REFUSED)
        else:
            outcome = AddOutcome.ADDED
        message = _text(row.get("error_msg")) or _text(row.get("error")) or ""
        added.append(AddedLink(url, outcome, info_hash, message if outcome is not AddOutcome.ADDED else "", code))
    return added


def _read_added(reply: RawReply) -> dict[str, Any]:
    """链接没收下 (重复、不对、配额用完、要验证账号) 不算请求出错, 留给 ``parse_added`` 认."""
    try:
        return reply.json()
    except (Rejected, LoginLost) as exc:
        if isinstance(exc, LoginLost) and exc.code != VERIFY_CODE:
            raise
        return {**json.loads(reply.content), "errcode": exc.code}


def parse_task(item: Mapping[str, Any]) -> CloudTask | None:
    """没见过的状态当作还在等: 一直没有进度时由调用方按超时处理."""
    info_hash = _text(item.get("info_hash"))
    status = _int(item.get("status"))
    if info_hash is None or status is None:
        return None
    percent = item.get("percentDone")
    return CloudTask(
        info_hash=info_hash,
        name=_text(item.get("name")) or "",
        status=_STATUSES.get(status, CloudTaskStatus.WAITING),
        percent=float(percent) if isinstance(percent, int | float) else 0.0,
        size=_int(item.get("size")) or 0,
        url=_text(item.get("url")) or "",
        entry_id=_text(item.get("delete_file_id"))
        or _text(item.get("file_id")),  # 单个文件的任务, file_id 是所在文件夹
        folder_id=_text(item.get("wp_path_id")),
        added_at=_when(item.get("add_time")),
        updated_at=_when(item.get("last_update")),
    )


class WebCloudDownload:
    """``CloudDownloadApi`` 的实现."""

    def __init__(self, web: WebApi, *, base: str = "https://clouddownload.115.com") -> None:
        self._web = web
        self._base = base

    async def _json(
        self, method: str, params: Mapping[str, object] | None = None, data: Mapping[str, object] | None = None
    ) -> dict[str, Any]:
        return await self._retry(method, f"{self._base}/web/", params, data)

    async def _retry(
        self,
        method: str,
        url: str,
        params: Mapping[str, object] | None,
        data: Mapping[str, object] | None,
        headers: Mapping[str, str] | None = None,
        read: Callable[[RawReply], dict[str, Any]] = RawReply.json,
    ) -> dict[str, Any]:
        """登录失效时重新登录一次再发; 失效的请求没有被执行, 重发安全."""
        used = self._web.logins
        try:
            return read(await self._web.raw(method, url, params=params, data=data, headers=headers))
        except LoginLost:
            if not await self._web.relogin(used):
                raise
        return read(await self._web.raw(method, url, params=params, data=data, headers=headers))

    async def raw_quota(self) -> dict[str, Any]:
        return await self._web.again(lambda: self._json("GET", {"ac": "get_quota_info"}))

    async def quota(self) -> CloudQuota:
        body = await self.raw_quota()
        total, left = _int(body.get("total")), _int(body.get("quota"))  # quota 是剩余, 不是总数
        if total is None or left is None:
            raise Unreachable("115 返回的云下载配额认不出")
        return CloudQuota(total, left)

    async def raw_add(self, urls: Sequence[str], folder_id: str) -> dict[str, Any]:
        """交链接的应答 (已解密). 没收下时也照样返回, 不抛 ``Rejected``."""
        fields = {
            "ac": "add_task_urls",
            "app_ver": _APP_VERSION,
            "wp_path_id": folder_id,
            **{f"url[{index}]": url for index, url in enumerate(urls)},
        }
        payload = json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode()
        body = await self._retry(
            "POST",
            f"{self._base}/lixianssp/",
            None,
            {"data": cipher.encrypt_request(payload)},
            {"user-agent": _USER_AGENT},
            _read_added,
        )
        secret = body.get("data")
        if not isinstance(secret, str) or not secret:
            return body
        try:
            plain: object = json.loads(cipher.decrypt_response(secret))
        except ValueError:
            if _failed(body):
                return body
            raise Unreachable("115 返回的云下载结果认不出") from None
        return {**body, **plain, "data": None} if isinstance(plain, dict) else {**body, "result": plain, "data": None}

    async def add(self, urls: Sequence[str], folder_id: str) -> list[AddedLink]:
        return parse_added(await self.raw_add(urls, folder_id), urls)

    async def raw_page(self, number: int) -> dict[str, Any]:
        params = {"ac": "task_lists", "page": number, "page_size": _PAGE_SIZE}
        return await self._web.again(lambda: self._json("GET", params))

    async def page(self, number: int) -> CloudTaskPage:
        body = await self.raw_page(number)
        items = body.get("tasks")
        rows = [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []
        tasks = [task for row in rows if (task := parse_task(row)) is not None]
        return CloudTaskPage(tasks, min(_int(body.get("page_count")) or 1, _MAX_PAGES))

    async def cancel(self, info_hashes: Sequence[str]) -> None:
        fields = {f"hash[{index}]": value for index, value in enumerate(info_hashes)}
        await self._json("POST", {"ac": "task_del"}, {**fields, "flag": 0})


async def find_tasks(api: CloudDownloadApi, info_hashes: Sequence[str]) -> dict[str, CloudTask]:
    """按 ``info_hash`` 找任务; 列表里新的在前, 全找到就不再往后翻."""
    wanted = set(info_hashes)
    found: dict[str, CloudTask] = {}
    number = 1
    while wanted - found.keys():
        page = await api.page(number)
        found |= {task.info_hash: task for task in page.tasks if task.info_hash in wanted}
        if number >= page.pages:
            break
        number += 1
    return found
