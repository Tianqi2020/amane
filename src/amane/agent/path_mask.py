"""(fork) 本机路径、用户名、主机名与局域网地址不发给模型.

助理的模型常在外网, 而工具结果 (媒体库、SQL 查询、任务记录) 带盘符、用户目录、UNC 主机名. 做法:

- 每次请求模型前, 对本次请求的消息副本遮蔽工具返回段、重试提示段与模型自己先前的正文和调用参数; 存下的历史
  与页面显示保留真实值, 旧会话同样覆盖. 用户自己打的字不改.
- 模型在参数里原样带回的占位符换回真实值后才执行工具; 认不出的占位符让模型重查, 不执行.

能对上媒体库的写成 ``[lib:<id>]`` 加库内相对路径; 其余是带本机密钥的摘要, 反推不出原值.
"""

from __future__ import annotations

import dataclasses
import getpass
import hashlib
import hmac
import json
import platform
import re
import secrets
from collections import OrderedDict
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import structlog
from pydantic_ai import RunContext
from pydantic_ai.capabilities import AbstractCapability, WrapToolExecuteHandler
from pydantic_ai.exceptions import ModelRetry
from pydantic_ai.messages import (
    BaseToolReturnPart,
    ModelMessage,
    RetryFeedbackPart,
    TextPart,
    ToolCallPart,
)
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.tools import ToolDefinition
from pydantic_core import to_jsonable_python

from ..utils.lan_hosts import URL_HOST, lan_hosts
from .tools import AgentDeps

logger = structlog.get_logger()

_SEPARATORS = r"(?:\\|/)+"
_SEGMENT = r"[^\\/\"'<>|*?:\r\n]+"
_PLACEHOLDER = re.compile(r"\[(?:(?:lib:\d+(?::\d+)?|cloud:\d+|safe:\d+)(?:~[ef])?|(?:dir|lan|name):[0-9a-f]{12,64})\]")
_HOME = re.compile(
    rf"(?:(?<![A-Za-z])[A-Za-z]:{_SEPARATORS}|(?<![\w./:\\-])/)(?:Users|home){_SEPARATORS}{_SEGMENT}", re.IGNORECASE
)
_DRIVE = re.compile(rf"(?<![A-Za-z])[A-Za-z]:{_SEPARATORS}(?:{_SEGMENT}{_SEPARATORS})*")
_UNC = re.compile(rf"(?:(?<![\w\]\\])\\\\+|(?<![:\w/\]])//)[\w.$-]+(?:\\+|/)(?:{_SEGMENT}{_SEPARATORS})*")
_URL_ENCODED = re.compile(
    r"(?:(?<![A-Za-z])[A-Z]%3A|%5C%5C|%2F(?:Users|home)%2F)(?:[\w.~+-]|%[0-9A-F]{2})*", re.IGNORECASE
)
# 私网、CGNAT (Tailscale 等)、链路本地; IPv6 的 ULA 与链路本地
_LAN = re.compile(
    r"(?<![\d.])(?:(?:10\.\d{1,3}|192\.168|169\.254|172\.(?:1[6-9]|2\d|3[01])|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7]))"
    r"(?:\.\d{1,3}){2})(?![\d.]*\d)"  # 后面跟句号的也遮
    r"|(?<![\w:])(?:f[cd][0-9a-f]{2}|fe[89ab][0-9a-f])(?:(?:(?::{1,2}[0-9a-f]{1,4}){1,7}(?:::)?)|::)(?![\w:])",
    re.IGNORECASE,
)
_UNC_HOST = re.compile(r"^(?:\\\\|//)([^\\/]+)")
_MIN_WORD = 4
_RESERVED_WORDS = frozenset({"safe", "name", "cloud"})
"""和占位符自己的写法撞上的词不按字面词换."""
_MAX_ENTRIES = 20_000
_DIGEST_CHARS = 12

_INSTRUCTIONS = (
    "Local paths, host names and LAN addresses are shown as placeholders such as [lib:1] (the root of library 1) or "
    "[dir:0a1b2c3d4e5f]. Pass them back verbatim in tool arguments (including SQL); they are resolved locally."
)


