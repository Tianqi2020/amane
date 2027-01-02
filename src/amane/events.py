"""EventBus 供 scheduler 与 api 共用 (避免 api↔scheduler 环依赖)."""

import asyncio
import json
from collections.abc import Awaitable, Callable, Iterable
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING

import structlog

if TYPE_CHECKING:
    from fastapi import WebSocket

logger = structlog.get_logger()


class EventType(StrEnum):
    TASK_STARTED = "task.started"
    TASK_PROGRESS = "task.progress"
    TASK_COMPLETED = "task.completed"
    TASK_FAILED = "task.failed"
    TASK_GROUP_UPDATED = "task_group.updated"
    FILE_DISCOVERED = "file.discovered"
    FILE_REMOVED = "file.removed"
    LOG = "log"


@dataclass
class Event:
    type: EventType
    data: dict = field(default_factory=dict)
    timestamp: str = field(default_factory=lambda: datetime.now(UTC).isoformat())


class EventBus:
    """失效连接在发送失败时移除. 序列化失败不得据此踢掉全部客户端."""

    def __init__(self) -> None:
        self._connections: list[WebSocket] = []

    @property
    def connection_count(self) -> int:
        return len(self._connections)

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self._connections.append(ws)

    def disconnect(self, ws: WebSocket) -> None:
        if ws in self._connections:
            self._connections.remove(ws)

    async def close_all(self) -> None:
        """主动断开全部客户端, 避免 graceful shutdown 被常驻 WS 拖死."""
        connections = list(self._connections)
        self._connections.clear()
        for ws in connections:
            with suppress(Exception):
                await ws.close()

    async def broadcast(self, event: Event) -> None:
        """序列化失败不得判定连接已死: 否则一条坏 event 会静默踢掉全部客户端, 且 TCP 未断、无 onclose."""
        try:
            payload = asdict(event)
            # 失败则丢弃该 event, 保留所有连接
            json.dumps(payload)
        except TypeError, ValueError:
            logger.warning("dropping non-serializable event", event_type=str(event.type), exc_info=True)
            return

        dead: list[WebSocket] = []
        for ws in list(self._connections):  # (fork) 发送期间列表会变
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.disconnect(ws)  # (fork) 别处可能已经移掉了

    async def emit(self, event_type: EventType, data: dict | None = None) -> None:
        event = Event(type=event_type, data=data or {})
        await self.broadcast(event)


# 同一批分组计数变化的合并窗口. 一次大批量任务每秒可完成十几条, 逐条推送会淹没前端与 WebSocket.
GROUP_UPDATE_INTERVAL = 1.5


class TaskGroupUpdateThrottle:
    """分组计数变化的合并节流.

    任务起止时 ``mark(group_id)`` 只登记; 窗口 (默认 1.5 秒) 到点后把期间变化过的组合成一条
    ``task_group.updated`` (``group_ids``, 给了 ``pending`` 时另带 ``pending_task_types``) 广播, 同一组每窗口至多出现一次. 落地前先调 ``before_emit``
    (用来校正组的缓存状态), 它出错不影响广播.
    """

    def __init__(
        self,
        bus: EventBus,
        *,
        interval: float = GROUP_UPDATE_INTERVAL,
        before_emit: Callable[[list[int]], Awaitable[None]] | None = None,
        pending: Callable[[list[int]], Awaitable[dict[int, list[str]]]] | None = None,  # (fork)
    ) -> None:
        self._bus = bus
        self._interval = interval
        self._before_emit = before_emit
        self._pending_types = pending  # (fork) 各组还没做完的任务类型
        self._pending: set[int] = set()
        self._flusher: asyncio.Task[None] | None = None
        self._flushing = False

    def mark(self, group_id: int | None) -> None:
        if group_id is None:
            return
        self._pending.add(group_id)
        if self._flusher is None or self._flusher.done():
            self._flusher = asyncio.create_task(self._flush_loop())

    def mark_many(self, group_ids: Iterable[int | None]) -> None:
        for group_id in group_ids:
            self.mark(group_id)

    async def _flush_loop(self) -> None:
        while self._pending:
            await asyncio.sleep(self._interval)
            await self._flush()

    async def _flush(self) -> None:
        ids = sorted(self._pending)
        self._pending.clear()
        if not ids:
            return
        self._flushing = True
        try:
            if self._before_emit is not None:
                try:
                    await self._before_emit(ids)
                except Exception:
                    logger.warning("task group status refresh failed", exc_info=True)
            data: dict[str, object] = {"group_ids": ids}
            if self._pending_types is not None:  # (fork) 前端据此等相关类型做完才重取现算的列表
                try:
                    found = await self._pending_types(ids)
                    data["pending_task_types"] = {str(gid): types for gid, types in found.items()}
                except Exception:
                    logger.warning("task group pending types check failed", exc_info=True)
            await self._bus.emit(EventType.TASK_GROUP_UPDATED, data)
        finally:
            self._flushing = False

    async def aclose(self, *, flush: bool = False) -> None:
        """取消尚未触发的窗口 (关停时调用). ``flush=True`` 先把登记中的变化立即推出去, 否则丢弃."""
        flusher = self._flusher
        if flusher is not None and not flusher.done():
            if not self._flushing:
                flusher.cancel()
            # 正在落地的一轮不打断 (半途取消会弄坏数据库会话), 等它自然结束.
            with suppress(asyncio.CancelledError):
                await flusher
        if flush:
            await self._flush()
        else:
            self._pending.clear()
