"""本机翻译服务的进程层: 找监听端口的进程、读它的可执行文件、结束整棵进程树、起一个脱离 Amane 进程树的新进程.

不依赖 psutil (只是传递依赖): Windows 用 ``ctypes`` 调 iphlpapi / kernel32 与系统自带的 ``taskkill`` 和 PowerShell,
Linux 读 ``/proc``, 其余 POSIX 用 ``lsof`` / ``ps``. 全部是阻塞调用, 调用方放进线程里跑.

脱离进程树是硬要求: 开发版重启脚本按父进程号递归杀整棵树, 桌面壳退出也会带走子进程, 翻译服务不能因此被牵连.
Windows 经 WMI ``Win32_Process.Create`` 起 (父进程是系统的 WMI 服务, 不在 Amane 的树里, 也不在 Amane 所属的作业对象里);
POSIX 用新会话 (``start_new_session``), 父进程退出后由 init 接管.
"""

import base64
import ctypes
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import structlog

from .. import log_relay  # (fork) 放在顶层包里: 转写进程不必跟着导入 amane.llm

logger = structlog.get_logger()

_CREATE_NO_WINDOW = 0x08000000
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_AF_INET = 2
_AF_INET6 = 23
_TCP_TABLE_OWNER_PID_LISTENER = 3
_ERROR_INSUFFICIENT_BUFFER = 122
_TASKKILL_TIMEOUT_SECONDS = 20.0
_SPAWN_TIMEOUT_SECONDS = 90.0  # (fork) 电脑忙时 PowerShell 首次启动能超过 30 秒
_WMI_RETURN_CODES = {
    2: "拒绝访问 (返回码 2)",
    3: "权限不足 (返回码 3)",
    8: "未知失败 (返回码 8)",
    9: "路径不存在 (返回码 9), 请检查可执行文件路径",
    21: "参数无效 (返回码 21)",
}


class SpawnError(OSError):
    """进程没起来 (参数不合法, 系统拒绝, WMI 报错)."""


class SpawnTimeout(SpawnError):
    """(fork) PowerShell 超时被结束: 进程由 WMI 创建, 可能已经起来了, 不在被结束的那棵树里."""


@dataclass(frozen=True)
class SpawnedProcess:
    pid: int
    """POSIX 是服务进程本身; Windows 是包着它的 ``cmd.exe`` (负责把输出追加进日志文件)."""
    is_alive: Callable[[], bool]


# --------------------------------------------------------------------------- 监听端口的进程


def listener_pid(port: int) -> int | None:
    """监听本机 TCP ``port`` 的进程号; 没有返回 None. 多个时取第一个."""
    if sys.platform == "win32":
        return _listener_pid_windows(port)
    if sys.platform.startswith("linux"):
        return _listener_pid_linux(port)
    return _listener_pid_lsof(port)


def process_exe(pid: int) -> str | None:
    """进程的可执行文件完整路径; 进程不在或没权限读返回 None."""
    if sys.platform == "win32":
        return _process_exe_windows(pid)
    if sys.platform.startswith("linux"):
        try:
            return str(Path(f"/proc/{pid}/exe").readlink()).removesuffix(" (deleted)")
        except OSError:
            return None
    return _process_exe_ps(pid)


def _listener_pid_windows(port: int) -> int | None:
    if sys.platform != "win32":
        return None
    iphlpapi = ctypes.WinDLL("iphlpapi")
    dword = ctypes.c_ulong
    for family, row_size, port_offset, pid_offset in (
        # MIB_TCPROW_OWNER_PID: state, localAddr, localPort, remoteAddr, remotePort, owningPid (各 4 字节).
        (_AF_INET, 24, 8, 20),
        # MIB_TCP6ROW_OWNER_PID: localAddr[16], scopeId, localPort, remoteAddr[16], scopeId, remotePort, state, owningPid.
        (_AF_INET6, 56, 20, 52),
    ):
        size = dword(0)
        rc = iphlpapi.GetExtendedTcpTable(None, ctypes.byref(size), False, family, _TCP_TABLE_OWNER_PID_LISTENER, 0)
        if rc != _ERROR_INSUFFICIENT_BUFFER:
            continue
        buf = ctypes.create_string_buffer(size.value + 4096)
        size = dword(len(buf))
        rc = iphlpapi.GetExtendedTcpTable(buf, ctypes.byref(size), False, family, _TCP_TABLE_OWNER_PID_LISTENER, 0)
        if rc != 0:
            continue
        raw = buf.raw
        count = int.from_bytes(raw[:4], "little")
        for i in range(count):
            base = 4 + i * row_size
            row = raw[base : base + row_size]
            if len(row) < row_size:
                break
            # 端口占低 16 位, 网络字节序.
            local_port = socket.ntohs(int.from_bytes(row[port_offset : port_offset + 4], "little") & 0xFFFF)
            if local_port == port:
                return int.from_bytes(row[pid_offset : pid_offset + 4], "little")
    return None


