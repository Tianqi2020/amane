"""(fork) 设置改动的审计记录: 改了哪些字段 (只记字段路径, 不记任何值).

12-18 一次部分更新冲掉了登录 cookie, 当时没有留下是谁改了什么. 现在每次落盘的设置改动记一条 INFO ``settings changed``:
``paths`` 是改动的叶子字段路径 (列表算一个叶子, ``dict`` 逐键展开), 站点名等键名照记; 密钥、cookie、地址、环境变量等一律不带值 ——
路径本身就够回答「改了哪些字段」, 值是否敏感不必逐字段判断, 一律不记; 数量大时只列前 ``MAX_PATHS`` 条并给出总数.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import structlog

logger = structlog.get_logger()

MAX_PATHS = 60


def changed_paths(old: Mapping[str, Any], new: Mapping[str, Any], prefix: str = "") -> list[str]:
    """两份设置转储之间值不同的叶子路径 (排序)."""
    out: list[str] = []
    for key in sorted(set(old) | set(new)):
        path = f"{prefix}.{key}" if prefix else str(key)
        before, after = old.get(key), new.get(key)
        if isinstance(before, Mapping) and isinstance(after, Mapping):
            out.extend(changed_paths(before, after, path))
        elif before != after:
            out.append(path)
    return out


def log_settings_change(old: Mapping[str, Any], new: Mapping[str, Any], *, source: str = "") -> list[str]:
    paths = changed_paths(old, new)
    if paths:
        logger.info(
            "settings changed",
            count=len(paths),
            paths=paths[:MAX_PATHS],
            truncated=len(paths) > MAX_PATHS,
            source=source or None,
        )
    return paths
