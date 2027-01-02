"""各来源最近一次的登录 / 密钥观察与最近几次检查记录 (进程内, 落盘到数据目录下的 ``connection-status.json``).

只存状态码与时间, 不存 cookie / 密钥 / 账号, 也不存页面内容; ``detail`` 只放固定的类别字符串 (标记串、失败类别).
来源有四类: 刮削取到的页面里认出的登录标记 (``trigger=page``)、定时检查与手动测试登录 (``scheduled`` / ``manual``)、
登录窗口登录成功 (``login``, 窗口用与测试登录同一套标记判定已登录)、需要密钥的来源的请求结果 (``request``: 密钥被站点拒绝 / 请求成功).

同一来源连续的页面观察不逐条记: 状态变了、或距上一条记录满 ``HISTORY_GAP_S`` 才追加一条, 免得一次批量刮削把「最近几次」刷满.
"""

from __future__ import annotations

import json
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog

from .. import failures  # (fork)
from ..utils.replace import write_via_unique_tmp  # (fork)

if TYPE_CHECKING:
    from ..net.errors import SourceError

logger = structlog.get_logger()

HISTORY_LEN = 5
HISTORY_GAP_S = 1800.0
PAGE_MERGE_S = 30.0
FILE_NAME = "connection-status.json"

# 状态码 (登录类)
LOGGED_IN = "logged_in"
LOGGED_OUT = "logged_out"
UNKNOWN = "unknown"
# 状态码 (密钥类)
KEY_OK = "key_ok"
KEY_INVALID = "key_invalid"

TRIGGER_PAGE = "page"
TRIGGER_SCHEDULED = "scheduled"
TRIGGER_MANUAL = "manual"
TRIGGER_REQUEST = "request"
TRIGGER_LOGIN = "login"  # (fork) 登录窗口登录成功


@dataclass(frozen=True, slots=True)
class Observation:
    at: float
    trigger: str
    state: str
    detail: str | None = None


