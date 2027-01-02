"""探测本机翻译服务 (Ollama) 的可执行文件, 以及能读到的环境变量.

只读: 不启动、不改动任何东西. 所有对系统的访问都经参数注入, 测试里换成假 PATH / 假目录 / 假进程.
"""

import os
import shutil
import sys
from collections.abc import Callable, Mapping
from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, Field

from .service_process import listener_pid, process_exe

OLLAMA_PORT = 11434
OLLAMA_ENV_NAMES = (
    "OLLAMA_MODELS",
    "OLLAMA_MAX_LOADED_MODELS",
    "OLLAMA_NUM_PARALLEL",
    "OLLAMA_KEEP_ALIVE",
    "OLLAMA_FLASH_ATTENTION",
)
MODELS_HINT = (
    "如果模型放在非默认目录, 需要在「环境变量」里填 OLLAMA_MODELS (模型所在目录), 否则启动后看不到已下载的模型"
)


class DetectSource(StrEnum):
    LISTENING = "listening_process"
    PATH = "path"
    INSTALL_DIR = "install_dir"


class Candidate(BaseModel):
    path: str
    source: DetectSource
    running: bool = Field(default=False, description="就是现在占着服务端口的那个进程")
    confirmed: bool = Field(
        default=False, description="文件名确实是 ollama; 否则只是占着端口的某个程序, 无法确认是翻译服务, 不会被自动填写"
    )


class DetectResult(BaseModel):
    kind: str | None = Field(default=None, description="识别出的服务类型 (目前只有 ollama), 认不出为空")
    candidates: list[Candidate] = Field(default_factory=list, description="按可信度从高到低")
    env: dict[str, str] = Field(default_factory=dict, description="读到的 OLLAMA_* 环境变量 (只含白名单里的名字)")
    notes: list[str] = Field(default_factory=list, description="给用户看的中文提示")

    @property
    def best(self) -> str | None:
        """可以自动填写的路径: 只认文件名确实是 ollama 的候选, 占着端口的无关程序不算."""
        return next((c.path for c in self.candidates if c.confirmed), None)


def _install_dirs(environ: Mapping[str, str]) -> list[Path]:
    """常见安装位置; 全部由环境变量拼出, 不写死用户名."""
    out: list[Path] = []
    local = environ.get("LOCALAPPDATA")
    if local:
        out.append(Path(local) / "Programs" / "Ollama")
    for var in ("ProgramFiles", "ProgramW6432"):
        base = environ.get(var)
        if base:
            out.append(Path(base) / "Ollama")
    home = environ.get("USERPROFILE") or environ.get("HOME")
    if home:
        out.append(Path(home) / ".local" / "bin")
    out += [
        Path("/usr/local/bin"),
        Path("/usr/bin"),
        Path("/opt/homebrew/bin"),
        Path("/Applications/Ollama.app/Contents/Resources"),
    ]
    return out


def _read_user_env_windows(name: str) -> str | None:
    if sys.platform != "win32":
        return None
    import winreg  # noqa: PLC0415  # 延后加载: 重依赖或平台专用

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            value, _ = winreg.QueryValueEx(key, name)
    except OSError:
        return None
    return value if isinstance(value, str) and value else None


def _read_process_env_linux(pid: int) -> dict[str, str]:
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return {}
    out: dict[str, str] = {}
    for item in raw.split(b"\0"):
        name, sep, value = item.partition(b"=")
        if sep:
            out[name.decode("utf-8", "replace")] = value.decode("utf-8", "replace")
    return out


def configured_models_dir(
    configured: Mapping[str, str],
    *,
    environ: Mapping[str, str] | None = None,
    user_env: Callable[[str], str | None] = _read_user_env_windows,
) -> str | None:
    """服务启动时会用到的模型目录 (``OLLAMA_MODELS``): 先看 ``llm.local_service.env``, 再看 Amane 进程的环境与 Windows 用户环境变量; 都没有为 ``None``.

    没有模型目录时服务只会在默认目录里找模型, 模型放在别处就会 404 (「模型不存在」); 状态里据此在启动前报出.
    """
    environ = os.environ if environ is None else environ
    return configured.get("OLLAMA_MODELS") or environ.get("OLLAMA_MODELS") or user_env("OLLAMA_MODELS") or None


def detect_local_service(
    port: int | None,
    *,
    environ: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] = shutil.which,
    listener: Callable[[int], int | None] = listener_pid,
    exe_of: Callable[[int], str | None] = process_exe,
    proc_env: Callable[[int], dict[str, str]] = _read_process_env_linux,
    user_env: Callable[[str], str | None] = _read_user_env_windows,
) -> DetectResult:
    """按顺序找可执行文件: 占着端口的进程 -> PATH -> 常见安装位置. 找不到的来源跳过, 不抛错."""
    environ = os.environ if environ is None else environ
    result = DetectResult()
    seen: set[str] = set()

    def add(path: str | None, source: DetectSource, *, running: bool = False) -> None:
        if not path:
            return
        key = os.path.normcase(os.path.normpath(path))
        if key in seen:
            return
        p = Path(path)
        if not p.is_file():
            return
        seen.add(key)
        result.candidates.append(
            Candidate(path=str(p), source=source, running=running, confirmed=p.stem.lower() == "ollama")
        )

    pid: int | None = None
    exe: str | None = None
    if port is not None:
        try:
            pid = listener(port)
            exe = exe_of(pid) if pid is not None else None
        except OSError:
            pid = exe = None
    if exe:
        add(exe, DetectSource.LISTENING, running=True)
    is_ollama = port == OLLAMA_PORT or (exe is not None and Path(exe).stem.lower() == "ollama")
    if is_ollama:
        result.kind = "ollama"
        for name in ("ollama", "ollama.exe"):
            add(which(name), DetectSource.PATH)
        exe_names = ("ollama.exe", "ollama")
        for d in _install_dirs(environ):
            for name in exe_names:
                add(str(d / name), DetectSource.INSTALL_DIR)
        for name in OLLAMA_ENV_NAMES:
            value = environ.get(name) or user_env(name)
            if value:
                result.env[name] = value
        if pid is not None:
            try:
                for name, value in proc_env(pid).items():
                    if name in OLLAMA_ENV_NAMES and value:
                        result.env[name] = value
            except OSError:
                pass
        if "OLLAMA_MODELS" not in result.env:
            result.notes.append(MODELS_HINT)
    elif port is not None and not result.candidates:
        result.notes.append("认不出这是什么服务 (只认 Ollama): 请手动填写可执行文件的完整路径")
    if not result.candidates:
        result.notes.append(
            "没有找到可执行文件: 请手动填写完整路径, 例如 Ollama 默认装在 %LOCALAPPDATA%\\Programs\\Ollama\\ollama.exe"
        )
    return result
