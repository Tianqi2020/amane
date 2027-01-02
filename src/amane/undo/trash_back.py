"""(fork) 先进回收目录再删库行的记录: 放回库行之前把文件搬回原路径.

记录的 ``payload["moved"]`` 是 ``[[原路径, 回收目录里的路径], ...]``. 搬回从不覆盖; 搬不回的逐个说明原因和现在在哪,
对应的库行不放回.

(Q305) 放回这样一条记录生成的新记录带 ``payload["retrash"]`` (同样的对): 撤销这次放回时文件挪回回收目录的原位置,
生成的记录又带 ``moved``, 可以来回. 挪不进去的, 对应的库行不撤. 搬空的批次目录随手清掉.
"""

import os
from collections.abc import Sequence
from contextlib import suppress
from datetime import datetime
from pathlib import Path

from .. import failures
from ..library import fsops
from ..library.recycle import BATCH_MANIFEST_NAME, TrashBatchKind, TrashBatchManifest, discard_if_unused
from ..library.rules import TRASH_DIRNAME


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
            continue
        _prune_batch(source)
    return failed


def move_away(moves: Sequence[Sequence[str]]) -> dict[str, str]:
    """(Q305) ``move_back`` 的反向: 原位的挪回回收目录里的原位置, 返回没挪成的 ``{原路径: 原因}``. 从不覆盖;
    已经在回收目录里的算挪成."""
    failed: dict[str, str] = {}
    for original, stored in moves:
        source, target = Path(original), Path(stored)
        if not os.path.lexists(source):
            if not os.path.lexists(target):
                failed[original] = f"原位和回收目录里都没有, 或所在的盘没接上: {original}"
            continue
        if os.path.lexists(target):
            failed[original] = f"回收目录里已有同名项, 没有覆盖; 文件仍在 {original}"
            continue
        try:
            fsops.mkdir(target.parent)
            if (batch := _batch_dir(target)) and not (batch / BATCH_MANIFEST_NAME).is_file():  # 没清单回收站认不出
                manifest = TrashBatchManifest(kind=TrashBatchKind.DELETE, started_at=datetime.now().astimezone())
                (batch / BATCH_MANIFEST_NAME).write_text(manifest.model_dump_json(), encoding="utf-8")
            fsops.move(source, target, mover=fsops.raw_move)
        except OSError as exc:
            failed[original] = f"挪不进回收目录 ({failures.reason_of(exc)}), 文件仍在 {original}"
    return failed


def _batch_dir(stored: Path) -> Path | None:
    parts = stored.parts
    if TRASH_DIRNAME not in parts:
        return None
    index = parts.index(TRASH_DIRNAME) + 1
    return Path(*parts[: index + 1]) if index < len(parts) - 1 else None


def _prune_batch(stored: Path) -> None:
    """搬走 ``stored`` 之后: 批次里空下来的目录删掉, 只剩清单的批次整个清掉 (有别的内容的一概不动)."""
    if (batch := _batch_dir(stored)) is None:
        return
    for parent in stored.parents:
        if parent == batch:
            break
        with suppress(OSError):
            parent.rmdir()  # 非空时报错, 留着
    discard_if_unused(batch)


def why_absent(path: str, failed: dict[str, str]) -> str | None:
    """这个文件行不该放回的原因 (自己或所在目录没搬回来, 或原位没有文件)."""
    for candidate in (Path(path), *Path(path).parents):
        if reason := failed.get(str(candidate)):
            return reason
    return None if os.path.lexists(path) else "文件不在原位, 记录没有放回"
