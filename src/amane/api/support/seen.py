"""(fork) 批量操作只处理用户看到的那一批: 看的时候给一个清单版本, 执行时带回; 清单变了就什么都不做."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable

from fastapi import HTTPException

STALE = "清单在你看过之后变了, 请看过新清单再操作"


def digest(keys: Iterable[object]) -> str:
    return hashlib.sha256("\n".join(sorted(map(str, keys))).encode()).hexdigest()[:16]


def require_seen(seen: str | None, keys: Iterable[object]) -> None:
    """没带版本 422 (不按「全部」执行), 版本对不上 409."""
    if seen is None:
        raise HTTPException(status_code=422, detail="要带上看到的清单版本 (seen)")
    if seen != digest(keys):
        raise HTTPException(status_code=409, detail=STALE)
