"""密钥兜底脱敏 (Q116): 键名判定 + 「已知密钥值」替换. 不依赖 config / observability, 可被两边引用.

- ``is_secret_key``: 字段名像密钥 (``redact_hot``、日志处理器共用).
- ``register_secrets``: 配置加载 / 变更时从配置收集非空密钥值 (只读), 编译成一个正则.
- ``scrub_text``: 把文本里出现的已知密钥值换成 ``***``; 没有已知密钥时直接返回.
"""

from __future__ import annotations

import re
from collections.abc import MutableMapping
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

PLACEHOLDER = "***"

SECRET_KEY_PARTS = ("api_key", "apikey", "token", "secret", "password", "cookie", "credential", "dsn", "proxy")
# 作为独立词才算, 避免误伤 author / key_xxx 一类字段.
_SECRET_KEY_WORD = re.compile(r"(?:^|_)(?:auth|authorization|passwd|pwd|bearer)(?:_|$)|(?:^|_)key$")

# 太短的值 (如 cookie 里的 "1") 替换会把日志切碎, 不收集.
_MIN_SECRET_LEN = 6

_pattern: re.Pattern[str] | None = None


def is_secret_key(key: object) -> bool:
    normalized = str(key).lower().replace("-", "_")
    return any(part in normalized for part in SECRET_KEY_PARTS) or bool(_SECRET_KEY_WORD.search(normalized))


def _add_value(out: set[str], value: str) -> None:
    if len(value) >= _MIN_SECRET_LEN:
        out.add(value)
    if "://" in value:
        try:
            parts = urlsplit(value)
            if parts.password:
                out.add(parts.password)
            if parts.username and parts.password:
                out.add(f"{parts.username}:{parts.password}")
            for name, qv in parse_qsl(parts.query):
                if is_secret_key(name) and len(qv) >= _MIN_SECRET_LEN:
                    out.add(qv)
        except ValueError:
            pass


def _collect(value: Any, out: set[str], secret_ctx: bool) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            _collect(item, out, secret_ctx or is_secret_key(key))
    elif isinstance(value, list | tuple):
        for item in value:
            _collect(item, out, secret_ctx)
    elif isinstance(value, str) and value:
        if secret_ctx:
            _add_value(out, value)
        elif "://" in value and "@" in value:
            _add_value(out, value)  # 非密钥名字段里的带凭据 URL


def collect_secret_values(dump: dict[str, Any]) -> set[str]:
    out: set[str] = set()
    _collect(dump, out, False)
    return out


def register_secrets(dump: dict[str, Any]) -> None:
    """用配置 dump (``model_dump(mode='json')``) 重建已知密钥集合; 整体替换, 线程安全."""
    global _pattern
    values = sorted(collect_secret_values(dump), key=len, reverse=True)
    _pattern = re.compile("|".join(re.escape(v) for v in values)) if values else None


def scrub_text(text: str) -> str:
    pattern = _pattern
    if pattern is None or not text:
        return text
    return pattern.sub(PLACEHOLDER, text)


def scrub_value(value: Any) -> Any:
    """递归处理 str / list / dict 里的字符串叶子."""
    pattern = _pattern
    if pattern is None:
        return value
    if isinstance(value, str):
        return pattern.sub(PLACEHOLDER, value)
    if isinstance(value, list):
        return [scrub_value(v) for v in value]
    if isinstance(value, dict):
        return {k: scrub_value(v) for k, v in value.items()}
    return value


def _mask_secret_keyed(value: Any) -> Any:
    if isinstance(value, str):
        return PLACEHOLDER if value else value
    if isinstance(value, list):
        return [_mask_secret_keyed(v) for v in value]
    if isinstance(value, dict):
        return {k: _mask_secret_keyed(v) for k, v in value.items()}
    return value


def _scrub_nested(value: Any, pattern: re.Pattern[str] | None) -> Any:
    """递归: dict 里键名像密钥的值整体遮蔽, 其余字符串替换已知密钥值."""
    if isinstance(value, dict):
        return {k: _mask_secret_keyed(v) if is_secret_key(k) else _scrub_nested(v, pattern) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub_nested(v, pattern) for v in value]
    if isinstance(value, str) and pattern is not None:
        return pattern.sub(PLACEHOLDER, value)
    return value


def scrub_event_dict(_logger: Any, _method: str, event_dict: MutableMapping[str, Any]) -> MutableMapping[str, Any]:
    """structlog 处理器: 键名像密钥的值换成 ``***``; 其余字符串 (含 event / exception) 替换已知密钥值."""
    pattern = _pattern
    for key in list(event_dict):
        value = event_dict[key]
        if key != "event" and is_secret_key(key):
            event_dict[key] = _mask_secret_keyed(value)
        elif isinstance(value, dict | list):
            event_dict[key] = _scrub_nested(value, pattern)
        elif pattern is not None and isinstance(value, str):
            event_dict[key] = pattern.sub(PLACEHOLDER, value)
    return event_dict


def redact_proxy(proxy: str) -> str:
    """剥离 proxy URL 的 userinfo 并留占位标记; 解析不出主机的地址整体打码.

    占位符留在 userinfo 位置而非直接删掉: 删掉得到的是另一个合法地址, 读记录的人会以为那就是原配置.
    没有凭据的地址原样返回, 不因脱敏多出一个空标记.
    """
    parts = urlsplit(proxy)
    if parts.hostname is None:
        return PLACEHOLDER
    userinfo, sep, authority = parts.netloc.rpartition("@")
    if not sep or not userinfo:
        return proxy
    netloc = f"{PLACEHOLDER}@{authority}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def redact_url(url: str) -> str:
    """去掉 userinfo (留 ``***@`` 占位) 并把密钥类 query 参数的值换成 ``***``; 解析不出主机时原样返回."""
    parts = urlsplit(url)
    try:
        host = parts.hostname
    except ValueError:
        return PLACEHOLDER
    if host is None:
        return url
    netloc = parts.netloc
    userinfo, sep, authority = netloc.rpartition("@")
    if sep and userinfo:
        netloc = f"{PLACEHOLDER}@{authority}"
    query = parts.query
    if query:
        pairs = parse_qsl(query, keep_blank_values=True)
        if any(is_secret_key(k) and v for k, v in pairs):
            query = urlencode([(k, PLACEHOLDER if is_secret_key(k) and v else v) for k, v in pairs], safe="*")
    return urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))