def _process_exe_windows(pid: int) -> str | None:
    if sys.platform != "win32":
        return None
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    kernel32.QueryFullProcessImageNameW.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.c_wchar_p,
        ctypes.POINTER(ctypes.c_ulong),
    ]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        size = ctypes.c_ulong(32768)
        buf = ctypes.create_unicode_buffer(size.value)
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return None
        return buf.value
    finally:
        kernel32.CloseHandle(handle)


def _pid_alive_windows(pid: int) -> bool:
    if sys.platform != "win32":
        return False
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return False
    try:
        code = ctypes.c_ulong(0)
        return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == _STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _listener_pid_linux(port: int) -> int | None:
    inodes: set[str] = set()
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            lines = Path(table).read_text(encoding="ascii", errors="replace").splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            fields = line.split()
            # sl local_address rem_address st tx:rx tr:when retrnsmt uid timeout inode
            if len(fields) < 10 or fields[3] != "0A":
                continue
            if int(fields[1].rsplit(":", 1)[1], 16) == port:
                inodes.add(fields[9])
    if not inodes:
        return None
    wanted = {f"socket:[{inode}]" for inode in inodes}
    try:
        entries = [e.name for e in Path("/proc").iterdir() if e.name.isdigit()]
    except OSError:
        return None
    for entry in entries:
        try:
            fds = list(Path(f"/proc/{entry}/fd").iterdir())
        except OSError:
            continue
        for fd in fds:
            try:
                if str(fd.readlink()) in wanted:
                    return int(entry)
            except OSError:
                continue
    return None


