"""(fork) 模块常数对应的设置值 (清单 E-21): 应用运行时现读设置, 单独调用 (没有挂设置) 时用模块里的常数.

模块级可变全局 ``_source`` 是代码规范「禁止全局变量」的例外, 理由同 ``aggregate/tunables``; 只有 ``bind`` 写它."""

from __future__ import annotations

from collections.abc import Callable
from typing import cast

__all__ = ["bind", "live"]

_source: Callable[[], object] | None = None


def bind(source: Callable[[], object] | None) -> None:
    global _source  # noqa: PLW0603 启动时绑定一次的设置来源
    _source = source


def live[T](path: str, constant: T) -> T:
    """``path`` (如 ``network.archive_min_interval_seconds``) 现在的设置值; 没有挂设置时是 ``constant``."""
    if _source is None:
        return constant
    value: object = _source()
    for part in path.split("."):
        value = getattr(value, part)
    return cast("T", value)
