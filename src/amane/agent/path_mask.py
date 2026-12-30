"""(fork) 本机路径与局域网地址不发给模型.

助理的模型常在外网, 而工具结果 (媒体库、SQL 查询、任务记录) 带盘符、用户目录、UNC 主机名. 工具执行前后各换一次:
结果里换成占位符再交给模型, 模型在参数里原样带回的占位符换回真实值后才执行. 能对上媒体库的写成 ``[lib:<id>]``
加库内相对路径, 模型仍能判断是哪个库、哪个文件. 用户自己在对话里打的文字不改.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Iterable
from typing import Any

from pydantic_ai import RunContext
from pydantic_ai.capabilities import AbstractCapability, WrapToolExecuteHandler
from pydantic_ai.exceptions import ModelRetry
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.tools import ToolDefinition
from pydantic_core import to_jsonable_python

from .tools import AgentDeps

_SEPARATORS = r"(?:\\|/)+"
_SEGMENT = r"[^\\/\"'<>|*?\r\n]+"
_PLACEHOLDER = re.compile(r"\[(?:lib:\d+(?::\d+)?|cloud:\d+|safe:\d+|dir:[0-9a-f]{8}|lan:[0-9a-f]{8})\]")
_HOME = re.compile(rf"(?:(?<![A-Za-z])[A-Za-z]:{_SEPARATORS}|(?<![\w./:\\-])/)(?:Users|home){_SEPARATORS}{_SEGMENT}")
_DRIVE = re.compile(rf"(?<![A-Za-z])[A-Za-z]:{_SEPARATORS}(?:{_SEGMENT}{_SEPARATORS})*")
_UNC = re.compile(rf"(?:\\\\+|(?<![:\w/])//)[\w.$-]+(?:\\+|/)(?:{_SEGMENT}{_SEPARATORS})*")
_LAN = re.compile(r"(?<![\d.])(?:10\.\d{1,3}|192\.168|172\.(?:1[6-9]|2\d|3[01]))(?:\.\d{1,3}){2}(?![\d.])")

_INSTRUCTIONS = (
    "Local paths and LAN addresses are shown as placeholders such as [lib:1] (the root of library 1) or "
    "[dir:0a1b2c3d]. Pass them back verbatim in tool arguments (including SQL); they are resolved locally."
)


def _root_pattern(root: str) -> str:
    """分隔符写法与转义层数不限; 后面必须是分隔符、引号、标点或结尾, 同前缀的别的目录不算."""
    parts = [re.escape(part) for part in re.split(r"[\\/]+", root.rstrip("\\/"))]
    return _SEPARATORS.join(parts) + r"(?=$|[\\/\"'\s,;:)\]}])"


def _walk(value: Any, change: Callable[[str], str]) -> Any:
    if isinstance(value, str):
        return change(value)
    if isinstance(value, dict):
        return {_walk(k, change): _walk(v, change) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_walk(item, change) for item in value]
    return value


class PathMaskCapability(AbstractCapability[AgentDeps]):
    """占位符与真实值的对照留在本实例里, 跨回合可还原 (含批准后续跑的调用)."""

    def __init__(self) -> None:
        self._real: dict[str, str] = {}

    def get_instructions(self) -> str:
        return _INSTRUCTIONS

    async def _roots(self, deps: AgentDeps) -> list[tuple[str, str]]:
        roots: list[tuple[str, str]] = []
        for lib in await deps.repo.list_libraries():
            roots.append((lib.path, f"[lib:{lib.id}]"))
            roots += [(extra, f"[lib:{lib.id}:{n}]") for n, extra in enumerate(lib.extra_paths, start=1)]
            if lib.cloud_path:
                roots.append((lib.cloud_path, f"[cloud:{lib.id}]"))
        roots += [(str(path), f"[safe:{n}]") for n, path in enumerate(deps.bridge.safe_dirs or [], start=1)]
        # 长的在前: 库根在安全目录里面时认库
        return sorted((r for r in roots if len(r[0].rstrip("\\/")) > 2), key=lambda r: len(r[0]), reverse=True)

    def _token(self, kind: str, text: str) -> str:
        token = f"[{kind}:{hashlib.sha256(text.encode()).hexdigest()[:8]}]"
        self._real[token] = text
        return token

    def mask(self, text: str, roots: Iterable[tuple[str, str]]) -> str:
        for root, token in roots:
            self._real[token] = root.rstrip("\\/")
            text = re.sub(_root_pattern(root), lambda _, t=token: t, text, flags=re.IGNORECASE)
        for pattern in (_HOME, _UNC, _DRIVE):
            text = pattern.sub(lambda m: self._token("dir", m[0].rstrip("\\/")) + m[0][len(m[0].rstrip("\\/")) :], text)
        return _LAN.sub(lambda m: self._token("lan", m[0]), text)

    def unmask(self, text: str) -> str:
        return _PLACEHOLDER.sub(lambda m: self._real.get(m[0], m[0]), text)

    async def wrap_tool_execute(
        self,
        ctx: RunContext[AgentDeps],
        *,
        call: ToolCallPart,
        tool_def: ToolDefinition,
        args: dict[str, Any],
        handler: WrapToolExecuteHandler,
    ) -> Any:
        try:
            result = await handler(_walk(args, self.unmask))
        except ModelRetry as exc:
            raise ModelRetry(self.mask(exc.message, await self._roots(ctx.deps))) from exc
        roots = await self._roots(ctx.deps)
        plain = to_jsonable_python(result, fallback=str)
        masked = _walk(plain, lambda text: self.mask(text, roots))
        return result if masked == plain else masked
