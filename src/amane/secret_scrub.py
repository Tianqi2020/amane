"""密钥兜底脱敏 (Q116): 键名判定 + 「已知密钥值」替换. 不依赖 config / observability, 可被两边引用.

- ``is_secret_key``: 字段名像密钥 (``redact_hot``、日志处理器共用).
- ``register_secrets``: 配置加载 / 变更时从配置收集非空密钥值 (只读), 编译成一个正则.
- ``scrub_text``: 把文本里出现的已知密钥值换成 ``***``; 没有已知密钥时直接返回.
"""

from __future__ import annotations

import re
from collections.abc import MutableMapping
from functools import lru_cache
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy.engine.url import make_url

PLACEHOLDER = "***"

SECRET_KEY_PARTS = ("api_key", "apikey", "token", "secret", "password", "cookie", "credential", "dsn", "proxy")
# 作为独立词才算, 避免误伤 author / key_xxx 一类字段.
_SECRET_KEY_WORD = re.compile(r"(?:^|_)(?:auth|authorization|passwd|pwd|bearer)(?:_|$)|(?:^|_)key$")

# 登记门槛 (N2): 太短或太像普通词的值 (cookie 里的 "1"、"session" 之类) 按值替换会改坏日志和记录, 不登记.
_MIN_SECRET_LEN = 6
_STRONG_SECRET_LEN = 12

# 名字里带 cookie / key / token / proxy 但并不是密钥的日志字段与配置字段 (名字列表、缓存键、开关、数量).
_NOT_SECRET_KEYS = frozenset(
    {"cookie_names", "item_key", "cache_key", "sort_key", "primary_key", "max_tokens", "use_proxy"}
)

_pattern: re.Pattern[str] | None = None


@lru_cache(maxsize=4096)
def _is_secret_name(normalized: str) -> bool:
    if normalized in _NOT_SECRET_KEYS:
        return False
    return any(part in normalized for part in SECRET_KEY_PARTS) or bool(_SECRET_KEY_WORD.search(normalized))


def is_secret_key(key: object) -> bool:
    return _is_secret_name(str(key).lower().replace("-", "_"))


def worth_registering(value: str, *, credential: bool = False) -> bool:
    """是否登记按值替换.

    ``credential=True`` (名字明确是凭据的字段: password / api_key / token / secret / dsn / proxy 里的密码与 query token):
    只要 >= 6 个字符就登记, 不排除纯数字 / 纯字母 / 中文密码. 其余 (cookie 值) 才做普通词检查:
    长度 >= 12, 或 >= 6 且不是纯字母 / 纯数字、至少含两类字符.
    """
    n = len(value)
    if n < _MIN_SECRET_LEN:
        return False
    if credential or n >= _STRONG_SECRET_LEN:
        return True
    if value.isalpha() or value.isdigit():
        return False
    classes = sum(
        (
            any(c.islower() for c in value),
            any(c.isupper() for c in value),
            any(c.isdigit() for c in value),
            any(not c.isalnum() for c in value),
        )
    )
    return classes >= 2


def _add_value(out: set[str], value: str, *, credential: bool) -> None:
    if "://" in value:
        # URL 只登记其中的凭据 (密码、user:pass、密钥类 query 值), 不登记整串: 没有凭据的代理地址要在日志里原样保留.
        try:
            parts = urlsplit(value)
            if parts.password and worth_registering(parts.password, credential=True):
                out.add(parts.password)
            if (
                parts.username
                and parts.password
                and worth_registering(f"{parts.username}:{parts.password}", credential=True)
            ):
                out.add(f"{parts.username}:{parts.password}")
            for name, qv in parse_qsl(parts.query):
                if is_secret_key(name) and worth_registering(qv, credential=True):
                    out.add(qv)
        except ValueError:
            pass
    elif worth_registering(value, credential=credential):
        out.add(value)


def _collect(value: Any, out: set[str], ctx: str | None) -> None:
    """``ctx``: None (非密钥字段) / "cookie" (cookie 值, 做普通词检查) / "credential" (明确的凭据字段)."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "read_password" and item == value.get("read_user"):
                continue  # 默认的只读角色密码与用户名同名, 是公开的默认值
            child = ctx
            if ctx is None and is_secret_key(key):
                child = "cookie" if "cookie" in str(key).lower() else "credential"
            _collect(item, out, child)
    elif isinstance(value, list | tuple):
        for item in value:
            _collect(item, out, ctx)
    elif isinstance(value, str) and value:
        if ctx is not None:
            _add_value(out, value, credential=ctx == "credential")
        elif "://" in value and "@" in value:
            _add_value(out, value, credential=True)  # 非密钥名字段里的带凭据 URL


def collect_secret_values(dump: dict[str, Any]) -> set[str]:
    out: set[str] = set()
    _collect(dump, out, None)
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


def _scrub_nested(value: Any, pattern: re.Pattern[str] | None) -> Any:
    """递归: dict 里键名像密钥的值整体遮蔽, 其余字符串替换已知密钥值."""
    if isinstance(value, dict):
        return {
            k: (PLACEHOLDER if isinstance(v, str) and v else v) if is_secret_key(k) else _scrub_nested(v, pattern)
            for k, v in value.items()
        }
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
        if key != "event" and is_secret_key(key) and isinstance(value, str):
            event_dict[key] = PLACEHOLDER if value else value  # 只遮蔽字符串值; list / dict 只按值替换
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
    try:
        parts = urlsplit(proxy)
        host = parts.hostname
    except ValueError:  # 如 "http://[::1" 括号不成对
        return PLACEHOLDER
    if host is None:
        return PLACEHOLDER
    userinfo, sep, authority = parts.netloc.rpartition("@")
    if not sep or not userinfo:
        return proxy
    netloc = f"{PLACEHOLDER}@{authority}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def redact_url(url: str) -> str:
    """去掉 userinfo (留 ``***@`` 占位) 并把密钥类 query 参数的值换成 ``***``; 解析不出主机时原样返回."""
    try:
        parts = urlsplit(url)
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


def redact_dsn(dsn: str) -> str:
    """数据库连接串只把密码换成 ``***`` (主机、库名保留); 解析失败整体打码."""
    try:
        return make_url(dsn).render_as_string(hide_password=True)
    except Exception:
        return PLACEHOLDER
