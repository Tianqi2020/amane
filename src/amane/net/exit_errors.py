"""(fork) 代理池专用的错误类型. 单独成文件: ``http.py`` 与 ``proxy_pool.py`` 互相引用, 放哪边都会循环导入."""

from __future__ import annotations

from .errors import RequestError


class ExitsUnavailable(RequestError):
    """池里的出口全部冷却 (``exits_cooling``) 或不可达 (``exits_down``), 一个请求也没发出. ``WebClient._send`` 原样抛给上层, 不重试."""
