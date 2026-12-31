"""rar 命令行程序的封装: 打包、校验、列出、解压. 全部同步, 调用方放进线程池.

约束:

- 子进程不开控制台窗口 (Windows 用 ``CREATE_NO_WINDOW``), 标准输入接空设备, 绝不等待输入 (没有密码时显式 ``-p-``).
- 打包不带 ``-df`` 等会让 rar 删源文件的开关: 源文件由调用方在校验通过后自己处理.
- 密码只出现在命令行里: 日志与异常信息里的命令一律不打印, 程序输出里出现的密码也替换成 ``***``.
- 输出按 UTF-8 解码 (``-scfr``), 列表里的文件名才与磁盘上的一致; 列表的字段标签随 rar 的界面语言变化,
  所以只按位置解析 (名称、类型、大小、压缩后大小), 不认标签文字.
"""

from __future__ import annotations

import base64
import errno
import hashlib
import hmac
import os
import re
import shutil
import subprocess
import sys
import threading
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

if TYPE_CHECKING:
    from ..config import DiscardConfig

logger = structlog.get_logger()

_CREATE_NO_WINDOW = 0x08000000
_POLL_SECONDS = 0.5
_MASK = "***"
_TAIL_LINES = 8
_REAP_SECONDS = 5.0
# 密码指纹 (持久化格式, 存在弃置记录里): 新记录为 ``pbkdf2$<轮数>$<盐 b64>$<摘要 b64>``, 每条随机盐;
# 升级前的记录是固定密钥的单轮 HMAC-SHA256 前 16 位十六进制, 只读不写, 密钥与长度不能改.
_LEGACY_FINGERPRINT_KEY = b"amane.discard.password-id.v1"
_LEGACY_FINGERPRINT_LENGTH = 16
_PBKDF2_PREFIX = "pbkdf2"
_PBKDF2_ROUNDS = 200_000
_PBKDF2_MAX_ROUNDS = 5_000_000
"""读取时接受的轮数上限: 记录里的轮数不可信, 防止畸形记录拖住线程."""
_SALT_BYTES = 16


class RarError(Exception):
    """rar 调用失败; 信息已去掉密码, 可以直接写进任务日志与结果."""


