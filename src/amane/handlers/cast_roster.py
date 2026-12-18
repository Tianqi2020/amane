"""(fork) 处理器取库里已有演员的比对键 (``crawlers/cast_names.py::cast_roster_scope`` 的数据来源), 短时缓存."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..db.repository import Repository

CAST_ROSTER_TTL = 60.0
"""载入一次后复用这么多秒 (一批刮削里每个任务都要, 名单变化不快; 新演员最多晚一分钟才算已有)."""


class CastRosterCache:
    def __init__(self, repo: Repository, ttl: float = CAST_ROSTER_TTL) -> None:
        self._repo = repo
        self._ttl = ttl
        self._keys: dict[str, frozenset[int]] = {}
        self._loaded_at: float | None = None

    async def keys(self) -> dict[str, frozenset[int]]:
        """库里已有演员名 / 别名的比对键 -> 实体 id."""
        now = time.monotonic()
        if self._loaded_at is None or now - self._loaded_at > self._ttl:
            self._keys = await self._repo.actor_match_entities()
            self._loaded_at = now
        return self._keys
