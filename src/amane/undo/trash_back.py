"""(fork) 先进回收目录再删库行的记录: 放回库行之前把文件搬回原路径.

记录的 ``payload["moved"]`` 是 ``[[原路径, 回收目录里的路径], ...]``. 搬回从不覆盖; 搬不回的逐个说明原因和现在在哪,
对应的库行不放回.
"""

import os
from collections.abc import Sequence
from pathlib import Path

from .. import failures
from ..library import fsops


def move_back(moves: Sequence[Sequence[str]]) -> dict[str, str]:
    """返回没搬回来的 ``{原路径: 原因}``. 已经在原位的 (上次搬过、用户自己搬回) 算搬回."""
    failed: dict[str, str] = {}
    for original, stored in moves:
        source, target = Path(stored), Path(original)
        if not os.path.lexists(source):
            if not os.path.lexists(target):
                failed[original] = f"回收目录里没有了, 或所在的盘没接上: {stored}"
            continue
        if os.path.lexists(target):
            failed[original] = f"原位置已有别的文件, 没有覆盖; 原来的文件在 {stored}"
            continue
        try:
            fsops.mkdir(target.parent)
            fsops.move(source, target, mover=fsops.raw_move)
        except OSError as exc:
            failed[original] = f"搬不回原位 ({failures.reason_of(exc)}), 文件在 {stored}"
    return failed


def why_absent(path: str, failed: dict[str, str]) -> str | None:
    """这个文件行不该放回的原因 (自己或所在目录没搬回来, 或原位没有文件)."""
    for candidate in (Path(path), *Path(path).parents):
        if reason := failed.get(str(candidate)):
            return reason
    return None if os.path.lexists(path) else "文件不在原位, 记录没有放回"
