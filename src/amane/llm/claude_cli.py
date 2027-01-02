"""通过本机 Claude Code 无界面模式 (``claude -p``) 发请求, 走订阅登录而不是 API 密钥.

每次请求起一个子进程: 禁用全部工具、不读任何设置与项目上下文、不留会话记录, 用户提示经 stdin 以 UTF-8 字节传入.
用 ``asyncio.to_thread(subprocess.run)`` 而不是 asyncio 子进程: Windows 上 uvicorn 可能跑在不支持子进程的 SelectorEventLoop 上.
用量限额耗尽时不再重试, 进入冷却; 冷却期间一律返回 None, 由调用方把字段转人工.

(fork) 型号可以按次给 (同一个客户端的并发上限与冷却照旧共用). 问备用型号就是换一个 ``model`` 再调一次:
新起的子进程, 命令行只有 ``--model`` 不同, 不续接任何会话, 不带上一次的回答.
"""

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import structlog

from ..config import NfoImportConfig
from ..enums import QUOTA_COOLDOWN_FAILURE, QUOTA_EXHAUSTED_FAILURE
from ..utils.claude_models import alias_line, latest_line, model_line, version_of
from . import offline
from .fallback import (
    CLI_BLOCKED,
    CLI_CANNOT_RUN,
    CLI_EMPTY,
    CLI_NO_RESULT,
    CLI_NOT_FOUND,
    CLI_TIMEOUT,
    FailureCause,
    classify_cli_failure,
    cli_error_category,
)

logger = structlog.get_logger()

_STRIPPED_ENV = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "CLAUDECODE",
    "ANTHROPIC_MODEL",
    "ANTHROPIC_SMALL_FAST_MODEL",
)
"""去掉这些变量, 确保走订阅登录而不是被它们改走 API, 型号也只由命令行决定."""

_STRIPPED_ENV_PREFIXES = ("CLAUDE_CODE_", "CLAUDE_AGENT_SDK_", "ANTHROPIC_DEFAULT_")
"""(fork) ``ANTHROPIC_DEFAULT_*_MODEL`` 会改掉 ``--model opus`` 这类别名指向的型号, 「最新」就不是最新了.

以这些开头的变量也去掉: 开发版常由某个 Claude 会话起的脚本重启, 会继承那个会话的变量 (宿主授权、会话账号、
OAuth 令牌等). 子进程 ``claude`` 读到它们就会用那个会话的身份 (可能是已换掉的旧账号) 而不是本机登录的订阅,
12-16 就因此在本机已换号后仍拿到旧账号的「本周到顶」. 去掉后一律按本机 ``claude`` 的登录走 (``CLAUDE_CONFIG_DIR`` 保留)."""

_LIMIT_PATTERNS = (
    re.compile(r"you(?:'|\u2019)?ve hit your\b"),  # "You've hit your limit · resets 3pm (...)"
    re.compile(r"\busage limit reached\b"),  # "Claude AI usage limit reached|<epoch>"
    re.compile(r"\bclaude ai usage limit\b"),
    re.compile(r"\bcredit balance is too low\b"),
    re.compile(r"\blimit\b[^\n]{0,40}\bresets?\s+(?:at\s+)?\d{1,2}(?::\d{2})?\s*(?:am|pm)\b"),  # 带重置时刻的那句
)
"""只认 CLI 自己的限额提示格式 (Q225: 单凭 "resets" / "rate limit" 这类宽词, 别的报错也会被当成用量到顶而进冷却)."""
DEFAULT_COOLDOWN = timedelta(minutes=30)
_MIN_COOLDOWN = timedelta(minutes=1)
_MAX_COOLDOWN = timedelta(days=7)
_ATTEMPTS = 2
_LIMIT_LOG_CHARS = 500

