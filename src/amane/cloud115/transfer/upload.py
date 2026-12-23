"""把一个本机文件上传到 115 的指定文件夹: 分块依次上传、断点续传, 每一块都核对 MD5.

进度的来源是 115 的存储服务 (已收下哪些分块); 本机只在 ``<文件>.upload.json`` 记下是哪一次上传.
上传不检查目标文件夹里有没有同名文件: 115 遇到同名会改名为「名字(1)」, 由调用方先列目录确认.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING

import structlog
from pydantic import BaseModel, ValidationError

from ..api import Rejected, Unreachable
from .api import AlreadyStored, UploadTicket
from .oss import TokenExpired, UploadGone

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

    from .api import TransferApi
    from .oss import OssClient, Part
    from .slots import Lane, Slots

logger = structlog.get_logger()

PART_BYTES = 16 * 1024 * 1024
_MAX_PARTS = 9000
"""存储服务最多收 10,000 块."""
RETRY_WAITS = (2.0, 5.0, 15.0, 45.0, 90.0)
"""同一块连续失败时, 每次重发之前等待的秒数."""


@dataclass(frozen=True, slots=True)
class Uploaded:
    pick_code: str
    reused: bool = False
    """115 已有相同内容, 没有传数据."""
    confirmed: bool = True
    """``False`` 表示合并分块的应答没收到: 文件多半已在 115 上, 调用方须列目录确认."""


class _State(BaseModel):
    size: int
    sha1: str
    folder_id: str
    name: str
    pick_code: str
    upload_id: str
    part_size: int
    finishing: bool = False
    """已经发过合并请求."""


def part_size_for(size: int, smallest: int = PART_BYTES) -> int:
    return max(smallest, -(-size // _MAX_PARTS))


def _read(path: Path, start: int, length: int) -> bytes:
    with path.open("rb") as handle:
        handle.seek(start)
        return handle.read(length)


class Upload:
    def __init__(
        self,
        api: TransferApi,
        oss: OssClient,
        path: Path,
        *,
        folder_id: str,
        name: str,
        sha1: str,
        slots: Slots,
        lane: Lane,
        part_size: int = PART_BYTES,
        on_ready: Callable[[], Awaitable[object]] | None = None,
        on_bytes: Callable[[int], None] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """``on_ready``: 向 115 登记完、传第一块之前等它."""
        self._api = api
        self._oss = oss
        self._path = path
        self._state_path = path.with_name(path.name + ".upload.json")
        self._folder_id = folder_id
        self._name = name
        self._sha1 = sha1.upper()
        self._slots = slots
        self._lane = lane
        self._smallest = part_size
        self._on_ready = on_ready
        self._on_bytes = on_bytes
        self._sleep = sleep

    async def run(self) -> Uploaded:
        size = (await asyncio.to_thread(self._path.stat)).st_size
        state = await asyncio.to_thread(self._load, size)
        if state is not None:
            try:
                return await self._continue(state)
            except UploadGone:
                if state.finishing:
                    return Uploaded(state.pick_code, confirmed=False)
                logger.info("cloud115 upload expired, starting over", name=self._name)
        started = await self._start(size)
        if isinstance(started, AlreadyStored):
            await asyncio.to_thread(self.forget)
            return Uploaded(started.pick_code, reused=True)
        ticket, state = started
        return await self._send(ticket, state, [])

    def forget(self) -> None:
        """丢掉续传信息, 下次从头上传."""
        self._state_path.unlink(missing_ok=True)

    def _load(self, size: int) -> _State | None:
        try:
            state = _State.model_validate_json(self._state_path.read_bytes())
        except OSError, ValidationError:
            return None
        wanted = (size, self._sha1, self._folder_id, self._name)
        return state if (state.size, state.sha1, state.folder_id, state.name) == wanted else None

    def _save(self, state: _State) -> None:
        temp = self._state_path.with_name(self._state_path.name + ".tmp")
        temp.write_text(state.model_dump_json(), encoding="utf-8")
        temp.replace(self._state_path)

    async def _start(self, size: int) -> AlreadyStored | tuple[UploadTicket, _State]:
        async def read_range(start: int, end: int) -> bytes:
            return await asyncio.to_thread(_read, self._path, start, end - start + 1)

        ticket = await self._api.start_upload(
            folder_id=self._folder_id, name=self._name, size=size, sha1=self._sha1, read_range=read_range
        )
        if isinstance(ticket, AlreadyStored):
            return ticket
        upload_id = await self._retry(lambda: self._start_parts(ticket))
        state = _State(
            size=size,
            sha1=self._sha1,
            folder_id=self._folder_id,
            name=self._name,
            pick_code=ticket.pick_code,
            upload_id=upload_id,
            part_size=part_size_for(size, self._smallest),
        )
        await asyncio.to_thread(self._save, state)
        return ticket, state

    async def _start_parts(self, ticket: UploadTicket) -> str:
        return await self._oss.start(ticket.target, await self._api.token())

    async def _continue(self, state: _State) -> Uploaded:
        ticket = await self._api.resume_upload(
            pick_code=state.pick_code, folder_id=state.folder_id, size=state.size, sha1=state.sha1
        )

        async def listed() -> list[Part]:
            return await self._oss.parts(ticket.target, await self._api.token(), state.upload_id)

        parts = await self._retry(listed)
        for index, part in enumerate(parts):
            if (part.number, part.size) != (index + 1, self._length(state, index)):
                raise UploadGone("115 收下的分块与本机的记录对不上")
        return await self._send(ticket, state, parts)

    @staticmethod
    def _length(state: _State, index: int) -> int:
        return max(0, min(state.part_size, state.size - index * state.part_size))

    async def _send(self, ticket: UploadTicket, state: _State, parts: list[Part]) -> Uploaded:
        if self._on_bytes is not None and parts:
            self._on_bytes(sum(part.size for part in parts))
        if self._on_ready is not None:
            await self._on_ready()
        for index in range(len(parts), max(1, -(-state.size // state.part_size))):
            data = await asyncio.to_thread(_read, self._path, index * state.part_size, self._length(state, index))
            if len(data) != self._length(state, index):
                raise Rejected("上传途中本机文件变了")

            async def put(number: int = index + 1, data: bytes = data) -> Part:
                async with self._slots.take(self._lane):
                    return await self._oss.put_part(
                        ticket.target, await self._api.token(), state.upload_id, number, data
                    )

            parts.append(await self._retry(put))
            if self._on_bytes is not None:
                self._on_bytes(len(data))
        await asyncio.to_thread(self._save, state.model_copy(update={"finishing": True}))
        try:
            await self._retry(lambda: self._finish(ticket, state, parts))
        except UploadGone:
            # 前一次合并请求已经生效, 只是应答没收到
            return Uploaded(state.pick_code, confirmed=False)
        await asyncio.to_thread(self.forget)
        return Uploaded(state.pick_code)

    async def _finish(self, ticket: UploadTicket, state: _State, parts: list[Part]) -> None:
        reply = await self._oss.finish(
            ticket.target,
            await self._api.token(),
            state.upload_id,
            parts,
            callback=ticket.callback,
            callback_var=ticket.callback_var,
        )
        try:
            body: object = json.loads(reply)
        except ValueError:
            raise Unreachable("115 登记文件的应答认不出") from None
        if not isinstance(body, dict) or not body.get("state"):
            text = body.get("message") if isinstance(body, dict) else None
            raise Rejected(text if isinstance(text, str) and text else "115 没有登记上传的文件")

    async def _retry[T](self, call: Callable[[], Awaitable[T]]) -> T:
        renewed = False
        for wait in RETRY_WAITS:
            try:
                return await call()
            except TokenExpired:
                if renewed:
                    raise
                renewed = True
                await self._api.token(renew=True)
            except Unreachable as exc:
                logger.info("cloud115 upload interrupted, retrying", name=self._name, error=str(exc), wait_s=wait)
                await self._sleep(wait)
        return await call()
