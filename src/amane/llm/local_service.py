"""启动 / 中止 / 重启本机翻译服务 (如 Ollama) 并读它的日志.

边界:
- 不开机自启. 起服务只有两种时机: 界面上的操作, 以及翻译请求连不上 / 404 模型不存在之后 (``service_guard``, 用户 12-20 定:
  等条件满足再重试, 服务没起就由软件起); 后者只在 ``llm.local_service.enabled`` (用户已交给软件管理) 时才发生.
- 命令只来自配置 ``llm.local_service``, 接口不接受命令或参数.
- 只对本机生效: ``llm.base_url`` 的主机须是 127.0.0.1 / localhost / ::1.
- 服务进程脱离 Amane 的进程树 (见 ``service_process``), Amane 停止或开发版重启不会带走它.
- 中止前核对监听端口的进程确实是配置的可执行文件, 对不上就拒绝, 绝不按端口号乱杀别的程序.
"""

import asyncio
import contextlib
import ipaddress
import os
import shutil
import socket
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import httpx2
import structlog
from pydantic import BaseModel, Field

from ..db.models import TaskStatus
from ..dependencies.replacements import OLLAMA
from ..sr.gpu_guard import llm_task_types
from .availability import translation_gate
from .service_detect import DetectResult, configured_models_dir, detect_local_service
from .service_guard import BackendProbe
from .service_process import (
    SpawnedProcess,
    SpawnError,
    SpawnTimeout,
    listener_pid,
    process_exe,
    spawn_detached,
    terminate_tree,
)

if TYPE_CHECKING:
    from ..config import ConfigManager
    from ..config.manager import LocalServiceConfig
    from ..db.repository import Repository

logger = structlog.get_logger()

LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
DEFAULT_LOG_NAME = "translation-service.log"
LOG_TAIL_MAX_BYTES = 1024 * 1024
LOG_TAIL_MAX_LINES = 2000
_FAILURE_LOG_LINES = 15
_HTTP_TIMEOUT = httpx2.Timeout(3.0)
_CONNECT_PROBE_SECONDS = 0.5


class ServiceAction(StrEnum):
    START = "start"
    STOP = "stop"
    RESTART = "restart"


class ErrorCode(StrEnum):
    DISABLED = "disabled"
    """``local_service.enabled`` 关着."""
    NOT_LOCAL = "not_local"
    """``llm.base_url`` 不是本机."""
    BUSY = "busy"
    """另一个启停操作还在进行."""
    CONFIG = "config"
    """配置里的命令找不到."""
    MISMATCH = "mismatch"
    """监听端口的进程不是配置的可执行文件."""


