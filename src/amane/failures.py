"""(fork) 出错了要往外说: 接住错误的地方记一笔, 用户在告警栏看得到.

- ``note`` / ``ok``: 会自己再试的动作 (后台循环、状态文件写入). 同一件事连续失败满 ``threshold`` 次进告警栏, 成功一次自动消失.
- ``lost``: 补不回来的损失 (追加的观测记录). 累计条数进告警栏, 重启才清.

告警按 ``key`` 去重: 同一件事只占一条, 不刷屏. 没绑定告警栏时 (命令行、测试) 只计数. 日志仍由调用处照常记.
"""

from __future__ import annotations

import re
import time
from contextlib import AbstractContextManager, contextmanager
from typing import TYPE_CHECKING

from .secret_scrub import redact_text, scrub_text
from .transient import network_reason
from .write_errors import disk_reason

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Generator

    from .app.alerts import AlertBoard

CODE_BACKGROUND_FAILURE = "background_failure"
"""告警代码: ``params = {"title": 什么事, "reason": 原因, "hint": 自不自动再试、要不要用户做什么}``."""

THRESHOLD = 3
AUTO_RETRY = "会自动再试; 一直不消失请看日志"
NEXT_START = "下次启动时再试; 一直不消失请看日志"
_REASON_MAX = 200
_MILESTONES = frozenset({1, 2, 5, 10, 20, 50})

_board: AlertBoard | None = None
_counts: dict[str, int] = {}
_last: dict[str, float] = {}
"""带时间窗的键上次失败的时刻."""
_items: dict[str, dict[str, str]] = {}
"""合并告警: 组 -> {对象: 明细行}."""
_retries: dict[str, Callable[[], Awaitable[None]]] = {}
"""带「再试一次」按钮的告警: 键 -> 重做的动作."""
_DETAIL_LINES = 100


def bind(board: AlertBoard | None) -> None:
    """接上告警栏 (启动时一次); 计数清零."""
    global _board  # noqa: PLW0603 启动时绑定一次的告警栏, 各处后台代码拿不到注入
    _board = board
    _counts.clear()
    _last.clear()
    _items.clear()
    _retries.clear()


def retry_action(key: str) -> Callable[[], Awaitable[None]] | None:
    return _retries.get(key)


def reason_of(error: BaseException | str) -> str:
    if isinstance(error, str):
        text = error
    elif reason := disk_reason(error):
        text = reason
    else:
        text = f"{type(error).__name__}: {error}"
        if isinstance(error, OSError) and (network := network_reason(error)):  # 只给类名让人以为是磁盘
            text = f"{network} ({text})"
    return redact_text(scrub_text(text))[:_REASON_MAX]


def _show(key: str, severity: str, title: str, reason: str, hint: str, **extra: str) -> None:
    if _board is not None:
        _board.raise_alert(
            f"{CODE_BACKGROUND_FAILURE}:{key}",
            CODE_BACKGROUND_FAILURE,
            "error" if severity == "error" else "warning",
            title=title,
            reason=reason,
            hint=hint,
            **extra,
        )


def note(
    key: str,
    title: str,
    error: BaseException | str,
    *,
    threshold: int = THRESHOLD,
    hint: str = AUTO_RETRY,
    window: float | None = None,
    retry: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """``key`` 这件事又失败了一次. ``window`` 给没有「做成了」信号的事: 离上次失败超过这么多秒就重新数."""
    if window is not None:
        now = time.monotonic()
        if now - _last.get(key, now) > window:
            _counts.pop(key, None)
        _last[key] = now
    count = _counts.get(key, 0) + 1
    _counts[key] = count
    if count >= threshold:
        extra: dict[str, str] = {}
        if retry is not None:
            _retries[key] = retry
            extra["retry"] = key
        _show(key, "warning", title, reason_of(error), hint, **extra)


def ok(key: str) -> None:
    """``key`` 这件事这次做成了: 计数清零, 告警消失."""
    _retries.pop(key, None)
    if _counts.pop(key, None) is not None and _board is not None:
        _board.clear(f"{CODE_BACKGROUND_FAILURE}:{key}")


def notice(code: str, **params: str) -> None:
    """文案在界面按 ``code`` 本地化的一次性提示; 键沿用本模块前缀, 「知道了」照样撤得掉."""
    if _board is not None:
        _board.raise_alert(f"{CODE_BACKGROUND_FAILURE}:{code}", code, "warning", **params)


def item(group: str, ident: object, title: str, detail: str, *, hint: str) -> None:
    """同一类、每个对象一件的事合成一条: ``title`` 里的 ``{n}`` 是件数, 明细点开看."""
    entries = _items.setdefault(group, {})
    entries[str(ident)] = reason_of(detail)
    _show_group(group, title, hint)


def item_ok(group: str, ident: object) -> None:
    entries = _items.get(group)
    if entries is None or entries.pop(str(ident), None) is None:
        return
    if not entries:
        _items.pop(group)
        if _board is not None:
            _board.clear(f"{CODE_BACKGROUND_FAILURE}:{group}")
        return
    shown = next((a for a in _board.items() if a.key == f"{CODE_BACKGROUND_FAILURE}:{group}"), None) if _board else None
    if shown is not None:
        title = re.sub(r"\d+", "{n}", shown.params["title"], count=1)
        _show_group(group, title, shown.params["hint"])


def _show_group(group: str, title: str, hint: str) -> None:
    lines = list(_items[group].values())
    _show(
        group,
        "warning",
        title.replace("{n}", str(len(lines))),
        lines[-1],
        hint,
        details="\n".join(lines[-_DETAIL_LINES:]),
    )


def dismiss(alert_key: str) -> bool:
    """用户点「知道了」: 撤掉这一条并清零. 只认本模块的告警."""
    prefix = f"{CODE_BACKGROUND_FAILURE}:"
    if _board is None or not alert_key.startswith(prefix):
        return False
    key = alert_key.removeprefix(prefix)
    _counts.pop(key, None)
    _items.pop(key, None)
    return _board.clear(alert_key)


def lost(key: str, title: str, error: BaseException | str, *, count: int = 1) -> None:
    """``count`` 条记录没写下来, 之后补不回来."""
    before = _counts.get(key, 0)
    total = before + count
    _counts[key] = total
    # 条数每变一次就广播会刷屏: 头几次、几个整数关口和每过一百条更新一次.
    if before == 0 or total in _MILESTONES or before // 100 != total // 100:
        _show(key, "error", title, f"累计 {total} 条, 最近一次: {reason_of(error)}", "丢掉的记录补不回来; 请检查数据盘")


@contextmanager
def watch(
    key: str,
    title: str,
    *,
    threshold: int = THRESHOLD,
    hint: str = AUTO_RETRY,
    retry: Callable[[], Awaitable[None]] | None = None,
) -> Generator[None]:
    """包住一件事: 抛了记一次 (异常照常往外抛), 做成了清掉."""
    try:
        yield
    except Exception as exc:
        note(key, title, exc, threshold=threshold, hint=hint, retry=retry)
        raise
    ok(key)


def startup(key: str, title: str) -> AbstractContextManager[None]:
    """启动时的一次性步骤: 失败一次就进告警栏."""
    return watch(f"startup:{key}", title, threshold=1, hint=NEXT_START)
