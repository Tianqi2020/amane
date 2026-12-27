"""(fork) 暂时失败按退避自动重试的三档 (清单 E-15). 单独成一个模块: 兜底补抓、演员头像补下与「暂时找不到」共用."""

from __future__ import annotations

from datetime import timedelta

__all__ = ["BACKOFF"]

BACKOFF: tuple[timedelta, ...] = (timedelta(hours=1), timedelta(hours=6), timedelta(hours=24))
"""第 n 次自动重试 (n 从 0 起) 要等多久."""
