"""(fork, Q501 / Q505) 配对与无人模式的「代次」, 以及配对链接被抢用后的收回.

停机换回旧库会让已撤销的浏览器和已关掉的无人模式复活. 撤销会话、开关无人模式时换一个随机串, 库里 (同一事务) 和
数据目录的标记文件各记一份; 启动时对不上就把无人模式按关、已配对浏览器全部作废. 整个数据目录一起退回查不出.
"""

from __future__ import annotations

import asyncio
import json
import secrets
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final

import structlog

from .. import failures
from ..enums import TaskType
from .support.config_history import config_lock

if TYPE_CHECKING:
    from pathlib import Path

    from ..config.manager import ConfigManager
    from ..db.repository import Repository
    from .ui_session import UiSessionService
    from .unattended import UnattendedService

logger = structlog.get_logger("amane.ui_session")

MARKER_FILE: Final = "access-state.json"


class AccessGeneration:
    def __init__(self, repo: Repository, data_dir: Path) -> None:
        self._repo = repo
        self._path = data_dir / MARKER_FILE
        self._lock = asyncio.Lock()

    def read_marker(self) -> str | None:
        """没有或读不出都是 ``None``."""
        try:
            value = json.loads(self._path.read_text(encoding="utf-8"))["generation"]
        except OSError, ValueError, KeyError, TypeError:
            return None
        return value if isinstance(value, str) else None

    def _write_marker(self, value: str) -> None:
        partial = self._path.with_name(self._path.name + ".tmp")
        try:
            partial.write_text(json.dumps({"generation": value}), encoding="utf-8")
            partial.replace(self._path)
        except OSError as exc:  # 库里已经换了代次: 下次启动按对不上处理 (收紧), 不回滚这次操作
            failures.note(
                "access:marker",
                "配对状态标记文件没写成, 下次启动会要求重新配对",
                exc,
                threshold=1,
                hint="检查数据目录能不能写",
            )

    @asynccontextmanager
    async def change(self) -> AsyncGenerator[str]:
        """给出新代次; 块里把它随这次改动写进库, 出块后写标记文件. 一把锁包住两步, 并发时不交叉."""
        async with self._lock:
            value = secrets.token_hex(16)
            yield value
            self._write_marker(value)

    async def reconcile(self) -> None:
        stored = await self._repo.access_generation()
        if stored is not None and stored == self.read_marker():
            return
        async with self.change() as value:
            sessions, grants = await self._repo.reset_access(value, now=datetime.now(UTC))
        if sessions or grants:
            failures.note(
                "access:restored",
                "库与配对状态标记对不上, 已关掉无人模式并作废全部已配对浏览器",
                "可能换回了旧库, 或只搬了库没带数据目录里的其他文件",
                threshold=1,
                hint="重新配对浏览器即可",
            )


async def load_access(
    generation: AccessGeneration, ui_sessions: UiSessionService, unattended: UnattendedService
) -> None:
    """启动时载入. 核对不成 (库读写不了) 就按没有会话、无人模式关起动."""
    try:
        await generation.reconcile()
    except Exception as exc:
        logger.error("access state not verified, starting without sessions", exc_info=True)
        failures.note("access:verify", "没能核对配对状态, 本次按未配对、无人模式关处理", exc, threshold=1)
        return
    await ui_sessions.load()
    await unattended.load()


async def retract_after_reuse(
    ui_sessions: UiSessionService, unattended: UnattendedService, config: ConfigManager, ids: frozenset[int]
) -> None:
    """配对链接被抢用: 收回那些会话开的无人模式和放行的整理 (两步互不影响)."""
    try:
        await unattended.end_if_opened_by(ids, "nonce_reuse")
    except Exception as exc:
        failures.note("access:retract_unattended", "无人模式没能关掉, 请到设置里手动关", exc, threshold=1)
    if ui_sessions.organize_released_by not in ids:
        return
    try:
        async with config_lock(config):
            held = list(config.hot.worker.held_types)
            if TaskType.ORGANIZE not in held:
                config.update({"worker": {"held_types": [str(t) for t in [*held, TaskType.ORGANIZE]]}})
                logger.warning("organize held again after pairing link reuse")
    except Exception as exc:
        failures.note("access:retract_organize", "整理没能重新挡上, 请到任务页手动暂停", exc, threshold=1)