_RESET_CLOCK = re.compile(
    r"resets?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?(?:\s*\(([A-Za-z_]+/[A-Za-z_]+(?:/[A-Za-z_]+)?)\))?",
    re.IGNORECASE,
)
_MONTHS = {
    m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)
}
_RESET_DATED = re.compile(
    r"resets?\s+(?:at\s+)?([A-Za-z]{3})[A-Za-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?"
    r"(?:,?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?)?(?:\s*\(([A-Za-z_]+/[A-Za-z_]+(?:/[A-Za-z_]+)?)\))?",
    re.IGNORECASE,
)
"""带日期的重置时刻: ``resets Dec 18, 11am (America/New_York)`` (周限额); 没写时刻的 ``resets Dec 18`` 按当天 0 点."""
_RESET_EPOCH = re.compile(r"limit reached\|(\d{10})")

_CREATE_NO_WINDOW = 0x08000000
_PARTIAL_TAIL_CHARS = 300
"""(fork) 超时日志里每路输出只留结尾这么多字符."""


@dataclass(frozen=True)
class _Outcome:
    text: str | None = None
    error: str = ""
    limited_until: datetime | None = None
    limited: bool = False
    model: str | None = None
    category: str = ""
    """失败类别 (给调用方写进裁决记录的短词, 不含原始报错): ``fallback.CLI_*`` 或「CLI 退出码 N」."""
    stop_reason: str | None = None
    partial: str = ""
    """(fork) 超时时已经收到的 stdout / stderr 摘要 (``_partial_output``), 只写日志."""


@dataclass(frozen=True)
class CliAnswer:
    text: str | None
    model: str | None = None
    """实际作答的模型 (结果里 ``modelUsage`` 输出最多的那个); 读不到为 None."""
    failure: str = ""
    """没拿到正文时的失败类别 (短词, 不含原始报错); 成功为空."""
    stop_reason: str | None = None
    """(fork) 结果里的 ``stop_reason`` (如 ``end_turn`` / ``max_tokens``); 没给为 None."""
    by_cli_fallback: bool = False
    """(fork) ``model`` 是 ``--fallback-model`` 给的那个: Claude Code 自己换过了, 调用方不用再换一次."""


_BLOCK_MARKERS = ("safeguards flagged", "flagged this message", "usage policy")


_KILL_TIMEOUT = 20.0


