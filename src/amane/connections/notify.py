"""(fork) 登录与连接状态变了时通知界面立即重新取状态页, 不等前端的定时轮询.

做法与告警栏相同 (``app/alerts.py::broadcast_changes``): 广播一条 ``log`` 事件, ``data.type == "connections.changed"``,
不带 ``message``; 前端 (``web/src/lib/connection-signals.ts``) 据此让状态页的查询失效, 并且不把它当成日志列出.
目前在登录窗口登录成功、状态已写好之后发出 (站点与论坛); 设置保存另有 ``config.updated``, 前端同样据此刷新.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..events import Event, EventType

if TYPE_CHECKING:
    from ..events import EventBus

CONNECTIONS_CHANGED = "connections.changed"


async def announce_connections_changed(bus: EventBus) -> None:
    await bus.broadcast(Event(type=EventType.LOG, data={"type": CONNECTIONS_CHANGED}))