def _listener_pid_lsof(port: int) -> int | None:
    try:
        done = subprocess.run(
            ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except OSError, subprocess.TimeoutExpired:
        return None
    for line in done.stdout.split():
        if line.isdigit():
            return int(line)
    return None


def _process_exe_ps(pid: int) -> str | None:
    try:
        done = subprocess.run(
            ["ps", "-p", str(pid), "-o", "comm="], capture_output=True, text=True, timeout=10, check=False
        )
    except OSError, subprocess.TimeoutExpired:
        return None
    text = done.stdout.strip()
    return text or None


# --------------------------------------------------------------------------- 结束进程树


def terminate_tree(pid: int, *, force: bool) -> bool:
    """结束 ``pid`` 及其全部子孙. ``force=False`` 先温和结束 (POSIX 发 SIGTERM; Windows ``taskkill`` 不带 ``/F``, 只对有窗口的
    进程有效, 无窗口的服务会失败), ``force=True`` 强杀 (SIGKILL / ``taskkill /F``). 返回信号是否送达."""
    if sys.platform == "win32":
        cmd = ["taskkill", "/PID", str(pid), "/T"]
        if force:
            cmd.append("/F")
        try:
            done = subprocess.run(
                cmd,
                capture_output=True,
                timeout=_TASKKILL_TIMEOUT_SECONDS,
                check=False,
                creationflags=_CREATE_NO_WINDOW,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.warning("taskkill failed", pid=pid, force=force, error=str(exc))
            return False
        return done.returncode == 0
    pids = [*_descendants_posix(pid), pid]
    sig = signal.SIGKILL if force else signal.SIGTERM
    delivered = False
    for target in pids:
        try:
            os.kill(target, sig)
            delivered = True
        except ProcessLookupError:
            continue
        except PermissionError as exc:
            logger.warning("kill refused", pid=target, error=str(exc))
    return delivered


def _descendants_posix(pid: int) -> list[int]:
    """全部子孙进程号, 先孙后子 (按此顺序送信号, 父进程不会在孙进程前把它们甩成孤儿再重生)."""
    try:
        done = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True, timeout=10, check=False)
    except OSError, subprocess.TimeoutExpired:
        return []
    children: dict[int, list[int]] = {}
    for line in done.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            children.setdefault(int(parts[1]), []).append(int(parts[0]))
    ordered: list[int] = []
    stack = list(children.get(pid, []))
    while stack:
        current = stack.pop()
        ordered.append(current)
        stack.extend(children.get(current, []))
    return list(reversed(ordered))


def pid_alive(pid: int) -> bool:
    """进程是否还在 (Linux 上僵尸进程不算)."""
    if sys.platform == "win32":
        return _pid_alive_windows(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    if sys.platform.startswith("linux"):
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False
        return stat.rsplit(")", 1)[-1].split()[:1] != ["Z"]
    return True


# --------------------------------------------------------------------------- 起进程


def spawn_detached(
    argv: Sequence[str], *, env: Mapping[str, str], log_path: Path, cwd: Path | None = None
) -> SpawnedProcess:
    """起 ``argv``: 不弹窗口, 标准输出与错误追加写进 ``log_path``, 脱离当前进程树.

    ``env`` 是追加 / 覆盖的变量. POSIX 上服务继承 Amane 的环境再叠加它; Windows 上服务由 WMI 创建, 拿到的是当前用户的登录环境
    (系统变量加用户变量, 与双击快捷方式起的程序看到的一样), 不含 Amane 进程里另设的变量 (如代理), 再叠加它.
    """
    if not argv:
        raise SpawnError("命令为空")
    if sys.platform == "win32":
        return _spawn_windows(argv, env, log_path, cwd)
    full_env = {**os.environ, **env}
    try:
        with log_path.open("ab") as log:
            proc = subprocess.Popen(
                list(argv),
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                env=full_env,
                cwd=cwd,
                start_new_session=True,
                close_fds=True,
            )
    except (OSError, ValueError) as exc:
        raise SpawnError(str(exc)) from exc
    # (fork) 服务退出后要有人回收, 否则一直是僵尸进程
    threading.Thread(target=proc.wait, name="service-reaper", daemon=True).start()
    return SpawnedProcess(proc.pid, lambda: proc.poll() is None)


_CMD_FORBIDDEN = re.compile(r'[\x00-\x1f"%]')


def _cmd_quote(value: str, *, what: str) -> str:
    """给 ``cmd.exe`` 用的双引号包裹: 引号内 ``& | < > ^ ( )`` 都是字面值; ``"`` 与 ``%`` (引号内也会展开) 与控制字符无法安全
    转义, 一律拒绝. 末尾的反斜杠加倍, 免得被目标程序当成转义下一个引号."""
    if _CMD_FORBIDDEN.search(value):
        raise SpawnError(f"{what}含有 Windows 命令行无法安全转义的字符 (双引号、百分号或控制字符)")
    trailing = len(value) - len(value.rstrip("\\"))
    return f'"{value}{chr(92) * trailing}"'


_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _cmd_exe() -> str:
    return str(Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "cmd.exe")


def build_windows_command_line(
    argv: Sequence[str], env: Mapping[str, str], log_path: Path, *, relay: Sequence[str] = ()
) -> str:
    """``"<系统目录>/System32/cmd.exe" /d /v:off /s /c "set ... & "exe" args >> "log" 2>&1"``: 变量用 ``set`` 带进去 (WMI 起的进程拿到的是用户的登录环境, 不含 Amane 里另设的变量).

    ``/v:off`` 关延迟展开 (值里的 ``!`` 不会被展开); 变量名只许字母数字下划线.
    """
    parts: list[str] = []
    for key, value in env.items():
        if not _ENV_NAME.fullmatch(key):
            raise SpawnError(f"环境变量名不合法: {key!r}")
        if _CMD_FORBIDDEN.search(value):
            raise SpawnError(f"环境变量 {key} 的值含有 Windows 命令行无法安全转义的字符 (双引号、百分号或控制字符)")
        parts.append(f'set "{key}={value}"')
    program = " ".join(_cmd_quote(a, what="命令或参数") for a in argv)
    log = _cmd_quote(str(log_path), what="日志路径")
    if relay:  # (fork) 经转写进程按大小轮转 (``log_relay.py``): ``>>`` 打开的文件运行中轮转不了
        writer = " ".join(_cmd_quote(a, what="日志转写命令") for a in relay)
        parts.append(f"{program} 2>&1 | {writer} {log}")
    else:
        parts.append(f"{program} >> {log} 2>&1")
    return f'"{_cmd_exe()}" /d /v:off /s /c "{" & ".join(parts)}"'


def _log_relay() -> tuple[str, ...]:
    """(fork) 日志转写进程的命令; 打包版里没有单独的解释器, 由主程序自己带 ``--log-relay`` 运行 (``scripts/pyinstaller_entry.py``)."""
    if getattr(sys, "frozen", False):
        return (sys.executable, log_relay.FLAG)
    return (sys.executable, "-I", str(Path(log_relay.__file__)))


def _b64_utf16(value: str) -> str:
    """UTF-16LE + base64: 脚本里原样还原, 不经任何引号转义 (PowerShell 把 U+2018 / U+2019 等也当单引号)."""
    return base64.b64encode(value.encode("utf-16-le")).decode("ascii")


def build_windows_spawn_script(argv: Sequence[str], env: Mapping[str, str], log_path: Path, cwd: Path | None) -> str:
    """交给 PowerShell 的脚本. 命令行与工作目录只以 base64 形式出现, 不把任何用户文本拼进 PowerShell 的引号里."""
    command_line = build_windows_command_line(argv, env, log_path, relay=_log_relay())
    return "\n".join(
        [
            "$ErrorActionPreference = 'Stop'",
            "[Console]::OutputEncoding = [Text.Encoding]::UTF8",
            "function Restore([string]$b) { [Text.Encoding]::Unicode.GetString([Convert]::FromBase64String($b)) }",
            "try {",
            "$ost = New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -Property @{ ShowWindow = [uint16]0 }",
            f"$args1 = @{{ CommandLine = (Restore '{_b64_utf16(command_line)}'); ProcessStartupInformation = $ost }}",
            *([f"$args1.CurrentDirectory = (Restore '{_b64_utf16(str(cwd))}')"] if cwd is not None else []),
            "$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments $args1",
            "$out = @{ rc = [int]$r.ReturnValue; pid = [int]$r.ProcessId }",
            "} catch {",
            "$out = @{ error = [string]$_.Exception.Message }",
            "}",
            "[Console]::Out.WriteLine(($out | ConvertTo-Json -Compress))",
        ]
    )


def _spawn_windows(argv: Sequence[str], env: Mapping[str, str], log_path: Path, cwd: Path | None) -> SpawnedProcess:
    script = build_windows_spawn_script(argv, env, log_path, cwd)
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    powershell = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    try:
        done = subprocess.run(
            [
                str(powershell),
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-EncodedCommand",
                encoded,
            ],
            capture_output=True,
            timeout=_SPAWN_TIMEOUT_SECONDS,
            check=False,
            creationflags=_CREATE_NO_WINDOW,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:  # (fork) 原话里带整段编码过的脚本, 不照抄
        raise SpawnTimeout(f"调用 PowerShell 超过 {_SPAWN_TIMEOUT_SECONDS:g} 秒没有返回") from None
    except OSError as exc:
        raise SpawnError(f"调用 PowerShell 失败: {exc}") from exc
    text = done.stdout.decode("utf-8-sig", errors="replace").strip()
    try:
        payload = json.loads(text.splitlines()[-1]) if text else None
    except ValueError, IndexError:
        payload = None
    if isinstance(payload, dict) and payload.get("error"):
        raise SpawnError(f"Win32_Process.Create 失败: {str(payload['error'])[:500]}")
    if done.returncode != 0 or not isinstance(payload, dict):
        detail = (text or done.stderr.decode("utf-8", errors="replace").strip())[:500]
        raise SpawnError(f"Win32_Process.Create 失败: {detail}")
    rc, pid = payload.get("rc"), payload.get("pid")
    if rc != 0 or not isinstance(pid, int) or pid <= 0:
        raise SpawnError(
            f"Win32_Process.Create 失败: {_WMI_RETURN_CODES.get(rc, f'返回码 {rc}') if isinstance(rc, int) else rc}"
        )
    logger.debug("detached process spawned", pid=pid)
    return SpawnedProcess(pid, lambda: _pid_alive_windows(pid))