class LocalServiceError(Exception):
    def __init__(self, code: ErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class LoadedModel(BaseModel):
    name: str
    size_vram: int | None = Field(default=None, description="占用的显存字节数 (``/api/ps`` 的 ``size_vram``)")
    expires_at: str | None = Field(default=None, description="闲置卸载时刻 (``/api/ps`` 的 ``expires_at``, 原样)")


class ProcessInfo(BaseModel):
    pid: int
    exe: str | None = Field(default=None, description="可执行文件完整路径; 读不到时为空")


class LastAction(BaseModel):
    action: ServiceAction
    at: datetime
    ok: bool
    message: str


class ServiceStatus(BaseModel):
    enabled: bool = Field(description="``llm.local_service.enabled``; 关着时不显示启停卡片, 启停接口拒绝")
    llm_enabled: bool = Field(description="``llm.enabled`` 且配了密钥 (翻译真的会发请求)")
    local: bool = Field(description="``llm.base_url`` 指向本机, 才允许从这里启停")
    port: int | None = None
    running: bool = Field(description="``GET /api/version`` 通")
    version: str | None = None
    process: ProcessInfo | None = Field(default=None, description="占着端口的进程")
    models: list[LoadedModel] = Field(default_factory=list, description="``/api/ps`` 里已加载的模型")
    last_action: LastAction | None = Field(default=None, description="本次运行以来最近一次启停操作; 重启 Amane 后清空")
    busy: ServiceAction | None = Field(default=None, description="正在进行的启停操作")
    warn_not_running: bool = Field(
        description="翻译会发请求、服务在本机且已交给 Amane 管理, 但服务没在运行: 新刮削的日文不会被翻译, 全局提示"
    )
    model: str = Field(default="", description="``llm.model``: 翻译配置的模型名")
    model_listed: bool | None = Field(
        default=None, description="配置的模型在服务的模型列表 (``/api/tags``) 里吗; 服务没在运行或列表取不到时为空"
    )
    models_dir_set: bool = Field(
        default=False,
        description="服务启动时是否有模型目录 (``OLLAMA_MODELS``: 设置里的环境变量, 或 Amane 进程 / 用户环境里的); 没有时服务只在默认目录找模型, 模型放别处会 404",
    )
    translation_pause: str | None = Field(
        default=None,
        description="翻译正在等条件: ``service_down`` (服务没起) / ``model_missing`` (模型不在列表里); 条件满足后自动恢复, 期间自动重译与纯翻译任务留队不跑. 没有在等为空",
    )
    translation_pause_since: datetime | None = Field(default=None, description="开始等的时刻")


class ActionResult(BaseModel):
    ok: bool
    message: str
    already_running: bool = False
    log_tail: list[str] = Field(default_factory=list, description="失败时日志末尾几行")
    status: ServiceStatus


class LogTail(BaseModel):
    path: str
    exists: bool
    size: int = Field(description="日志文件总字节数")
    modified_at: datetime | None = None
    lines: list[str] = Field(default_factory=list)
    truncated: bool = Field(default=False, description="文件比返回的内容长 (只读了尾部)")
    error: str | None = Field(default=None, description="读不到日志文件的原因 (没权限、被占用、路径是目录等)")


class ServiceImpact(BaseModel):
    queued: int = Field(description="排队中、会用到 LLM 的任务数")
    running: int = Field(description="运行中、会用到 LLM 的任务数")


class LocalEndpoint(BaseModel):
    host: str
    port: int

    @property
    def origin(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{host}:{self.port}"


def local_endpoint(base_url: str) -> LocalEndpoint | None:
    """``base_url`` 指向本机时返回主机与端口, 否则 None. 只认 127.0.0.1 / localhost / ::1."""
    try:
        parts = urlsplit(base_url.strip())
        host = parts.hostname
        port = parts.port
    except ValueError:
        return None
    if host is None or host.lower() not in LOCAL_HOSTS:
        return None
    if port is None:
        port = 443 if parts.scheme == "https" else 80
    return LocalEndpoint(host=host.lower(), port=port)


def parse_loaded_models(data: object) -> list[LoadedModel]:
    """``/api/ps`` 的响应; 形状不对的条目跳过."""
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, list):
        return []
    out: list[LoadedModel] = []
    for item in models:
        if not isinstance(item, dict):
            continue
        name = item.get("name") or item.get("model")
        if not isinstance(name, str) or not name:
            continue
        vram = item.get("size_vram")
        expires = item.get("expires_at")
        out.append(
            LoadedModel(
                name=name,
                size_vram=vram if isinstance(vram, int) and not isinstance(vram, bool) and vram >= 0 else None,
                expires_at=expires if isinstance(expires, str) else None,
            )
        )
    return out


def parse_tag_names(data: object) -> list[str] | None:
    """``/api/tags`` 的响应里的模型名; 形状不对返回 None (不是 Ollama 或出错), 空列表是「真的一个模型都没有」."""
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, list):
        return None
    names: list[str] = []
    for item in models:
        if isinstance(item, dict):
            name = item.get("name") or item.get("model")
            if isinstance(name, str) and name:
                names.append(name)
    return names


def model_in_list(model: str, names: list[str] | None) -> bool | None:
    """配置的模型名是否在列表里: 不带标签的名字等同 ``:latest``; 列表取不到返回 None."""
    if names is None:
        return None
    wanted = model.strip()
    if not wanted:
        return None
    alts = {wanted, f"{wanted}:latest"} if ":" not in wanted else {wanted}
    return any(n in alts for n in names)