def _kill_tree(pid: int) -> None:
    """``taskkill /T /F``; 杀不成只记日志."""
    taskkill = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "taskkill.exe"
    try:
        subprocess.run(
            [str(taskkill), "/T", "/F", "/PID", str(pid)],
            capture_output=True,
            timeout=_KILL_TIMEOUT,
            creationflags=_CREATE_NO_WINDOW,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as e:
        logger.warning("taskkill failed", error_type=type(e).__name__)


def _run_tree(
    args: list[str], *, input: bytes, timeout: float, cwd: Path, env: dict[str, str], creationflags: int, **_: Any
) -> subprocess.CompletedProcess[bytes]:
    """(fork) 同 ``subprocess.run(capture_output=True)``, 但超时杀掉整棵进程树: 只杀直接子进程时,
    孙进程还占着输出管道, 调用要等它自己退出才返回."""
    with subprocess.Popen(
        args,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=cwd,
        env=env,
        creationflags=creationflags,
    ) as proc:
        try:
            stdout, stderr = proc.communicate(input, timeout=timeout)
        except subprocess.TimeoutExpired as expired:
            try:
                _kill_tree(proc.pid)
            finally:
                proc.kill()  # taskkill 起不来也要杀掉直接子进程, 否则退出 ``with`` 时一直等它
            try:
                stdout, stderr = proc.communicate(timeout=_KILL_TIMEOUT)
            except subprocess.TimeoutExpired:  # 别的进程还占着管道
                stdout, stderr = expired.stdout, expired.stderr
            raise subprocess.TimeoutExpired(args, timeout, output=stdout, stderr=stderr) from None
    return subprocess.CompletedProcess(args, proc.returncode, stdout, stderr)


def _partial_output(error: subprocess.TimeoutExpired) -> str:
    """(fork) 超时前收到的输出: 各路的字节数与结尾片段; 两路都没有输出时写明, 说明卡在拿到任何回应之前."""
    parts: list[str] = []
    for name, data in (("stdout", error.stdout), ("stderr", error.stderr)):
        raw = data.encode("utf-8", errors="replace") if isinstance(data, str) else (data or b"")
        if raw:
            tail = raw.decode("utf-8", errors="replace")[-_PARTIAL_TAIL_CHARS:]
            parts.append(f"{name} {len(raw)} bytes: {tail}")
    return "; ".join(parts) or "no output"


def is_content_blocked(text: str) -> bool:
    """报错文本是内容审核拦截 (如「API Error: ... safeguards flagged this message」)."""
    lowered = text.lower()
    return any(marker in lowered for marker in _BLOCK_MARKERS)


def answer_model(result: dict | None) -> str | None:
    usage = result.get("modelUsage") if result is not None else None
    if not isinstance(usage, dict) or not usage:
        return None

    def output_tokens(name: str) -> float:
        item = usage.get(name)
        value = item.get("outputTokens") if isinstance(item, dict) else None
        return float(value) if isinstance(value, (int, float)) else 0.0

    return max(sorted(usage), key=output_tokens)


def _stop_reason(result: dict | None) -> str | None:
    value = result.get("stop_reason") if result is not None else None
    return value if isinstance(value, str) else None


def _failure_category(detail: str, result: dict | None, returncode: int) -> str:
    """(fork) 失败的 (非额度) 结果归类: 拦截与拒答, 认得出的接口错误, 否则按退出码."""
    if is_content_blocked(detail) or _stop_reason(result) == "refusal":
        return CLI_BLOCKED
    if (category := cli_error_category(detail)) is not None:
        return category
    status = result.get("api_error_status") if result is not None else None
    if isinstance(status, int) and (category := cli_error_category(f"API Error: {status}")) is not None:
        return category
    return f"CLI 退出码 {returncode}" if returncode != 0 else CLI_NO_RESULT


def _answered_by_fallback(answered: str | None, model: str, fallback_model: str | None) -> bool:
    """(fork) 作答型号是给 ``--fallback-model`` 的那个而不是主用."""
    if answered is None or fallback_model is None:
        return False
    answered, fallback_model = answered.split("[")[0], fallback_model.split("[")[0]
    got, primary, wanted = version_of(answered), version_of(model), version_of(fallback_model)
    if got is not None and primary is not None:
        return got[:2] != primary[:2] and model_line(answered) == model_line(fallback_model)
    if got is not None and wanted is not None:
        return got[:2] == wanted[:2]
    line = alias_line(fallback_model)
    return line is not None and line != alias_line(model) and model_line(answered) == f"claude-{line}"


def is_usage_limited(text: str) -> bool:
    lowered = text.lower()
    return any(pattern.search(lowered) for pattern in _LIMIT_PATTERNS)


def _parse_dated_reset(text: str, now: datetime) -> datetime | None:
    m = _RESET_DATED.search(text)
    if m is None or m.group(1).lower() not in _MONTHS:
        return None
    hour = int(m.group(3) or 0)
    minute = int(m.group(4) or 0)
    meridiem = (m.group(5) or "").lower()
    if meridiem == "pm" and hour < 12:
        hour += 12
    elif meridiem == "am" and hour == 12:
        hour = 0
    if hour > 23 or minute > 59:
        return None
    zone = now.tzinfo
    if m.group(6):
        try:
            zone = ZoneInfo(m.group(6))
        except Exception:
            zone = now.tzinfo
    local_now = now.astimezone(zone)
    # 提示里只有月日: 取离现在最近的那一年 (Q613: 1 月 1 日读到 "Dec 31" 是去年的, 不是 12 个月后); 刚过的由调用方按最小冷却
    candidates: list[datetime] = []
    for year in (local_now.year - 1, local_now.year, local_now.year + 1):
        try:
            candidates.append(
                local_now.replace(
                    year=year,
                    month=_MONTHS[m.group(1).lower()],
                    day=int(m.group(2)),
                    hour=hour,
                    minute=minute,
                    second=0,
                    microsecond=0,
                )
            )
        except ValueError:  # 这一年没有这一天
            continue
    return min(candidates, key=lambda at: abs(at - local_now), default=None)


def parse_reset_time(text: str, now: datetime) -> datetime | None:
    """从限额提示里读重置时刻; 读不出返回 None. ``now`` 须带时区."""
    epoch = _RESET_EPOCH.search(text)
    if epoch is not None:
        return datetime.fromtimestamp(int(epoch.group(1)), tz=now.tzinfo)
    dated = _parse_dated_reset(text, now)
    if dated is not None:
        return dated
    m = _RESET_CLOCK.search(text)
    if m is None:
        return None
    hour = int(m.group(1))
    minute = int(m.group(2) or 0)
    meridiem = (m.group(3) or "").lower()
    if meridiem == "pm" and hour < 12:
        hour += 12
    elif meridiem == "am" and hour == 12:
        hour = 0
    if hour > 23 or minute > 59:
        return None
    zone = now.tzinfo
    if m.group(4):
        try:
            zone = ZoneInfo(m.group(4))
        except Exception:
            zone = now.tzinfo
    local_now = now.astimezone(zone)
    target = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= local_now:
        target += timedelta(days=1)
    return target


def parse_result(stdout: bytes) -> dict | None:
    """stdout 里取 ``type == "result"`` 的 JSON 对象 (取最后一个); 前后可有别的对象或杂字."""
    text = stdout.decode("utf-8", errors="replace")
    decoder = json.JSONDecoder()
    found: dict | None = None
    pos = text.find("{")
    while pos != -1:
        try:
            obj, end = decoder.raw_decode(text, pos)
        except ValueError:
            pos = text.find("{", pos + 1)
            continue
        if isinstance(obj, dict) and obj.get("type") == "result":
            found = obj
        pos = text.find("{", end)
    return found


class ClaudeCliClient:
    def __init__(
        self,
        *,
        model: str,
        path: str | None = None,
        max_concurrency: int = 5,
        timeout: float = 180.0,
        workdir: str | None = None,
    ) -> None:
        self._model = model
        self._path = path
        self._timeout = timeout
        self._workdir = Path(workdir) if workdir else Path(tempfile.gettempdir()) / "amane-claude-cli"
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._cooldown_until: datetime | None = None
        self._missing_logged = False

    def _executable(self) -> str | None:
        return shutil.which(self._path or "claude")

    def _env(self) -> dict[str, str]:
        return {
            k: v for k, v in os.environ.items() if k not in _STRIPPED_ENV and not k.startswith(_STRIPPED_ENV_PREFIXES)
        }

    def _args(self, exe: str, system: str, model: str | None = None, fallback_model: str | None = None) -> list[str]:
        args = [
            exe,
            "-p",
            "--tools",
            "",
            "--setting-sources",
            "",
            "--strict-mcp-config",
            "--no-session-persistence",
            "--output-format",
            "json",
            "--system-prompt",
            system,
        ]
        if model := self._model if model is None else model:
            # claude-opus-latest → opus: Claude Code 的别名总是指向它认得的最新型号.
            model = latest_line(model) or model
            args += ["--model", model]
            # (fork) 过载 / 型号不可用时 Claude Code 在同一进程里换; 和主用写法相同它会报错, 没给主用时不知道是否相同.
            if fallback_model and (backup := latest_line(fallback_model) or fallback_model) != model:
                args += ["--fallback-model", backup]
        return args

    def _run(self, args: list[str], user: str, timeout: float) -> _Outcome:
        """在工作线程里跑一次; 不抛异常."""
        try:
            self._workdir.mkdir(parents=True, exist_ok=True)
            # (fork) 底下可能还有占着输出管道的子进程, 超时要连它一起杀
            run = _run_tree if sys.platform == "win32" else subprocess.run
            proc = run(
                args,
                input=user.encode("utf-8"),
                capture_output=True,
                timeout=timeout,
                cwd=self._workdir,
                env=self._env(),
                creationflags=_CREATE_NO_WINDOW if sys.platform == "win32" else 0,
                check=False,
            )
        except subprocess.TimeoutExpired as e:
            # (fork) 超时前已经收到的输出一并带回 (分清卡在启动、等回应还是输出到一半)
            return _Outcome(error=f"timeout after {timeout:g}s", category=CLI_TIMEOUT, partial=_partial_output(e))
        except OSError as e:
            return _Outcome(error=f"cannot run claude: {e}", category=CLI_CANNOT_RUN)
        stderr = proc.stderr.decode("utf-8", errors="replace")
        result = parse_result(proc.stdout)
        body = ""
        if result is not None:
            raw = result.get("result")
            body = raw if isinstance(raw, str) else ""
        failed = proc.returncode != 0 or result is None or bool(result.get("is_error"))
        if failed:
            detail = " ".join(part for part in (body, stderr, proc.stdout.decode("utf-8", errors="replace")) if part)
            if is_usage_limited(detail):  # 429 本身不够: 还要正文是 CLI 的限额提示 (别的 429 / 网关限流不进冷却)
                now = datetime.now().astimezone()
                until = parse_reset_time(detail, now)
                return _Outcome(error=detail[:_LIMIT_LOG_CHARS], limited=True, limited_until=until)
            reason = f"exit {proc.returncode}" if proc.returncode != 0 else "no result"
            return _Outcome(
                error=f"{reason}: {(body or stderr)[:200]}",
                category=_failure_category(detail, result, proc.returncode),
                model=answer_model(result),
                stop_reason=_stop_reason(result),
            )
        model, stop_reason = answer_model(result), _stop_reason(result)
        if stop_reason == "refusal":  # (fork) 分类器拒答: 退出码正常, 正文可能为空
            return _Outcome(error="refused", category=CLI_BLOCKED, model=model, stop_reason=stop_reason)
        if not body.strip():
            return _Outcome(error="empty result", category=CLI_EMPTY, model=model, stop_reason=stop_reason)
        return _Outcome(text=body, model=model, stop_reason=stop_reason)

    def _enter_cooldown(self, until: datetime | None, raw_error: str = "") -> None:
        now = datetime.now().astimezone()
        if until is None:
            until = now + DEFAULT_COOLDOWN
        until = min(max(until, now + _MIN_COOLDOWN), now + _MAX_COOLDOWN)
        if self._cooldown_until is not None and self._cooldown_until > now:
            return  # 并发请求同时撞上限额: 只记一次
        self._cooldown_until = until
        offline.publish_cli_cooldown(until)  # (fork) 重算子进程之间共用冷却
        logger.warning(
            "claude cli usage limited, falling back to manual review until " + until.isoformat(timespec="minutes"),
            raw_error=raw_error[:_LIMIT_LOG_CHARS],  # 原始报错 (排查是真到顶还是误判)
        )

    @property
    def cooldown_until(self) -> datetime | None:
        """额度冷却的结束时刻 (含时区); 没在冷却或已结束时为 None."""
        until = self._cooldown_until
        return until if until is not None and datetime.now().astimezone() < until else None

    def cooling_down(self) -> bool:
        if (shared := offline.shared_cli_cooldown()) is not None and (
            self._cooldown_until is None or shared > self._cooldown_until
        ):
            self._cooldown_until = shared  # (fork) 别的重算子进程撞上了额度
        return self._cooldown_until is not None and datetime.now().astimezone() < self._cooldown_until

    async def ask(
        self, label: str, system: str, user: str, *, model: str | None = None, fallback_model: str | None = None
    ) -> str | None:
        """取正文; 失败 (含冷却中、找不到 claude) 返回 None."""
        return (await self.ask_answer(label, system, user, model=model, fallback_model=fallback_model)).text

    async def ask_answer(
        self, label: str, system: str, user: str, *, model: str | None = None, fallback_model: str | None = None
    ) -> CliAnswer:
        """同 ``ask``, 另带实际作答的模型.

        (fork) ``model`` 不给时用客户端的; 具体型号、``claude-<档>-latest`` 或 Claude Code 的别名 (``-previous`` 写法要先换成
        具体型号, ``fallback.concrete_model``). ``fallback_model`` 同样写法, 交给 ``--fallback-model``.
        """
        offline.check(f"cli:{label}")  # 离线重算的模型闸门 (其它路径无闸门, 什么也不做)
        if self.cooling_down():
            return CliAnswer(None, failure=QUOTA_COOLDOWN_FAILURE)
        exe = self._executable()
        if exe is None:
            if not self._missing_logged:
                self._missing_logged = True
                logger.warning("claude executable not found", path=self._path or "claude")
            return CliAnswer(None, failure=CLI_NOT_FOUND)
        timeout = offline.cli_timeout(self._timeout)  # (fork) 重算里时限更短
        requested = self._model if model is None else model
        args = self._args(exe, system, requested, fallback_model)
        backup = fallback_model if "--fallback-model" in args else None
        async with self._semaphore, offline.shared_slot("cli"):  # (fork) shared_slot: 重算子进程共用名额
            outcome, failed = _Outcome(), CliAnswer(None, failure="请求失败")
            for attempt in range(1, _ATTEMPTS + 1):
                if self.cooling_down():
                    return CliAnswer(None, failure=QUOTA_COOLDOWN_FAILURE)
                started = time.monotonic()
                outcome = await asyncio.to_thread(self._run, args, user, timeout)
                switched = _answered_by_fallback(outcome.model, requested, backup)
                if outcome.text is not None:
                    return CliAnswer(
                        outcome.text, outcome.model, stop_reason=outcome.stop_reason, by_cli_fallback=switched
                    )
                if outcome.limited:
                    self._enter_cooldown(outcome.limited_until, outcome.error)
                    return CliAnswer(None, failure=QUOTA_EXHAUSTED_FAILURE)
                failed = CliAnswer(
                    None,
                    outcome.model,
                    outcome.category or "请求失败",
                    stop_reason=outcome.stop_reason,
                    by_cli_fallback=switched,
                )
                if (failure := classify_cli_failure(outcome.category)) is not None and failure.cause.immediate:
                    # 同样的请求、同一个型号再问结果一样 (被拦截 / 型号不可用), 不再重试.
                    blocked = failure.cause is FailureCause.BLOCKED
                    event = "claude cli request blocked" if blocked else "claude cli model unavailable"
                    logger.warning(event, label=label, error=outcome.error)
                    return failed
                logger.info(
                    "claude cli attempt failed",
                    label=label,
                    attempt=attempt,
                    elapsed=round(time.monotonic() - started, 1),
                    error=outcome.error,
                    **({"partial": outcome.partial} if outcome.partial else {}),  # (fork)
                )
            logger.warning("claude cli request failed", label=label, error=outcome.error)
            return failed


def build_cli_client(config: NfoImportConfig) -> ClaudeCliClient:
    """按 ``nfo_import`` 里的 ``cli_*`` 设置建客户端; 并发上限 (``cli_max_concurrency``) 是这个客户端自己的信号量."""
    return ClaudeCliClient(
        model=config.model,
        path=config.cli_path,
        max_concurrency=config.cli_max_concurrency,
        timeout=config.cli_timeout,
        workdir=config.cli_workdir,
    )
