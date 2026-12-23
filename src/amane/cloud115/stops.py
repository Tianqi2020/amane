"""后台传输 (重新打包、上传、取回) 自己停下的原因, 与开始之前的共同检查."""

from __future__ import annotations

import asyncio
import shutil
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from ..config.manager import DiscardPackKind
from ..library.rar import RarError, locate_rar
from ..utils.path import path_is_under, resolved_path

if TYPE_CHECKING:
    from ..config import HotSettings
    from ..db.repository import Repository

_GB = 1024**3
KEEP_FREE = 5 * _GB
"""本机硬盘至少留这么多."""


REPACK_FOLDER = "amane-repack"
TRANSFER_FOLDER = "amane-transfer"
WORK_FOLDERS = (REPACK_FOLDER, TRANSFER_FOLDER)
"""临时文件夹里各种用途各自的子文件夹."""


class Cloud115PauseReason(StrEnum):
    TRIAL_DONE = "trial_done"
    """试做的几份做完了, 等用户看过."""
    NOT_LOGGED_IN = "not_logged_in"
    LOGIN_LOST = "login_lost"
    THROTTLED = "throttled"
    UNREACHABLE = "unreachable"
    TOO_MANY_REJECTED = "too_many_rejected"
    NO_PASSWORD = "no_password"
    KEY_NOT_EXPORTED = "key_not_exported"
    NO_RAR = "no_rar"
    NO_LINE = "no_line"
    """专用线路起不来."""
    BAD_FOLDER = "bad_folder"
    HOLDS_UNKNOWN = "holds_unknown"
    CLOUD_FULL = "cloud_full"
    DISK_FULL = "disk_full"
    FAILED = "failed"
    """程序出错, 详见日志."""


class NotReady(Exception):
    """现在不能开始."""

    def __init__(self, reason: Cloud115PauseReason, text: str) -> None:
        self.reason = reason
        super().__init__(text)


def check_rar(hot: HotSettings) -> None:
    try:
        locate_rar(hot.discard.rar_path)
    except RarError as exc:
        raise NotReady(Cloud115PauseReason.NO_RAR, str(exc)) from None


async def check_key(repo: Repository, hot: HotSettings, kind: DiscardPackKind) -> None:
    """这种包设了密码, 且所用的钥匙导出过: 钥匙丢了, 传上去的包就再也打不开."""
    key_id = hot.discard.key_id_for(hot.discard.password_for(kind))
    if key_id is None:
        raise NotReady(
            Cloud115PauseReason.NO_PASSWORD, "还没设置压缩包的密码: 先在「设置 → 弃置与回收站」里填好默认密码"
        )
    if key_id not in await repo.exported_keys():
        raise NotReady(
            Cloud115PauseReason.KEY_NOT_EXPORTED,
            "现在用的钥匙还没导出过: 先在「设置 → 弃置与回收站」里导出一份钥匙表收好",
        )


async def work_folder(repo: Repository, hot: HotSettings, data_dir: Path, name: str) -> Path:
    """本机临时文件夹 (设置里没填就在数据文件夹里) 下的 ``name``. 不在或在媒体库里时抛 ``NotReady``."""
    chosen = hot.cloud115.repack_folder
    root = Path(chosen) if chosen else data_dir
    roots = [Path(item) for library in await repo.list_libraries() for item in library.roots]

    def problem() -> str | None:
        if chosen and not root.is_absolute():
            return f"临时文件夹必须写完整路径: {chosen}"
        if chosen and not root.is_dir():
            return f"临时文件夹不存在: {chosen}"
        work = resolved_path(root / name)
        if inside := next((item for item in roots if path_is_under(work, resolved_path(item))), None):
            return f"临时文件夹不能在媒体库里: {inside}"
        return None

    text = await asyncio.to_thread(problem)
    if text is not None:
        raise NotReady(Cloud115PauseReason.BAD_FOLDER, text)
    return root / name


def local_limit(work: Path, limit: int) -> int:
    """(同步) 临时文件夹最多能占多少: 设置里的上限, 且给硬盘留出一些. ``work`` 是其中一种用途的 (``WORK_FOLDERS``)."""
    work.mkdir(parents=True, exist_ok=True)
    folders = [work.parent / name for name in WORK_FOLDERS]
    used = sum(path.stat().st_size for folder in folders for path in folder.rglob("*") if path.is_file())
    room = shutil.disk_usage(work).free + used - KEEP_FREE
    if room <= 0:
        raise NotReady(
            Cloud115PauseReason.DISK_FULL, f"放临时文件的硬盘快满了, 至少要空出 {KEEP_FREE // _GB} GB: {work}"
        )
    return min(limit, room)