def exe_matches(exe: str | None, command: str) -> bool:
    """监听进程的可执行文件是不是配置的那个: 完整路径相同, 或文件名 (不含扩展名, 不分大小写) 相同. 读不到路径一律不算."""
    if not exe or not command:
        return False
    if os.path.normcase(os.path.realpath(exe)) == os.path.normcase(os.path.realpath(command)):
        return True
    if Path(command).is_absolute() or Path(command).parent != Path():
        return False  # 配了带目录的路径: 只认这个文件, 不因同名放行别处的程序
    return Path(exe).stem.lower() == Path(command).stem.lower()


def read_log_tail(path: Path, lines: int, *, max_bytes: int = LOG_TAIL_MAX_BYTES) -> LogTail:
    """从文件尾部有界读取最多 ``lines`` 行 (最多 ``max_bytes`` 字节); UTF-8 解不了的字节换成替换字符."""
    lines = max(1, min(lines, LOG_TAIL_MAX_LINES))
    try:
        stat = path.stat()
    except FileNotFoundError:
        return LogTail(path=str(path), exists=False, size=0)
    except OSError as exc:
        return LogTail(path=str(path), exists=False, size=0, error=f"读不到日志文件: {exc}")
    offset = max(0, stat.st_size - max_bytes)
    try:
        with path.open("rb") as fh:
            fh.seek(offset)
            raw = fh.read(max_bytes)
    except (OSError, ValueError) as exc:  # 被占用、没权限、是目录等
        return LogTail(path=str(path), exists=True, size=stat.st_size, error=f"读不到日志文件: {exc}")
    text = raw.decode("utf-8", errors="replace")
    all_lines = text.splitlines()
    if offset > 0 and all_lines:
        all_lines = all_lines[1:]  # 起点落在一行中间, 头一行不完整
    truncated = offset > 0 or len(all_lines) > lines
    return LogTail(
        path=str(path),
        exists=True,
        size=stat.st_size,
        modified_at=datetime.fromtimestamp(stat.st_mtime, tz=UTC),
        lines=all_lines[-lines:],
        truncated=truncated,
    )


