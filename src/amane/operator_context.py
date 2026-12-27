"""(fork) 这次写请求是谁做的 (进程内上下文). 判定只在这里: 中间件调 ``classify``, 落库处读 ``current_operator``.

取值: ``ui`` (浏览器界面), ``api`` / ``api:<名字>`` (脚本或程序直接调接口), ``api:browser-automation`` (自动化浏览器).
旧记录里的 ``user`` 分不清是谁, 不改.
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
OPERATOR_HEADER: Final = "x-amane-operator"
"""脚本自报名字的请求头, 值是 URL 编码的 UTF-8."""
AUTOMATED_HEADER: Final = "x-amane-automated"
"""前端在 ``navigator.webdriver`` 为真时带 ``1``."""
NAME_MAX: Final = 60
_AUTOMATION_AGENTS: Final = ("headlesschrome", "playwright", "puppeteer", "claude/")
_UNNAMED: Final = frozenset({"user", "manual"})
"""原来写进记录、不说明是谁的取值."""


def _clean_name(raw: str) -> str:
    text = unquote(raw, errors="replace")
    return "".join(c for c in text if not unicodedata.category(c).startswith("C")).strip()[:NAME_MAX]


def classify(headers: Mapping[str, str]) -> str:
    """由请求头判定操作者; ``headers`` 的键不分大小写. 认不出浏览器的一律是 ``api``, 不默认成 ``ui``."""
    lowered = {key.lower(): value for key, value in headers.items()}
    if (raw := lowered.get(OPERATOR_HEADER)) is not None:
        name = _clean_name(raw)
        return f"{API}:{name}" if name else API
    agent = lowered.get("user-agent", "").lower()
    if lowered.get(AUTOMATED_HEADER, "").strip() == "1" or any(mark in agent for mark in _AUTOMATION_AGENTS):
        return AUTOMATION
    if "origin" in lowered or "sec-fetch-site" in lowered:
        return UI
    return API


@dataclass(slots=True)
class _Request:
    operator: str
    active: bool = True


_request: ContextVar[_Request | None] = ContextVar("amane_operator", default=None)


def current_operator() -> str | None:
    """正在处理写请求时是它的操作者; 不在请求里 (含请求结束后还在跑的后台任务) 返回 None."""
    request = _request.get()
    return request.operator if request is not None and request.active else None


def or_current(value: str) -> str:
    """``value`` 是不说明是谁的旧取值时换成当前操作者; 取不到时原样返回."""
    return current_operator() or value if value in _UNNAMED else value


@contextmanager
def as_operator(operator: str) -> Generator[None]:
    """请求里建的后台任务会带走上下文, 所以请求结束时连它们手里的标记一起作废."""
    request = _Request(operator)
    token = _request.set(request)
    try:
        yield
    finally:
        request.active = False
        _request.reset(token)


def detach() -> None:
    """后台执行单元开头调: 丢掉从创建它的请求带过来的操作者 (那次请求可能还没结束)."""
    _request.set(None)
