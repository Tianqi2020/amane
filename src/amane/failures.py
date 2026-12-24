"""(fork) 出错了要往外说: 接住错误的地方记一笔, 用户在告警栏看得到.

- ``note`` / ``ok``: 会自己再试的动作 (后台循环、状态文件写入). 同一件事连续失败满 ``threshold`` 次进告警栏, 成功一次自动消失.
- ``lost``: 补不回来的损失 (追加的观测记录). 累计条数进告警栏, 重启才清.

告警按 ``key`` 去重: 同一件事只占一条, 不刷屏. 没绑定告警栏时 (命令行、测试) 只计数. 日志仍由调用处照常记.
"""

from __future__ import annotations

from contextlib import AbstractContextManager, contextmanager
from typing import TYPE_CHECKING

from .secret_scrub import redact_text, scrub_text
from .write_errors import disk_reason

if TYPE_CHECKING:
    from collections.abc import Generator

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


def bind(board: AlertBoard | None) -> None:
    """接上告警栏 (启动时一次); 计数清零."""
    global _board
    _board = board
    _counts.clear()


def reason_of(error: BaseException | str) -> str:
    text = error if isinstance(error, str) else disk_reason(error) or f"{type(error).__name__}: {error}"
    return redact_text(scrub_text(text))[:_REASON_MAX]


def _show(key: str, severity: str, title: str, reason: str, hint: str) -> None:
    if _board is not None:
        _board.raise_alert(
            f"{CODE_BACKGROUND_FAILURE}:{key}",
            CODE_BACKGROUND_FAILURE,
            "error" if severity == "error" else "warning",
            title=title,
            reason=reason,
            hint=hint,
        )


def note(
    key: str, title: str, error: BaseException | str, *, threshold: int = THRESHOLD, hint: str = AUTO_RETRY
) -> None:
    """``key`` 这件事又失败了一次."""
    count = _counts.get(key, 0) + 1
    _counts[key] = count
    if count >= threshold:
        _show(key, "warning", title, reason_of(error), hint)


def ok(key: str) -> None:
    """``key`` 这件事这次做成了: 计数清零, 告警消失."""
    if _counts.pop(key, None) is not None and _board is not None:
        _board.clear(f"{CODE_BACKGROUND_FAILURE}:{key}")


def lost(key: str, title: str, error: BaseException | str, *, count: int = 1) -> None:
    """``count`` 条记录没写下来, 之后补不回来."""
    before = _counts.get(key, 0)
    total = before + count
    _counts[key] = total
    # 条数每变一次就广播会刷屏: 头几次、几个整数关口和每过一百条更新一次.
    if before == 0 or total in _MILESTONES or before // 100 != total // 100:
        _show(key, "error", title, f"累计 {total} 条, 最近一次: {reason_of(error)}", "丢掉的记录补不回来; 请检查数据盘")


@contextmanager
def watch(key: str, title: str, *, threshold: int = THRESHOLD, hint: str = AUTO_RETRY) -> Generator[None]:
    """包住一件事: 抛了记一次 (异常照常往外抛), 做成了清掉."""
    try:
        yield
    except Exception as exc:
        note(key, title, exc, threshold=threshold, hint=hint)
        raise
    ok(key)


def startup(key: str, title: str) -> AbstractContextManager[None]:
    """启动时的一次性步骤: 失败一次就进告警栏."""
    return watch(f"startup:{key}", title, threshold=1, hint=NEXT_START)