class LocalServiceManager:
    """每个运行时一个; 同一时刻只做一个启停操作, 其余直接拒绝 (``BUSY``). 配置每次调用时现读, 改设置即时生效."""

    def __init__(
        self,
        config: ConfigManager,
        repo: Repository,
        *,
        poll_interval: float = 0.5,
        stop_grace: float = 10.0,
        kill_wait: float = 5.0,
    ) -> None:
        self._config = config
        self._repo = repo
        self._poll = poll_interval
        self._stop_grace = stop_grace
        self._kill_wait = kill_wait
        self._lock = asyncio.Lock()
        self._busy: ServiceAction | None = None
        self._last: LastAction | None = None

    # ------------------------------------------------------------------ 查询

    async def status(self) -> ServiceStatus:
        llm = self._config.hot.llm
        ls = llm.local_service
        ep = local_endpoint(llm.base_url)
        llm_enabled = llm.enabled and bool(llm.api_key)
        gate = translation_gate()
        base = ServiceStatus(
            model=llm.model,
            models_dir_set=configured_models_dir(ls.env) is not None,
            translation_pause=str(gate.reason) if gate.reason is not None else None,
            translation_pause_since=datetime.fromtimestamp(gate.since, tz=UTC) if gate.since is not None else None,
            enabled=ls.enabled,
            llm_enabled=llm_enabled,
            local=ep is not None,
            port=ep.port if ep else None,
            running=False,
            last_action=self._last,
            busy=self._busy,
            warn_not_running=False,
        )
        if ep is None:
            return base
        version = await self._probe_version(ep)
        running = version is not None
        models = await self._probe_models(ep) if running else []
        listed = model_in_list(llm.model, await self._probe_tags(ep)) if running else None
        process: ProcessInfo | None = None
        pid = await asyncio.to_thread(listener_pid, ep.port)
        if pid is not None:
            process = ProcessInfo(pid=pid, exe=await asyncio.to_thread(process_exe, pid))
        return base.model_copy(
            update={
                "running": running,
                "version": version,
                "models": models,
                "model_listed": listed,
                "process": process,
                "warn_not_running": llm_enabled and ls.enabled and not running,
            }
        )

    async def detect(self) -> DetectResult:
        """探测可执行文件与环境变量 (只读); 服务不在本机时只给提示."""
        ep = local_endpoint(self._config.hot.llm.base_url)
        if ep is None:
            return DetectResult(
                notes=["翻译服务不在本机 (llm.base_url 不是 127.0.0.1 / localhost), 无需也无法在这里管理"]
            )
        return await asyncio.to_thread(detect_local_service, ep.port)

    async def impact(self) -> ServiceImpact:
        types = llm_task_types()
        queued = await self._repo.count_tasks(statuses=[TaskStatus.QUEUED], task_types=types)
        running = await self._repo.count_tasks(statuses=[TaskStatus.RUNNING], task_types=types)
        return ServiceImpact(queued=queued, running=running)

    def log_file(self) -> Path | None:
        """服务的日志文件; 没有交给 Amane 管理或设置不对时为空."""
        ls = self._config.hot.llm.local_service
        if not ls.enabled:
            return None
        try:
            return self._log_path(ls)
        except LocalServiceError:
            return None

    async def log_tail(self, lines: int) -> LogTail:
        ls = self._config.hot.llm.local_service
        if not ls.enabled:
            raise LocalServiceError(ErrorCode.DISABLED, _DISABLED_MESSAGE)
        return await asyncio.to_thread(read_log_tail, self._log_path(ls), lines)

    # ------------------------------------------------------------------ 操作

    async def start(self) -> ActionResult:
        return await self._operate(ServiceAction.START)

    async def stop(self) -> ActionResult:
        return await self._operate(ServiceAction.STOP)

    async def restart(self) -> ActionResult:
        return await self._operate(ServiceAction.RESTART)

    async def _operate(self, action: ServiceAction) -> ActionResult:
        ls, ep = self._require()
        if self._lock.locked():
            raise LocalServiceError(ErrorCode.BUSY, "另一个启停操作还在进行, 请稍候")
        async with self._lock:
            self._busy = action
            logger.info("local translation service action", action=str(action), port=ep.port)
            try:
                if action is ServiceAction.START:
                    ok, message, already, tail = await self._start(ls, ep)
                elif action is ServiceAction.STOP:
                    ok, message, tail = await self._stop(ls, ep)
                    already = False
                else:
                    ok, message, tail = await self._stop(ls, ep)
                    already = False
                    if ok:
                        ok, message2, already, tail = await self._start(ls, ep)
                        message = f"{message}; {message2}"
                    else:
                        message = f"重启未进行 (中止这一步没成功): {message}"
            except LocalServiceError as exc:
                self._record(action, False, exc.message)
                logger.warning("local translation service action rejected", action=str(action), reason=exc.message)
                raise
            finally:
                self._busy = None
            self._record(action, ok, message)
            (logger.info if ok else logger.warning)(
                "local translation service action finished", action=str(action), ok=ok, message=message
            )
            return ActionResult(
                ok=ok, message=message, already_running=already, log_tail=tail, status=await self.status()
            )

    def _record(self, action: ServiceAction, ok: bool, message: str) -> None:
        self._last = LastAction(action=action, at=datetime.now(UTC), ok=ok, message=message)

    def _require(self) -> tuple[LocalServiceConfig, LocalEndpoint]:
        llm = self._config.hot.llm
        ls = llm.local_service
        if not ls.enabled:
            raise LocalServiceError(ErrorCode.DISABLED, _DISABLED_MESSAGE)
        ep = local_endpoint(llm.base_url)
        if ep is None:
            raise LocalServiceError(ErrorCode.NOT_LOCAL, "翻译服务不在本机, 无法从这里启停")
        return ls, ep

    def _log_path(self, ls: LocalServiceConfig) -> Path:
        """日志文件: 空 = 日志目录下的默认名; 相对路径相对日志目录; 不许落在数据目录里 (那里有数据库与设置)."""
        log_dir = self._config.cold.log_dir
        if not ls.log_file:
            return log_dir / DEFAULT_LOG_NAME
        path = Path(ls.log_file)
        path = path if path.is_absolute() else log_dir / path
        data_dir = self._config.cold.data_dir
        if _is_within(path, data_dir) and not _is_within(path, log_dir):
            raise LocalServiceError(ErrorCode.CONFIG, f"日志文件不能放在数据目录里: {path}")
        return path

    # ------------------------------------------------------------------ 启动

    @staticmethod
    def start_env(ls: LocalServiceConfig) -> dict[str, str]:
        """起服务用的环境变量: 设置里的环境变量, 缺模型目录时用 Amane 进程 / 用户环境里的 ``OLLAMA_MODELS`` 补上 (12-15~12-19 的 404 就是起服务时没带它)."""
        env = dict(ls.env)
        if "OLLAMA_MODELS" not in env:
            found = configured_models_dir(env)
            if found:
                env["OLLAMA_MODELS"] = found
        return env

    async def _start(self, ls: LocalServiceConfig, ep: LocalEndpoint) -> tuple[bool, str, bool, list[str]]:
        version = await self._probe_version(ep)
        if version is not None:
            return True, f"已在运行 (版本 {version}), 未重复启动", True, []
        pid = await asyncio.to_thread(listener_pid, ep.port)
        if pid is not None:
            exe = await asyncio.to_thread(process_exe, pid)
            return (
                False,
                f"端口 {ep.port} 已被进程 {pid} ({exe or '路径未知'}) 占用, 但它没有响应 /api/version; 未启动. 先中止它或换端口",
                False,
                [],
            )
        command = _resolve_command(await self._program(ls))
        log = self._log_path(ls)
        argv = [command, *ls.args]
        cwd = Path(command).parent if Path(command).is_absolute() else None
        env = self.start_env(ls)
        if "OLLAMA_MODELS" not in env:
            logger.warning(
                "local translation service starts without a models directory",
                detail="no OLLAMA_MODELS in settings or environment",
            )
        spawned: SpawnedProcess | None = None
        try:
            spawned = await asyncio.to_thread(_spawn_with_banner, argv, env, log, cwd)
        except SpawnTimeout as exc:  # (fork) 进程可能已经起来了: 照样等它响应, 不直接报启动失败
            logger.warning("local translation service spawn timed out, probing", error=str(exc), command=command)
        except (SpawnError, OSError) as exc:
            return False, f"启动失败: {exc}", False, await self._tail_lines(log)
        else:
            logger.info("local translation service spawned", pid=spawned.pid, command=command, log=str(log))
        loop = asyncio.get_running_loop()
        deadline = loop.time() + ls.start_timeout
        while True:
            version = await self._probe_version(ep)
            if version is not None:
                return True, f"已启动 (版本 {version})", False, []
            if spawned is not None and not spawned.is_alive():
                # 给它最后一次机会: 进程可能刚好在探测之后才开始监听.
                version = await self._probe_version(ep)
                if version is not None:
                    return True, f"已启动 (版本 {version})", False, []
                return False, "服务进程启动后马上退出了, 看下面的日志", False, await self._tail_lines(log)
            if loop.time() >= deadline:
                state = "进程还在, 可能仍在加载" if spawned is not None else "启动命令超时, 不确定进程起没起来"
                return (
                    False,
                    f"等了 {ls.start_timeout:g} 秒仍没有响应 /api/version ({state}); 没有被强行结束",
                    False,
                    await self._tail_lines(log),
                )
            await asyncio.sleep(self._poll)

    # ------------------------------------------------------------------ 中止

    async def _stop(self, ls: LocalServiceConfig, ep: LocalEndpoint) -> tuple[bool, str, list[str]]:
        pid = await asyncio.to_thread(listener_pid, ep.port)
        if pid is None:
            version = await self._probe_version(ep)
            if version is not None:
                # 端口通、服务有响应, 但读不到谁在监听 (如 systemd 下别的用户起的服务, 权限不够): 不能说成已中止.
                return (
                    False,
                    f"端口 {ep.port} 上有服务在响应 (版本 {version}), 但读不到监听它的进程 (可能权限不足), 未中止",
                    [],
                )
            return True, "服务没有在运行", []
        exe = await asyncio.to_thread(process_exe, pid)
        if not self._is_service(exe, ls):
            raise LocalServiceError(
                ErrorCode.MISMATCH,
                f"端口 {ep.port} 上的进程 {pid} ({exe or '读不到可执行文件路径'}) 不是配置的 {ls.command}, 已拒绝中止",
            )
        delivered = await asyncio.to_thread(terminate_tree, pid, force=False)
        if delivered and await self._wait_released(ep.port, self._stop_grace):
            return True, f"已中止进程 {pid} 及其子进程", []
        # 温和结束没送达 (如 Windows 上无窗口的进程) 或超时没退: 强制结束整棵树.
        # 动手前重核对: 等待期间端口可能已换了别的进程 (pid 被复用), 只杀仍是同一个、仍是配置那个程序的.
        current = await asyncio.to_thread(listener_pid, ep.port)
        if current is None:
            return True, f"已中止进程 {pid} 及其子进程", []
        if current != pid or not self._is_service(await asyncio.to_thread(process_exe, current), ls):
            return False, f"端口 {ep.port} 上的进程已变为 {current}, 不再强制结束", []
        await asyncio.to_thread(terminate_tree, pid, force=True)
        if await self._wait_released(ep.port, self._kill_wait):
            return True, f"已强制结束进程 {pid} 及其子进程", []
        return False, f"进程 {pid} 仍占着端口 {ep.port}, 没能结束", []

    async def _program(self, ls: LocalServiceConfig) -> str:
        """「依赖项」页更新过时用更新到的版本, 否则用设置里的程序."""
        updated = await asyncio.to_thread(OLLAMA.updated_path, self._config.cold.data_dir)
        return str(updated) if updated is not None else ls.command

    def _is_service(self, exe: str | None, ls: LocalServiceConfig) -> bool:
        """占着端口的是不是翻译服务: 设置里的程序, 或「依赖项」页下载的某个版本."""
        return exe_matches(exe, ls.command) or OLLAMA.owns(self._config.cold.data_dir, exe)

    async def _wait_released(self, port: int, seconds: float) -> bool:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds
        while True:
            if await asyncio.to_thread(listener_pid, port) is None:
                return True
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(min(self._poll, 0.25))

    # ------------------------------------------------------------------ 探测

    async def _reachable_origin(self, ep: LocalEndpoint) -> str | None:
        """本机上能连通该端口的地址拼成的 origin; 都连不上返回 None.

        ``localhost`` 在 Windows 上先解析出 ``::1``, 而 Ollama 只听 ``127.0.0.1``: 逐个地址各自试连 (各限 0.5 秒) 才不会把在跑的
        服务误判成没运行. 先试连也是因为 Windows 连没人监听的本机端口要等约 2 秒才报拒绝, 监听着的端口立刻接受.
        """
        for host in await self._candidate_hosts(ep):
            try:
                _, writer = await asyncio.wait_for(
                    asyncio.open_connection(host, ep.port), timeout=_CONNECT_PROBE_SECONDS
                )
            except OSError, TimeoutError:
                continue
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()
            return LocalEndpoint(host=host, port=ep.port).origin
        return None

    @staticmethod
    async def _candidate_hosts(ep: LocalEndpoint) -> list[str]:
        if ep.host != "localhost":
            return [ep.host]
        try:
            infos = await asyncio.to_thread(socket.getaddrinfo, ep.host, ep.port, 0, socket.SOCK_STREAM)
        except OSError:
            return ["127.0.0.1", "::1"]
        hosts: list[str] = []
        for info in infos:
            addr = str(info[4][0])
            try:
                loopback = ipaddress.ip_address(addr.split("%", 1)[0]).is_loopback
            except ValueError:
                loopback = False
            if loopback and addr not in hosts:
                hosts.append(addr)
        return hosts or ["127.0.0.1", "::1"]

    async def _probe_version(self, ep: LocalEndpoint) -> str | None:
        origin = await self._reachable_origin(ep)
        if origin is None:
            return None
        try:
            async with httpx2.AsyncClient(timeout=_HTTP_TIMEOUT, trust_env=False) as client:
                resp = await client.get(f"{origin}/api/version")
            data = resp.json() if resp.status_code == 200 else None
        except httpx2.HTTPError, ValueError:
            return None
        version = data.get("version") if isinstance(data, dict) else None
        return version if isinstance(version, str) and version else None

    async def _probe_models(self, ep: LocalEndpoint) -> list[LoadedModel]:
        origin = await self._reachable_origin(ep)
        if origin is None:
            return []
        try:
            async with httpx2.AsyncClient(timeout=_HTTP_TIMEOUT, trust_env=False) as client:
                resp = await client.get(f"{origin}/api/ps")
            data = resp.json() if resp.status_code == 200 else None
        except httpx2.HTTPError, ValueError:
            return []
        return parse_loaded_models(data)

    async def _probe_tags(self, ep: LocalEndpoint) -> list[str] | None:
        """``/api/tags`` 列出的模型名 (本机已下载、能用的模型); 取不到返回 None."""
        origin = await self._reachable_origin(ep)
        if origin is None:
            return None
        try:
            async with httpx2.AsyncClient(timeout=_HTTP_TIMEOUT, trust_env=False) as client:
                resp = await client.get(f"{origin}/api/tags")
            data = resp.json() if resp.status_code == 200 else None
        except httpx2.HTTPError, ValueError:
            return None
        return parse_tag_names(data)

    async def _tail_lines(self, log: Path) -> list[str]:
        tail = await asyncio.to_thread(read_log_tail, log, _FAILURE_LOG_LINES)
        return tail.lines


