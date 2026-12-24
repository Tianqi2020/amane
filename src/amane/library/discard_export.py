"""(fork) 钥匙表与包登记的导出 / 导入: 一个用主密钥加密 (``rar -hp``) 的 rar, 用 WinRAR 加主密钥也能手动解开.

主密钥由用户在密码管理器里生成和保存, 程序不生成、不保存, 不进日志与异常信息. 明文只在系统临时目录里短暂存在.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import failures  # (fork)
from .rar import RarError, RarTool, exe_warning, locate_rar

if TYPE_CHECKING:
    from collections.abc import Callable

KEYS_NAME = "keys.json"
PACKS_NAME = "packs.json"
README_NAME = "README.txt"
EXPORT_FORMAT_VERSION = 1
MASTER_KEY_MIN = 20
MASTER_KEY_MAX = 127
"""rar 的密码最长 127 个字符, 超出的部分会被它悄悄截掉."""
_MAX_MEMBER = 32 * 1024 * 1024
_TIMEOUT = 300.0
_LEFTOVER = re.compile(r"amane-(?:export|import)-(?:(\d+)-)?")
"""导出 / 导入用的临时目录名; 带着进程号, 启动时据此认出哪些是被强杀的进程留下的 (``sweep_leftovers``)."""
_LONGEST_USE_SECONDS = 3600.0


class ExportError(ValueError):
    """导出 / 导入做不了; 信息里不含主密钥与钥匙密码."""


def clean_master_key(value: str) -> str:
    """去掉首尾空白并校验长度与字符; 不合格抛 ``ExportError``."""
    key = value.strip()
    if len(key) < MASTER_KEY_MIN:
        raise ExportError(f"主密钥至少 {MASTER_KEY_MIN} 个字符, 请在 Vaultwarden 生成长一点的随机密码")
    if len(key) > MASTER_KEY_MAX or not key.isprintable():
        raise ExportError(f"主密钥最长 {MASTER_KEY_MAX} 个字符, 且不能含换行等控制字符")
    return key


def _tool(rar_path: str, master_key: str) -> RarTool:
    exe = locate_rar(rar_path)
    warning = exe_warning(exe)
    if warning is not None and warning.startswith("rar 版本"):
        raise ExportError(warning)
    return RarTool(exe=exe, password=master_key)


def _temp_dir(purpose: str) -> tempfile.TemporaryDirectory[str]:
    return tempfile.TemporaryDirectory(prefix=f"amane-{purpose}-{os.getpid()}-")


def sweep_leftovers(is_alive: Callable[[int], bool]) -> int:
    """(同步, 启动时、开始接请求之前调用) 删掉系统临时目录里遗留的导出 / 导入目录 (里面有明文钥匙), 返回删了几个.

    一小时内动过、进程又还在的 (``is_alive``) 是别的实例正在用, 不碰; 导出导入到不了一小时, 更早的一律是遗留 (进程号会被别的程序
    重用). 进程号是自己的也是遗留: 自己还没导出过. 名字里认不出进程号的只看时间. 删不掉的下次启动再删.
    """
    removed = 0
    for path in Path(tempfile.gettempdir()).glob("amane-*"):
        match = _LEFTOVER.match(path.name)
        if match is None or path.is_symlink() or not path.is_dir():
            continue
        try:
            recent = time.time() - path.stat().st_mtime < _LONGEST_USE_SECONDS
            owner = int(match[1]) if match[1] else None
            if recent and (owner is None or (owner != os.getpid() and is_alive(owner))):
                continue
            shutil.rmtree(path)
            removed += 1
        except OSError as exc:
            failures.note(  # (fork) 里面有明文钥匙, 删不掉要说
                "startup:export_leftovers",
                "启动步骤失败: 删掉遗留的钥匙临时目录 (里面有明文钥匙)",
                exc,
                threshold=1,
                hint=failures.NEXT_START,
            )
            continue
    return removed


def _readme(keys: list[dict[str, Any]], packs: list[dict[str, Any]]) -> str:
    lines = [
        "Amane 弃置压缩包的钥匙备份",
        "",
        "手动解开: 用 WinRAR (7.12 及以上) 打开本文件, 密码是导出时用的主密钥 (存在 Vaultwarden 里).",
        "keys.json: 每把钥匙的编号、密码、启用时间、导出时在用的种类.",
        "packs.json: 每个弃置包的番号、版本、种类、路径、写包时间、用哪把钥匙 (key_id), 以及大小、SHA-1、在 115 上的位置.",
        "解某个弃置包: 在 packs.json 找到它的 key_id, 再到 keys.json 取这把钥匙的密码.",
        "",
        "钥匙 -> 包 (箭头后面是在 115 上的位置):",
    ]
    for key in keys:
        owned = [p for p in packs if p.get("key_id") == key["id"]]
        lines.append(f"- {key['id']} ({len(owned)} 个包)")
        for pack in owned:
            remote = f" -> 115: {pack['remote_path']}" if pack.get("remote_path") else ""
            lines.append(f"    {pack['number']} {pack['kind']} {pack['path']}{remote}")
    return "\r\n".join(lines) + "\r\n"


def build_export(rar_path: str, master_key: str, keys: list[dict[str, Any]], packs: list[dict[str, Any]]) -> bytes:
    """(同步) 打出加密的导出文件并返回内容; 磁盘上不留副本."""
    tool = _tool(rar_path, master_key)
    documents = {
        KEYS_NAME: json.dumps({"format_version": EXPORT_FORMAT_VERSION, "keys": keys}, ensure_ascii=False, indent=2),
        PACKS_NAME: json.dumps({"format_version": EXPORT_FORMAT_VERSION, "packs": packs}, ensure_ascii=False, indent=2),
        README_NAME: _readme(keys, packs),
    }
    cancel = threading.Event()
    with _temp_dir("export") as temp:
        root = Path(temp)
        members = []
        for name, text in documents.items():
            (root / name).write_bytes(text.encode("utf-8"))
            members.append(root / name)
        archive = root / "export.rar"
        tool.pack(archive, members, cancel=cancel, timeout=_TIMEOUT)
        tool.test(archive, cancel=cancel, timeout=_TIMEOUT)
        return archive.read_bytes()


def read_export(rar_path: str, master_key: str, data: bytes) -> tuple[list[Any], list[Any]]:
    """(同步) 解开导出文件, 返回 ``(钥匙, 包登记)`` 的原始条目. 只认 ``keys.json`` 与 ``packs.json``."""
    tool = _tool(rar_path, master_key)
    cancel = threading.Event()
    wanted = (KEYS_NAME, PACKS_NAME)
    with _temp_dir("import") as temp:
        root = Path(temp)
        archive = root / "import.rar"
        archive.write_bytes(data)
        out = root / "out"
        out.mkdir()
        try:
            sizes = {e.name: e.size for e in tool.list_entries(archive, cancel=cancel, timeout=_TIMEOUT)}
            if any(name not in sizes or sizes[name] > _MAX_MEMBER for name in wanted):
                raise ExportError("这不是钥匙导出文件")
            tool.test(archive, cancel=cancel, timeout=_TIMEOUT)
            tool.extract(archive, out, cancel=cancel, timeout=_TIMEOUT, members=wanted)
            keys = json.loads((out / KEYS_NAME).read_text(encoding="utf-8"))
            packs = json.loads((out / PACKS_NAME).read_text(encoding="utf-8"))
            if keys["format_version"] != EXPORT_FORMAT_VERSION or packs["format_version"] != EXPORT_FORMAT_VERSION:
                raise ExportError("导出文件的格式版本不认识")
            return list(keys["keys"]), list(packs["packs"])
        except RarError:
            raise ExportError("打不开导出文件: 主密钥不对, 或文件已损坏") from None
        except (OSError, ValueError, KeyError, TypeError) as exc:
            if isinstance(exc, ExportError):
                raise
            raise ExportError("导出文件内容读不出来") from None