class ConnectionLog:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()  # (fork) Q412: 取快照与落盘作一段, 旧快照不会后落盘
        self._latest: dict[str, Observation] = {}
        self._last_logged_in: dict[str, float] = {}
        self._history: dict[str, deque[Observation]] = {}
        self._had_cookie: set[str] = set()
        self._path: Path | None = None

    # -- 写入 ------------------------------------------------------------------

    def observe(
        self, site: str, trigger: str, state: str, detail: str | None = None, *, at: float | None = None
    ) -> None:
        stamp = time.time() if at is None else at
        obs = Observation(stamp, trigger, state, detail)
        dirty = False
        with self._lock:
            previous = self._latest.get(site)
            self._latest[site] = obs
            if state in (LOGGED_IN, KEY_OK):
                self._last_logged_in[site] = stamp
            history = self._history.setdefault(site, deque(maxlen=HISTORY_LEN))
            last = history[0] if history else None
            changed = previous is None or previous.state != state
            # 页面 / 请求观察量大: 状态没变且离上一条记录不到半小时就不再追加; 定时检查与手动测试总是记.
            noisy = trigger in (TRIGGER_PAGE, TRIGGER_REQUEST)
            if not noisy or changed or last is None or stamp - last.at >= HISTORY_GAP_S:
                if (
                    not noisy
                    and last is not None
                    and last.trigger == TRIGGER_PAGE
                    and last.state == state
                    and stamp - last.at <= PAGE_MERGE_S
                ):
                    history.popleft()  # 检查请求自己取的页面也会被当成页面观察记一条: 合并成一条检查记录
                history.appendleft(obs)
                dirty = True
        if dirty:
            self._save()

    def note_cookie_present(self, site: str) -> None:
        """记下该站配过登录 cookie: 之后 cookie 没了就是「丢失」, 而不是「从没配过」."""
        with self._lock:
            if site in self._had_cookie:
                return
            self._had_cookie.add(site)
        self._save()

    def forget_failure(self, site: str) -> None:
        """(fork) 换了新 cookie: 之前没登录上的观察说的是旧 cookie, 不再当现状 (历史保留)."""
        with self._lock:
            latest = self._latest.get(site)
            if latest is None or latest.state != LOGGED_OUT:  # 接口密钥的结论与 cookie 无关, 「未知」本来就不当未登录
                return
            del self._latest[site]
        self._save()

    # -- 读取 ------------------------------------------------------------------

    def latest(self, site: str) -> Observation | None:
        with self._lock:
            return self._latest.get(site)

    def last_ok_at(self, site: str) -> float | None:
        with self._lock:
            return self._last_logged_in.get(site)

    def history(self, site: str) -> list[Observation]:
        with self._lock:
            return list(self._history.get(site, ()))

    def had_cookie(self, site: str) -> bool:
        with self._lock:
            return site in self._had_cookie

    def reset(self) -> None:
        """测试用: 清空全部记录并解除落盘绑定."""
        with self._lock:
            self._latest.clear()
            self._last_logged_in.clear()
            self._history.clear()
            self._had_cookie.clear()
            self._path = None

    # -- 落盘 ------------------------------------------------------------------

    def bind(self, data_dir: Path) -> None:
        """绑定数据目录并读回上次的记录 (坏文件按没有处理)."""
        path = data_dir / FILE_NAME
        with self._lock:
            self._path = path
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            latest = {k: _obs(v) for k, v in raw.get("latest", {}).items()}
            history = {k: deque((_obs(x) for x in v), maxlen=HISTORY_LEN) for k, v in raw.get("history", {}).items()}
            ok_at = {k: float(v) for k, v in raw.get("last_ok_at", {}).items()}
            had = {str(x) for x in raw.get("had_cookie", [])}
        except FileNotFoundError:
            return
        except (OSError, ValueError, TypeError, AttributeError, KeyError) as exc:
            logger.warning("connection status file unreadable, ignored", path=path.name, exc_info=True)
            failures.note(  # (fork)
                "connection_state",
                "连接状态文件读不出, 「曾登录过」的记录丢了, 掉登录可能不再提醒",
                exc,
                threshold=1,
                hint="请到「设置 › 账号与密钥」页确认各站登录状态",
            )
            return
        with self._lock:
            for site, obs in latest.items():
                self._latest.setdefault(site, obs)
            for site, items in history.items():
                self._history.setdefault(site, items)
            for site, stamp in ok_at.items():
                self._last_logged_in.setdefault(site, stamp)
            self._had_cookie |= had

    def _save(self) -> None:
        with self._write_lock:  # (fork) Q412
            with self._lock:
                path = self._path
                if path is None:
                    return
                payload = {
                    "latest": {k: _dump(v) for k, v in self._latest.items()},
                    "history": {k: [_dump(x) for x in v] for k, v in self._history.items()},
                    "last_ok_at": dict(self._last_logged_in),
                    "had_cookie": sorted(self._had_cookie),
                }
            try:
                write_via_unique_tmp(path, json.dumps(payload).encode("utf-8"))
            except OSError as exc:
                logger.warning("connection status not saved", error=type(exc).__name__)


def _dump(obs: Observation) -> dict[str, object]:
    return {"at": obs.at, "trigger": obs.trigger, "state": obs.state, "detail": obs.detail}


def _obs(raw: Any) -> Observation:
    detail = raw.get("detail")
    return Observation(float(raw["at"]), str(raw["trigger"]), str(raw["state"]), str(detail) if detail else None)


_LOG = ConnectionLog()

KEY_REJECTED_STATUSES = frozenset({401, 403})


def note_key_failure(site: str, exc: SourceError) -> None:
    """需要密钥的来源的请求失败: 站点用 401 / 403 拒绝才记「密钥无效」; 其余失败 (网络、限速、服务端错误) 不说明密钥有没有问题."""
    status = exc.http_status
    if status in KEY_REJECTED_STATUSES:
        _LOG.observe(site, TRIGGER_REQUEST, KEY_INVALID, f"http_{status}")


def connection_log() -> ConnectionLog:
    return _LOG