class ManagerTranslationBackend:
    """``service_guard.TranslationBackend`` 的实现: 把 ``LocalServiceManager`` 的启停与探测交给看守."""

    def __init__(self, manager: LocalServiceManager) -> None:
        self._manager = manager

    async def probe(self) -> BackendProbe:
        m = self._manager
        llm = m._config.hot.llm
        ls = llm.local_service
        ep = local_endpoint(llm.base_url)
        active = llm.enabled and bool(llm.api_key) and llm.provider == "api"  # (fork, Q586)
        config = f"{llm.api_type}|{llm.base_url}|{llm.model}"
        if ep is None:
            return BackendProbe(
                active=active, local=False, managed=False, running=True, listed=None, models_dir=None, config=config
            )
        running = await m._probe_version(ep) is not None
        listed = model_in_list(llm.model, await m._probe_tags(ep)) if running else None
        return BackendProbe(
            active=active,
            local=True,
            managed=ls.enabled,
            running=running,
            listed=listed,
            models_dir=m.start_env(ls).get("OLLAMA_MODELS"),
            config=config,
        )

    async def start(self) -> bool:
        try:
            return (await self._manager.start()).ok
        except LocalServiceError as exc:
            logger.warning("translation service auto start rejected", reason=exc.message)
            return False

    async def restart(self) -> bool:
        try:
            return (await self._manager.restart()).ok
        except LocalServiceError as exc:
            logger.warning("translation service auto restart rejected", reason=exc.message)
            return False


_DISABLED_MESSAGE = "未启用本机翻译服务管理 (设置 › 依赖项 › 本机翻译服务)"


def _is_within(path: Path, root: Path) -> bool:
    try:
        return os.path.normcase(os.path.realpath(path)).startswith(
            os.path.normcase(os.path.realpath(root)).rstrip("\\/") + os.sep
        )
    except OSError, ValueError:
        return True  # 判不出来就按「在目录内」处理 (拒绝), 不放行


def _resolve_command(command: str) -> str:
    path = Path(command)
    if path.is_absolute() or path.parent != Path():
        if path.is_file():
            return str(path)
        raise LocalServiceError(ErrorCode.CONFIG, f"找不到可执行文件: {command}")
    found = shutil.which(command)
    if found is None:
        raise LocalServiceError(ErrorCode.CONFIG, f"在 PATH 里找不到: {command}")
    return found


def _spawn_with_banner(argv: list[str], env: dict[str, str], log: Path, cwd: Path | None) -> SpawnedProcess:
    log.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
    with log.open("a", encoding="utf-8") as fh:
        fh.write(f"=== amane 于 {stamp} 启动 ===\n")
    return spawn_detached(argv, env=env, log_path=log, cwd=cwd)
