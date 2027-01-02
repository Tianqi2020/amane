"""解开下载好的旧压缩包. rar 交给 rar 程序, 加密的逐个试用过的密码; zip 用标准库. 都是同步函数, 由调用方放进线程."""

from __future__ import annotations

import shutil
import zipfile
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from ...db.cloud115_models import Cloud115OriginalProblem
from ...library.pack_io import rar_timeout
from ...library.rar import RarCancelled, RarError, RarOpenError, RarTool, RarWriteError
from .inspect import OriginalTrouble

if TYPE_CHECKING:
    import threading
    from collections.abc import Sequence
    from pathlib import Path

_CHUNK = 4 * 1024 * 1024
_HALF_WIDTH_KANA = range(0xFF61, 0xFFA0)


def unpack_rar(
    first: Path, dest: Path, *, exe: str, passwords: Sequence[str], encrypted: bool, cancel: threading.Event
) -> None:
    """``first`` 是第一卷, 其余各卷在同一文件夹里. ``dest`` 是空文件夹."""
    size = sum(path.stat().st_size for path in first.parent.iterdir())
    if encrypted and not passwords:
        raise OriginalTrouble(Cloud115OriginalProblem.WRONG_PASSWORD, "旧压缩包有密码, 设置里没有填过密码")
    error = ""
    for password in passwords if encrypted else [""]:
        try:
            RarTool(exe, password).extract(first, dest, cancel=cancel, timeout=rar_timeout(size))
        except RarCancelled, RarWriteError, RarOpenError:
            raise
        except RarError as exc:
            error = str(exc)
            shutil.rmtree(dest)
            dest.mkdir()
        else:
            return
    if encrypted:
        raise OriginalTrouble(Cloud115OriginalProblem.WRONG_PASSWORD, f"设置里用过的密码都打不开 ({error})")
    raise OriginalTrouble(Cloud115OriginalProblem.BAD_ARCHIVE, error)


def unpack_zip(archive: Path, dest: Path, *, cancel: threading.Event) -> None:
    try:
        with zipfile.ZipFile(archive) as opened:
            members = [item for item in opened.infolist() if not item.is_dir()]
            if any(item.flag_bits & 0x1 for item in members):
                raise OriginalTrouble(Cloud115OriginalProblem.UNSUPPORTED, "加密的 zip 解不开")
            for item in members:
                target = dest.joinpath(*_inside(_zip_name(item)))
                target.parent.mkdir(parents=True, exist_ok=True)
                with opened.open(item) as source, target.open("xb") as out:
                    while chunk := source.read(_CHUNK):
                        if cancel.is_set():
                            raise InterruptedError("解压时已停下")
                        out.write(chunk)
    except (zipfile.BadZipFile, NotImplementedError, FileExistsError, EOFError) as exc:
        raise OriginalTrouble(Cloud115OriginalProblem.BAD_ARCHIVE, f"zip 解不开: {exc}") from exc


def _inside(name: str) -> tuple[str, ...]:
    """包内路径拆成各级名字; 指到外面去的不收."""
    parts = PurePosixPath(name.replace("\\", "/")).parts
    if not parts or any(part in ("..", "/") or ":" in part for part in parts):
        raise OriginalTrouble(Cloud115OriginalProblem.BAD_ARCHIVE, f"zip 里的文件名不合规: {name}")
    return parts


def _zip_name(item: zipfile.ZipInfo) -> str:
    """没标 UTF-8 的名字按压缩时的系统编码存: 依次按 UTF-8、日文、中文认."""
    if item.flag_bits & 0x800:
        return item.filename
    raw = item.filename.encode("cp437")
    for encoding in ("utf-8", "cp932", "gb18030"):
        try:
            name = raw.decode(encoding)
        except UnicodeDecodeError:
            continue
        # 中文按日文解码常常也能解, 但会解出成串的半角片假名.
        if encoding != "cp932" or not any(ord(char) in _HALF_WIDTH_KANA for char in name):
            return name
    return item.filename