class RarWriteError(RarError, OSError):
    """(fork) rar 退出码 5, 写不进去 (多半是磁盘满): 本机的毛病, 不是压缩包坏了. 按 ``ENOSPC`` 的 ``OSError`` 处理."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.errno = errno.ENOSPC


class RarOpenError(RarError, PermissionError):
    """(fork) rar 退出码 6, 打不开文件 (多半是被占用或没权限): 本机的毛病, 过一会再试."""


_LOCAL_FAULTS = {5: RarWriteError, 6: RarOpenError}


class RarCancelled(RarError):
    """调用方在 rar 运行期间要求取消, 进程已被结束."""


def password_fingerprint(password: str) -> str | None:
    """密码的指纹, 用来在已知密码里认出打包用的是哪一个; 空密码 (不加密) 为 ``None``.

    随机盐 + PBKDF2-HMAC-SHA256, 每次调用结果不同, 用 ``password_matches_fingerprint`` 比对. 计算有意较慢 (约几十毫秒),
    异步代码里放进线程.
    """
    if not password:
        return None
    salt = os.urandom(_SALT_BYTES)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _PBKDF2_ROUNDS)
    return "$".join(
        (_PBKDF2_PREFIX, str(_PBKDF2_ROUNDS), base64.b64encode(salt).decode(), base64.b64encode(digest).decode())
    )


def password_matches_fingerprint(password: str, fingerprint: str) -> bool:
    """``password`` 是否是 ``fingerprint`` 的来源; 新旧两种格式都认, 格式不对一律不匹配."""
    if not password:
        return False
    if not fingerprint.startswith(_PBKDF2_PREFIX + "$"):
        legacy = hmac.new(_LEGACY_FINGERPRINT_KEY, password.encode("utf-8"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(legacy[:_LEGACY_FINGERPRINT_LENGTH].encode(), fingerprint.encode())
    parts = fingerprint.split("$")
    if len(parts) != 4:  # 前缀、轮数、盐、摘要
        return False
    try:
        rounds = int(parts[1])
        salt = base64.b64decode(parts[2], validate=True)
        expected = base64.b64decode(parts[3], validate=True)
    except ValueError:
        return False
    # 盐与摘要过短的记录 (畸形或被改过) 不认, 免得截短的摘要让错密码也匹配上.
    if not 0 < rounds <= _PBKDF2_MAX_ROUNDS or len(salt) < 8 or len(expected) < 16:
        return False
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, rounds, dklen=len(expected))
    return hmac.compare_digest(digest, expected)


@dataclass(frozen=True, slots=True)
class RarEntry:
    """压缩包里的一个文件."""

    name: str
    size: int


@dataclass(frozen=True, slots=True)
class RarRun:
    returncode: int
    output: str
    """标准输出与标准错误合并后的文本 (已去掉密码)."""


def nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


@dataclass(frozen=True, slots=True)
class RarTool:
    """``exe`` 是 rar 程序的路径或命令名; ``password`` 为空表示不加密."""

    exe: str
    password: str = ""
    recovery_percent: int = 0

    def pack(
        self,
        archive: Path,
        members: Sequence[Path],
        *,
        cancel: threading.Event,
        timeout: float,
        base: Path | None = None,
    ) -> RarRun:
        """把 ``members`` (绝对路径) 存储 (不压缩) 进新建的 ``archive``; 不删源文件. 只存文件名, 给了 ``base`` 则存相对它的路径.

        ``archive`` 不能已存在: rar 会往已有压缩包里追加.
        """
        if archive.exists():
            raise RarError(f"压缩包已存在, 不追加: {archive}")
        # 相对路径只能靠在 ``base`` 里运行得到: ``-ep1`` 去掉的是每个文件自己的上级, ``-ep4`` 要 7.20.
        switches = ["-m0", "-idq"] if base is not None else ["-m0", "-ep1", "-idq"]
        if self.recovery_percent > 0:
            switches.append(f"-rr{self.recovery_percent}%")
        if self.password:
            switches.append(f"-hp{self.password}")
        names = [str(member if base is None else member.relative_to(base)) for member in members]
        return self._run("a", switches, [str(archive.absolute()), *names], cancel=cancel, timeout=timeout, cwd=base)

    def test(self, archive: Path, *, cancel: threading.Event, timeout: float) -> RarRun:
        """``rar t``: 校验压缩包里全部数据."""
        return self._run("t", ["-idq", self._read_password_switch()], [str(archive)], cancel=cancel, timeout=timeout)

    def list_entries(self, archive: Path, *, cancel: threading.Event, timeout: float) -> list[RarEntry]:
        """``rar lt``: 列出包内文件 (名字与字节数). 解析不了就抛 ``RarError``, 不猜."""
        run = self._run(
            "lt",
            ["-idcd", self._read_password_switch()],
            [str(archive)],
            cancel=cancel,
            timeout=timeout,
            check=True,
        )
        return parse_listing(run.output)

    def extract(
        self, archive: Path, dest_dir: Path, *, cancel: threading.Event, timeout: float, members: Sequence[str] = ()
    ) -> RarRun:
        """``rar x``: 解压到 ``dest_dir`` (已存在, 应为空目录); 不覆盖已有文件."""
        destination = os.path.join(dest_dir, "")  # noqa: PTH118 - 要结尾带分隔符的字符串, rar 才把它当目录
        return self._run(
            "x",
            # 只取指定成员时丢掉包内路径 (``-ep``), 写不到目录外面
            ["-idq", "-o-", *(["-ep"] if members else []), self._read_password_switch()],
            [str(archive), *members, destination],
            cancel=cancel,
            timeout=timeout,
        )

    def _read_password_switch(self) -> str:
        return f"-p{self.password}" if self.password else "-p-"

    def scrub(self, text: str) -> str:
        """去掉文本里的密码."""
        return text.replace(self.password, _MASK) if self.password else text

    def _run(
        self,
        command: str,
        switches: Sequence[str],
        operands: Sequence[str],
        *,
        cancel: threading.Event,
        timeout: float,
        check: bool = False,
        cwd: Path | None = None,
    ) -> RarRun:
        # ``--`` 之后的参数一律当文件名, 文件名以 "-" 开头也不会被当成开关.
        argv = [self.exe, command, "-scfr", *switches, "--", *operands]
        creationflags = _CREATE_NO_WINDOW if sys.platform == "win32" else 0
        try:
            process = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                creationflags=creationflags,
                cwd=cwd,
            )
        except OSError as exc:
            raise RarError(f"无法启动 rar ({self.exe}): {self.scrub(str(exc))}") from exc
        waited = 0.0
        while True:
            try:
                raw, _ = process.communicate(timeout=_POLL_SECONDS)
            except subprocess.TimeoutExpired:
                waited += _POLL_SECONDS
                if cancel.is_set():
                    _kill(process)
                    raise RarCancelled(f"rar {command} 已取消") from None
                if waited >= timeout:
                    _kill(process)
                    raise RarError(f"rar {command} 超过 {int(timeout)} 秒未结束, 已终止") from None
                continue
            break
        output = self.scrub(raw.decode("utf-8", errors="replace"))
        run = RarRun(returncode=process.returncode, output=output)
        if run.returncode != 0:
            error = _LOCAL_FAULTS.get(run.returncode, RarError)
            raise error(f"rar {command} 失败 (退出码 {run.returncode}): {tail(output)}")
        if check and not output.strip():
            raise RarError(f"rar {command} 没有输出")
        return run


def _kill(process: subprocess.Popen[bytes]) -> None:
    """结束子进程并回收; 它的子孙还攥着输出管道时不无限等下去."""
    process.kill()
    try:
        process.communicate(timeout=_REAP_SECONDS)
    except subprocess.TimeoutExpired:
        logger.warning("rar output pipe still held after kill", pid=process.pid)


def tail(output: str, lines: int = _TAIL_LINES) -> str:
    """输出末尾的几行非空行, 用于错误说明."""
    kept = [line.strip() for line in output.splitlines() if line.strip()]
    return " | ".join(kept[-lines:]) if kept else "(无输出)"


_SERVICE_NAMES = frozenset({"QO", "RR", "CMT", "ACL", "STM"})
_FILE_TYPES = frozenset({"File", "文件"})


def _is_service(name: str, kind: str) -> bool:
    """rar 自己的记录 (快速打开、恢复记录等), 不是包里的文件: 从 7.30 起 ``lt`` 也列出它们."""
    return name in _SERVICE_NAMES and kind not in _FILE_TYPES


def parse_listing(output: str) -> list[RarEntry]:
    """解析 ``rar lt`` 的输出.

    空行分块: 第一块是压缩包自身的信息, 之后每块是一个条目, 前四行依次是名称、类型、大小、压缩后大小 (``标签: 值``).
    条目块的结构对不上、大小不是整数都抛 ``RarError``, 宁可校验失败也不凭猜测放行.
    """
    blocks: list[list[str]] = []
    current: list[str] = []
    for line in output.splitlines():
        if line.strip():
            current.append(line)
        elif current:
            blocks.append(current)
            current = []
    if current:
        blocks.append(current)
    if len(blocks) < 2:
        raise RarError("无法解析 rar 的文件列表: 没有条目")
    entries: list[RarEntry] = []
    for block in blocks[1:]:
        if len(block) < 4:
            raise RarError(f"无法解析 rar 的文件列表: 条目只有 {len(block)} 行")
        name = _value(block[0])
        size_text = _value(block[2])
        if not name or not size_text.isdigit():
            raise RarError("无法解析 rar 的文件列表: 名称或大小的格式不符")
        if _is_service(name, _value(block[1])):
            continue
        entries.append(RarEntry(name=nfc(name).replace("\\", "/"), size=int(size_text)))  # Windows 上列出的是反斜杠
    return entries


def _value(line: str) -> str:
    """``标签: 值`` 取值 (只按第一个冒号切, 文件名里可以有冒号以外的任何字符; 只去半角空白, 全角空格是文件名的一部分)."""
    _, _, value = line.partition(": ")
    return value.strip(" \t\r\n")


def locate_rar(configured: str) -> str:
    """配置的 rar 程序对应的可执行文件路径; 找不到抛 ``RarError``.

    带路径分隔符的按文件路径找, 只有程序名的到 PATH 里找.
    """
    value = configured.strip()
    if not value:
        raise RarError("尚未设置 rar 程序路径 (设置 › 依赖项 › WinRAR)")
    if "/" in value or "\\" in value:
        if not Path(value).is_file():
            raise RarError(f"找不到 rar 程序: {value}")
        return value
    found = shutil.which(value)
    if found is None:
        raise RarError(f"在 PATH 里找不到 rar 程序: {value}")
    return found


MIN_RAR_VERSION = (7, 12)
"""解外来的包 (从 115 取回) 要的最低版本: 更早的版本有目录穿越漏洞."""


def version_warning(banner: str) -> str | None:
    """rar 无参数运行打出的抬头里版本低于 ``MIN_RAR_VERSION`` (或认不出) 时的提示."""
    found = re.search(r"RAR (\d+)\.(\d+)", banner)
    if found is None:
        return "认不出 rar 的版本; 解弃置包请用 7.12 及以上"
    version = (int(found[1]), int(found[2]))
    if version < MIN_RAR_VERSION:
        return f"rar 版本 {found[1]}.{found[2]} 过旧 (有目录穿越漏洞), 请升级到 7.12 及以上"
    return None


_version_cache: dict[tuple[str, float], str] = {}


def exe_banner(exe: str) -> str | None:
    """(同步) 这个 rar 程序无参数运行打出的抬头; 按路径与修改时间缓存. 运行不了为空."""
    try:
        key = (exe, Path(exe).stat().st_mtime)
        if key not in _version_cache:
            run = subprocess.run(
                [exe],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=10,
                check=False,
                creationflags=_CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )
            _version_cache[key] = run.stdout.decode("utf-8", errors="replace")
        return _version_cache[key]
    except OSError, subprocess.TimeoutExpired:
        return None


def exe_warning(exe: str) -> str | None:
    """(同步) 这个 rar 程序的版本提示."""
    banner = exe_banner(exe)
    return version_warning(banner) if banner is not None else None


def rar_warnings(config: DiscardConfig) -> list[str]:
    """(同步) 弃置功能在用 (设了等待上传文件夹) 时检查 rar 版本; 没装 rar 由弃置任务自己报. 启动日志与健康检查共用."""
    if not config.archive_root:
        return []
    try:
        warning = exe_warning(locate_rar(config.rar_path))
    except RarError:
        return []
    return [warning] if warning else []