def _load_key(path: Path) -> bytes:
    """本机首次生成; 只存在数据目录, 不进配置与日志. 写不了就只在本进程内有效."""
    try:
        if path.is_file() and len(key := path.read_bytes()) >= 16:
            return key
        key = secrets.token_bytes(32)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(key)
        tmp.replace(path)
        return key
    except OSError as e:
        logger.warning("path mask key not persisted", error_type=type(e).__name__)
        return secrets.token_bytes(32)


def _local_words() -> list[str]:
    try:
        user = getpass.getuser()
    except OSError, KeyError:
        user = ""
    return [user, platform.node()]


def _root_pattern(root: str) -> str:
    """分隔符写法与转义层数不限; 前面不能紧挨着别的字, 后面必须是分隔符、引号、标点或结尾."""
    parts = [re.escape(part) for part in re.split(r"[\\/]+", root.rstrip("\\/"))]
    return r"(?<![\w.-])" + _SEPARATORS.join(parts) + r"(?=$|[\\/\"'\s,;:)\]}])"


def _walk(value: Any, change: Callable[[str], str]) -> Any:
    if isinstance(value, str):
        return change(value)
    if isinstance(value, dict):
        return {_walk(k, change): _walk(v, change) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_walk(item, change) for item in value]
    return value


class PathMaskCapability(AbstractCapability[AgentDeps]):
    """一个进程一个实例 (``AgentService`` 持有, 重建 agent 时沿用). 密钥固定, 重启后同一个值仍是同一个占位符,
    对照在发请求前与还原前从历史里重新登记."""

    def __init__(self, key_path: Path | None = None, *, words: Iterable[str] | None = None) -> None:
        self._key = _load_key(key_path) if key_path is not None else secrets.token_bytes(32)
        self._words = list(_local_words() if words is None else words)
        self._real: OrderedDict[str, str] = OrderedDict()

    def get_instructions(self) -> str:
        return _INSTRUCTIONS

    def _remember(self, token: str, text: str) -> None:
        self._real[token] = text
        self._real.move_to_end(token)
        while len(self._real) > _MAX_ENTRIES:
            self._real.popitem(last=False)

    def _token(self, kind: str, text: str) -> str:
        digest = hmac.new(self._key, f"{kind}\0{text}".encode("utf-8", "surrogatepass"), hashlib.sha256).hexdigest()
        length = _DIGEST_CHARS
        while self._real.get(token := f"[{kind}:{digest[:length]}]", text) != text and length < len(digest):
            length += 4
        self._remember(token, text)
        return token

    async def _roots(self, deps: AgentDeps) -> list[tuple[str, str]]:
        roots: list[tuple[str, str]] = []
        for lib in await deps.repo.list_libraries():
            roots.append((lib.path, f"lib:{lib.id}"))
            roots += [(extra, f"lib:{lib.id}:{n}") for n, extra in enumerate(lib.extra_paths, start=1)]
            if lib.cloud_path:
                roots.append((lib.cloud_path, f"cloud:{lib.id}"))
        roots += [(str(path), f"safe:{n}") for n, path in enumerate(deps.bridge.safe_dirs or [], start=1)]
        # 长的在前: 库根在安全目录里面时认库
        roots = sorted((r for r in roots if len(r[0].rstrip("\\/")) > 2), key=lambda r: len(r[0]), reverse=True)
        for root, name in roots:
            canonical = root.rstrip("\\/")
            self._remember(f"[{name}]", canonical)
            self._remember(f"[{name}~e]", canonical.replace("\\", "\\\\"))  # JSON 转义过的写法
            self._remember(f"[{name}~f]", canonical.replace("\\", "/"))
        return roots

    def _literal_words(self, roots: Iterable[tuple[str, str]]) -> list[str]:
        hosts = [m[1] for root, _ in roots if (m := _UNC_HOST.match(root))]
        configured = lan_hosts()
        hosts += [*configured, *(host.split(".")[0] for host in configured)]
        words = {w for w in [*self._words, *hosts] if len(w) >= _MIN_WORD and w.casefold() not in _RESERVED_WORDS}
        return sorted(words, key=len, reverse=True)

    def mask(self, text: str, roots: Iterable[tuple[str, str]] = ()) -> str:
        roots = list(roots)
        for root, name in roots:
            canonical = root.rstrip("\\/")

            def placeholder(m: re.Match[str], name: str = name, canonical: str = canonical) -> str:
                if "\\\\" in m[0] and "\\\\" not in canonical:
                    return f"[{name}~e]"
                if "/" in m[0] and "\\" not in m[0] and "\\" in canonical:
                    return f"[{name}~f]"
                return f"[{name}]"

            text = re.sub(_root_pattern(root), placeholder, text, flags=re.IGNORECASE)

        def directory(m: re.Match[str]) -> str:
            kept = m[0].rstrip("\\/")
            return self._token("dir", kept) + m[0][len(kept) :]

        for pattern in (_URL_ENCODED, _HOME, _UNC, _DRIVE):
            text = pattern.sub(directory, text)
        text = _LAN.sub(lambda m: self._token("lan", m[0]), text)
        for word in self._literal_words(roots):
            text = re.sub(
                rf"(?<![A-Za-z0-9\[]){re.escape(word)}(?![A-Za-z0-9])",
                lambda m: self._token("name", m[0]),
                text,
                flags=re.IGNORECASE,
            )

        def url_host(m: re.Match[str]) -> str:  # 设置里没登记的不带点主机名
            name = m[2] if len(m[2]) < _MIN_WORD or m[2].casefold() not in _RESERVED_WORDS else None
            return (m[1] or "") + (self._token("name", name) if name is not None else m[2])

        return URL_HOST.sub(url_host, text)

    def unmask(self, text: str) -> str:
        return _PLACEHOLDER.sub(lambda m: self._real.get(m[0], m[0]), text)

    def mask_messages(self, messages: list[ModelMessage], roots: list[tuple[str, str]]) -> list[ModelMessage]:
        """返回遮蔽过的副本; 没有要改的消息原样返回, ``messages`` 本身与里面的对象不动."""

        def change(text: str) -> str:
            return self.mask(text, roots)

        def masked_part(part: Any) -> Any:
            # 工具重试是 outcome='retried' 的 ToolReturnPart; 旧的 retry-prompt 实例按 part_kind 认
            if isinstance(part, BaseToolReturnPart | RetryFeedbackPart) or (
                getattr(part, "part_kind", None) == "retry-prompt"
            ):
                plain = to_jsonable_python(part.content, fallback=str)
                new = _walk(plain, change)
                return part if new == plain else dataclasses.replace(part, content=new)
            if isinstance(part, TextPart):
                new = change(part.content)
                return part if new == part.content else dataclasses.replace(part, content=new)
            if isinstance(part, ToolCallPart) and part.args:
                if isinstance(part.args, str):
                    try:
                        parsed = json.loads(part.args)
                    except ValueError:
                        parsed = None
                    if parsed is None:
                        new_args: Any = change(part.args)
                    else:
                        walked = _walk(parsed, change)
                        new_args = part.args if walked == parsed else json.dumps(walked, ensure_ascii=False)
                else:
                    new_args = _walk(part.args, change)
                return part if new_args == part.args else dataclasses.replace(part, args=new_args)
            return part

        result: list[ModelMessage] = []
        for message in messages:
            parts = [masked_part(part) for part in message.parts]
            same = all(a is b for a, b in zip(parts, message.parts, strict=True))
            result.append(message if same else dataclasses.replace(message, parts=parts))
        return result

    async def before_model_request(
        self, ctx: RunContext[AgentDeps], request_context: ModelRequestContext
    ) -> ModelRequestContext:
        roots = await self._roots(ctx.deps)
        request_context.messages = self.mask_messages(list(request_context.messages), roots)
        return request_context

    async def wrap_tool_execute(
        self,
        ctx: RunContext[AgentDeps],
        *,
        call: ToolCallPart,
        tool_def: ToolDefinition,
        args: dict[str, Any],
        handler: WrapToolExecuteHandler,
    ) -> Any:
        roots = await self._roots(ctx.deps)
        restored = _walk(args, self.unmask)
        if _unresolved(restored):
            # 重启 / 批准后续跑: 对照要从历史里重新登记, 此时还没发过请求
            self.mask_messages(list(ctx.messages), roots)
            restored = _walk(args, self.unmask)
        if missing := _unresolved(restored):
            raise ModelRetry(f"Placeholder {', '.join(missing)} can no longer be resolved; re-run the query first.")
        return await handler(restored)


def _unresolved(value: Any) -> list[str]:
    found: list[str] = []

    def collect(text: str) -> str:
        found.extend(_PLACEHOLDER.findall(text))
        return text

    _walk(value, collect)
    return sorted(set(found))
