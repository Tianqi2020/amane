"""(fork) 过盾拿到的 clearance 跨重启保留: 数据目录下的 ``solver_clearance.json`` (``net.browser.SolverBackend`` 用).

只对 ``CrawlerProfile.persist_clearance`` 打开的来源 (scope) 存和读, 其余来源只在内存里. 文件内容是 scope → cookie、UA、取得时刻、到期时刻
(都是 unix 秒). **cookie 是凭据**: 只写这一个文件, 不进日志与异常文字.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

if TYPE_CHECKING:
    from collections.abc import Callable, Collection

logger = structlog.get_logger()

CLEARANCE_FILE = "solver_clearance.json"


@dataclass(frozen=True, slots=True)
class StoredClearance:
    cookies: list[dict[str, str]]
    user_agent: str
    obtained_at: float
    expires_at: float | None = None


def _parse(entry: object) -> StoredClearance | None:
    if not isinstance(entry, dict):
        return None
    cookies, user_agent = entry.get("cookies"), entry.get("user_agent")
    obtained, expires = entry.get("obtained_at"), entry.get("expires_at")
    if not (isinstance(cookies, list) and isinstance(user_agent, str) and isinstance(obtained, int | float)):
        return None
    if not all(isinstance(c, dict) and all(isinstance(v, str) for v in c.values()) for c in cookies):
        return None
    return StoredClearance(
        cookies, user_agent, float(obtained), float(expires) if isinstance(expires, int | float) else None
    )


class ClearanceStore:
    def __init__(self, path: Path, scopes: Collection[str], *, wall_clock: Callable[[], float] = time.time) -> None:
        self._path = path
        self._scopes = frozenset(scopes)
        self.wall_clock = wall_clock
        self._entries: dict[str, StoredClearance] = {}

    def wants(self, scope: str) -> bool:
        return scope in self._scopes

    def load(self, max_age_s: float) -> dict[str, tuple[StoredClearance, float]]:
        """还能用的 (没到期、取得不超过 ``max_age_s``) scope → (记录, 已经放了多少秒); 过期和不认识的从文件里去掉."""
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except Exception as exc:  # 读坏了 / 格式不对一律当没有; 只记类型名, 不带内容
            logger.warning("stored clearance unreadable", error=type(exc).__name__)
            return {}
        if not isinstance(data, dict):
            return {}
        now = self.wall_clock()
        found: dict[str, tuple[StoredClearance, float]] = {}
        for scope, entry in data.items():
            stored = _parse(entry)
            if stored is None or not self.wants(scope):
                continue
            age = max(now - stored.obtained_at, 0.0)
            if age < max_age_s and (stored.expires_at is None or now < stored.expires_at):
                found[scope] = (stored, age)
        self._entries = {scope: stored for scope, (stored, _) in found.items()}
        if len(found) != len(data):
            self._write()
        return found

    def save(self, scope: str, cookies: list[dict[str, str]], user_agent: str, expires_at: float | None) -> None:
        if self.wants(scope):
            self._entries[scope] = StoredClearance(cookies, user_agent, self.wall_clock(), expires_at)
            self._write()

    def discard(self, scope: str) -> None:
        if self._entries.pop(scope, None) is not None:
            self._write()

    def _write(self) -> None:
        """整份原子写 (临时文件 + 替换). 失败只记警告: 丢了最坏是重启后重新过一次盾."""
        tmp: Path | None = None
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            # 同目录唯一临时名 (重算子进程也可能写同一份); mkstemp 建的文件只有本用户可读写
            fd, name = tempfile.mkstemp(prefix=self._path.name + ".", suffix=".tmp", dir=self._path.parent)
            tmp = Path(name)
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                json.dump({scope: asdict(stored) for scope, stored in self._entries.items()}, out)
            tmp.replace(self._path)
            tmp = None
        except Exception as exc:  # 存不成不能连带取页失败; 只记类型名 (回溯的局部变量里有 cookie)
            logger.warning("persisting clearance failed", error=type(exc).__name__)
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
