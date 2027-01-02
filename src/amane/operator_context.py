"""(fork) 这次写请求是谁做的 (进程内上下文). 判定只在这里: 中间件调 ``classify``, 落库处读 ``current_operator``.

取值: ``ui`` (浏览器界面), ``api`` / ``api:<名字>`` (脚本或程序直接调接口), ``api:browser-automation`` (自动化浏览器),
``api:agent`` (应用内智能体), ``task:<任务号>`` (任务里写的), ``unknown`` (没记到是谁).
新记录不写 ``user`` / ``manual``; 旧记录里的 ``user`` 分不清是谁, 不改.
"""

import unicodedata
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Final
from urllib.parse import unquote

UI: Final = "ui"
API: Final = "api"
AUTOMATION: Final = "api:browser-automation"
AGENT: Final = "api:agent"
"""应用内智能体在对话回合里做的改动."""
UNKNOWN: Final = "unknown"
OPERATOR_HEADER: Final = "x-amane-operator"
"""脚本自报名字的请求头, 值是 URL 编码的 UTF-8."""
AUTOMATED_HEADER: Final = "x-amane-automated"
"""前端在 ``navigator.webdriver`` 为真时带 ``1``."""
APPROVAL_HEADER: Final = "x-amane-approval"
"""脚本带的用户同意原话, 值是 URL 编码的 UTF-8; 只在「标记 / 人工判定」类写接口上认 (``api/human_only.py``)."""
NAME_MAX: Final = 60
APPROVAL_MIN: Final = 4
APPROVAL_MAX: Final = 500
AGENT_NAME: Final = "agent"
"""留给应用内智能体的名字: 脚本自报它时另记, 与 ``AGENT`` 分开."""
_AUTOMATION_AGENTS: Final = ("headlesschrome", "playwright", "puppeteer", "claude/")
_UNNAMED: Final = frozenset({"user", "manual"})
"""原来写进记录、不说明是谁的取值."""


def _clean(raw: str) -> str:
    text = unquote(raw, errors="replace")
    return "".join(c for c in text if not unicodedata.category(c).startswith("C")).strip()


def _lowered(headers: Mapping[str, str]) -> dict[str, str]:
    return {key.lower(): value for key, value in headers.items()}


def declared_name(headers: Mapping[str, str]) -> str | None:
    """请求头里自报的名字; 没带或清理后为空返回 None."""
    raw = _lowered(headers).get(OPERATOR_HEADER)
    return (_clean(raw)[:NAME_MAX] or None) if raw is not None else None


def approval_text(headers: Mapping[str, str]) -> str | None:
    """请求头里带的用户同意原话; 没带或长度不在 ``APPROVAL_MIN``～``APPROVAL_MAX`` 字返回 None."""
    raw = _lowered(headers).get(APPROVAL_HEADER)
    if raw is None:
        return None
    text = _clean(raw)
    return text if APPROVAL_MIN <= len(text) <= APPROVAL_MAX else None


def classify(headers: Mapping[str, str], *, ui: bool = False) -> str:
    """判定操作者; ``headers`` 的键不分大小写. ``ui`` 是服务端核过界面专属凭据的结论 (``api/ui_session.py``):
    请求头自称浏览器 (``Origin`` / ``Sec-Fetch-Site``) 脚本也能带, 不算数, 没有凭据的一律是 ``api``."""
    lowered = _lowered(headers)
    if OPERATOR_HEADER in lowered:
        name = declared_name(lowered)
        if name is None:
            return API
        return f"{AGENT}(自报)" if name.casefold() == AGENT_NAME else f"{API}:{name}"
    agent = lowered.get("user-agent", "").lower()
    if lowered.get(AUTOMATED_HEADER, "").strip() == "1" or any(mark in agent for mark in _AUTOMATION_AGENTS):
        return AUTOMATION
    return UI if ui else API


class UnattendedRefused(Exception):
    """(fork, Q505) 靠无人模式放行的请求要排整理: 整理只由用户本人发起, 拒绝."""


UNATTENDED: Final = "unattended"


@dataclass(slots=True)
class _Request:
    operator: str
    active: bool = True
    approval: str | None = None
    """(fork, Q336) 脚本带的用户同意原话 (``approval_text``), 记进演员表改动记录; 无人模式放行时是放行说明."""
    consent: str | None = None
    """(fork, Q505) 审批是怎么过的 (``mark_consent``): ``ui`` / ``approval`` / ``unattended`` / ``e2e``."""


@dataclass(slots=True)
class _Task:
    task_id: int
    active: bool = True


_request: ContextVar[_Request | None] = ContextVar("amane_operator", default=None)
_task: ContextVar[_Task | None] = ContextVar("amane_operator_task", default=None)


def current_operator() -> str | None:
    """正在处理写请求 (或跑智能体回合) 时是它的操作者; 别处 (含任务、请求结束后还在跑的后台协程) 返回 None."""
    request = _request.get()
    return request.operator if request is not None and request.active else None


def or_current(value: str) -> str:
    """``value`` 是不说明是谁的旧取值时换掉: 当前操作者, 否则任务里 ``task:<任务号>``, 再否则 ``unknown``."""
    if value not in _UNNAMED:
        return value
    if (operator := current_operator()) is not None:
        return operator
    task = _task.get()
    return f"task:{task.task_id}" if task is not None and task.active else UNKNOWN


def current_approval() -> str | None:
    """(fork, Q336) 正在处理的写请求带的用户同意原话; 别处返回 None."""
    request = _request.get()
    return request.approval if request is not None and request.active else None


def mark_consent(consent: str, approval: str | None = None) -> None:
    """(fork, Q505) 放行处记下这次请求是怎么过的; 给了 ``approval`` 时换掉记录里用的原话."""
    request = _request.get()
    if request is None or not request.active:
        return
    request.consent = consent
    if approval is not None:
        request.approval = approval


def current_consent() -> str | None:
    """(fork, Q505) 正在处理的写请求是怎么过审批的; 别处返回 None."""
    request = _request.get()
    return request.consent if request is not None and request.active else None


def refuse_unattended_organize() -> None:
    """(fork, Q505) 这次请求接下去要排整理: 靠无人模式放行的拒绝. 要在改任何数据之前调."""
    if current_consent() == UNATTENDED:
        raise UnattendedRefused("整理（落盘）不在无人模式之内，只能由你在软件里发起")


@contextmanager
def as_operator(operator: str, approval: str | None = None) -> Generator[None]:
    """请求里建的后台任务会带走上下文, 所以请求结束时连它们手里的标记一起作废."""
    request = _Request(operator, approval=approval)
    token = _request.set(request)
    try:
        yield
    finally:
        request.active = False
        _request.reset(token)


@contextmanager
def as_task(task_id: int) -> Generator[None]:
    """后台任务执行期间绑任务号, 并丢掉从创建它的请求带过来的操作者 (那次请求可能还没结束); 任务结束即作废."""
    task = _Task(task_id)
    request_token = _request.set(None)
    task_token = _task.set(task)
    try:
        yield
    finally:
        task.active = False
        _task.reset(task_token)
        _request.reset(request_token)
