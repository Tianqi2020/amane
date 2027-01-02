"""密钥兜底脱敏 (Q116): 键名判定 + 「已知密钥值」替换. 不依赖 config / observability, 可被两边引用.

- ``is_secret_key``: 字段名像密钥 (``redact_hot``、日志处理器共用).
- ``register_secrets``: 配置加载 / 变更时从配置收集非空密钥值 (只读), 编译成一个正则.
- ``scrub_text``: 把文本里出现的已知密钥值换成 ``***``; 没有已知密钥时直接返回.
"""

from __future__ import annotations

import json
import re
from collections.abc import MutableMapping
from functools import lru_cache
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy.engine.url import make_url

PLACEHOLDER = "***"

SECRET_KEY_PARTS = (
    "api_key",
    "apikey",
    "access_key",
    "accesskey",
    "token",
    "secret",
    "password",
    "passphrase",
    # (fork) PT 站订阅地址里的凭据参数 (``?passkey=`` 等), 不带分隔符, 上面的独立词规则认不出
    "passkey",
    "authkey",
    "rsskey",
    "cookie",
    "credential",
    "dsn",
    "proxy",
)
# 作为独立词才算, 避免误伤 author / key_xxx 一类字段.
_SECRET_KEY_WORD = re.compile(
    r"(?:^|_)(?:auth|authorization|passwd|pwd|bearer|pass|pin|sid|jwt|sessionid|session_id)(?:_|$)|(?:^|_)key$"
)

# 登记门槛 (N2): 太短或太像普通词的值 (cookie 里的 "1"、"session" 之类) 按值替换会改坏日志和记录, 不登记.
_MIN_SECRET_LEN = 6
_STRONG_SECRET_LEN = 12

# 名字里带 cookie / key / token / proxy 但并不是密钥的日志字段与配置字段 (名字列表、缓存键、开关、数量).
_NOT_SECRET_KEYS = frozenset(
    {
        "cookie_names",
        "item_key",
        "cache_key",
        "sort_key",
        "primary_key",
        "max_tokens",
        "use_proxy",
        "proxy_exits",
    }  # (fork) proxy_exits: 站点引用的出口名列表
)

_pattern: re.Pattern[str] | None = None
# (fork, Q490) 账号名单独一份, 只用在任务记录 (http 正文、地址) 与导出包: 常常是常用词, 进全局密钥表会把普通日志也改花.
_ACCOUNT_NAME_KEYS = frozenset({"login_username", "api_user"})
_configured_names: frozenset[str] = frozenset()
# (fork, Q490) 登录后页面指向「我的账号」的链接 (相对 / 绝对地址), 链接文字是账号名; 站点固定的栏目名不算.
_ACCOUNT_LINK = re.compile(
    r"""<a\b[^>]*\bhref=["'](?:[^"']*/)?(?:users/profile|myaccount\.php)(?:[?#][^"']*)?["'][^>]*>(.*?)</a>""",
    re.IGNORECASE | re.DOTALL,
)
_ACCOUNT_LABELS = frozenset({"我的帐号", "我的账号", "我的帳號", "我的賬號", "マイアカウント", "my account"})
_TAG = re.compile(r"<[^>]*>")
_MIN_ACCOUNT_NAME = 3
# (fork) 预签名下载地址的签名参数: 每次现发, 没法按值登记, 按参数名遮蔽.
_URL_SIGNATURE = re.compile(r"(?i)([?&](?:x-amz-signature|x-goog-signature|signature|sig)=)[^&#\s'\"]+")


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
        elif "://" in value:
            _add_value(
                out, value, credential=True
            )  # 非密钥名字段里的 URL: 只登记其中的凭据 (userinfo 与 ``?token=`` 这类 query)


def collect_secret_values(dump: dict[str, Any]) -> set[str]:
    out: set[str] = set()
    _collect(dump, out, None)
    return out


def register_secrets(dump: dict[str, Any]) -> None:
    """用配置 dump (``model_dump(mode='json')``) 重建已知密钥集合; 整体替换, 线程安全."""
    global _pattern, _configured_names  # noqa: PLW0603 进程级遮蔽表, 日志处理链拿不到注入
    _configured_names = frozenset(_configured_account_names(dump))
    values = sorted(collect_secret_values(dump), key=len, reverse=True)
    _pattern = re.compile("|".join(re.escape(v) for v in values)) if values else None


def scrub_text(text: str) -> str:
    pattern = _pattern
    if pattern is None or not text:
        return text
    return pattern.sub(PLACEHOLDER, text)


def account_names(data: bytes) -> set[str]:
    """(fork, Q490) 页面里「我的账号」链接上写的账号名."""
    text = data.decode("utf-8", "surrogateescape")
    return {
        name
        for link in _ACCOUNT_LINK.findall(text)
        for part in _TAG.split(link)
        if len(name := part.strip()) >= _MIN_ACCOUNT_NAME and name.lower() not in _ACCOUNT_LABELS
    }


def _configured_account_names(value: Any) -> set[str]:
    if isinstance(value, list | tuple):
        return set().union(*map(_configured_account_names, value))
    if not isinstance(value, dict):
        return set()
    found: set[str] = set()
    for key, item in value.items():
        if key in _ACCOUNT_NAME_KEYS and isinstance(item, str) and len(name := item.strip()) >= _MIN_ACCOUNT_NAME:
            found.add(name)
        else:
            found |= _configured_account_names(item)
    return found


def _char_forms(char: str) -> str:
    """一个字符在页面和地址里的几种写法: 原样、百分号编码、JSON ``\\u``、HTML 实体 (十六进制 / 十进制; 可带前导零, 可省分号).
    ASCII 字母不分大小写: 站点显示的账号名大小写可能和填的不同."""
    forms: list[str] = []
    for variant in sorted({char.lower(), char.upper()} if char.isascii() and char.isalpha() else {char}):
        code = ord(variant)
        encoded = [
            "".join(f"%{byte:02x}" for byte in variant.encode("utf-8", "surrogateescape")),
            json.dumps(variant)[1:-1] if code > 127 else f"\\u{code:04x}",
        ]
        forms += [re.escape(variant), *(f"(?i:{re.escape(form)})" for form in encoded)]
        forms += [f"&#[xX]0*(?i:{code:x})(?:;|(?![0-9a-fA-F]))", f"&#0*{code}(?:;|(?![0-9]))"]
    if char == " ":
        forms.append(re.escape("+"))
    return "(?:" + "|".join(forms) + ")"


def scrub_names(text: str, names: set[str]) -> str:
    """(fork, Q490) ``names`` (页面上认出的) 与设置里填的账号名换成占位."""
    for name in sorted(names | _configured_names, key=len, reverse=True):
        text = re.sub("".join(map(_char_forms, name)), PLACEHOLDER, text)
    return text


def scrub_body(data: bytes, names: set[str]) -> bytes:
    """(fork, Q490) 应答正文写盘 / 导出前: 已知密钥值与 ``names`` (账号名) 换成占位. 二进制原样返回."""
    if b"\x00" in data[:4096]:
        return data
    text = data.decode("utf-8", "surrogateescape")
    scrubbed = scrub_names(scrub_text(text), names)
    return data if scrubbed == text else scrubbed.encode("utf-8", "surrogateescape")


def _mask_signatures(text: str) -> str:
    """(fork)"""
    return _URL_SIGNATURE.sub(rf"\g<1>{PLACEHOLDER}", text)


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
    if isinstance(value, str):
        value = _mask_signatures(value)  # (fork)
        return pattern.sub(PLACEHOLDER, value) if pattern is not None else value
    return value


def scrub_event_dict(_logger: Any, _method: str, event_dict: MutableMapping[str, Any]) -> MutableMapping[str, Any]:
    """structlog 处理器: 键名像密钥的值换成 ``***``; 其余字符串 (含 event / exception) 替换已知密钥值."""
    pattern = _pattern
    for key in list(event_dict):
        value = event_dict[key]
        if key != "event" and is_secret_key(key) and isinstance(value, str):
            event_dict[key] = PLACEHOLDER if value else value  # 只遮蔽字符串值; list / dict 只按值替换
        elif isinstance(value, str) and _is_url_key(key):
            # (fork) 地址字段一律脱敏: 订阅地址的 passkey 之类不是登记过的密钥值, 按值替换盖不住
            event_dict[key] = _scrub_nested(redact_url(value), pattern)
        elif isinstance(value, dict | list | str):
            event_dict[key] = _scrub_nested(value, pattern)
    return event_dict


def _is_url_key(key: str) -> bool:
    return key == "url" or key.endswith("_url")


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


_BOT_TOKEN_PATH = re.compile(r"/bot\d+:[A-Za-z0-9_-]+")
_SECRET_VALUE = re.compile(
    r"^(?:sk-[A-Za-z0-9_-]{8,}|ghp_[A-Za-z0-9]{8,}|gho_[A-Za-z0-9]{8,}|github_pat_[A-Za-z0-9_]{8,}|xox[bap]-[A-Za-z0-9-]{8,}"
    r"|(?:AKIA|ASIA)[A-Z0-9]{12,}|eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*)$"
)
_USERINFO_IN_TEXT = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)[^/\s@]+@")


def looks_like_secret_value(value: str) -> bool:
    """值本身像常见凭据 (sk- / ghp_ / AKIA / JWT 等前缀), 与键名无关."""
    return bool(_SECRET_VALUE.match(value.strip()))


def redact_text(text: str) -> str:
    """错误文本用: 已登记的密钥值换成 ``***``, 并去掉文本里任何 ``scheme://user:pass@`` 的 userinfo."""
    return _USERINFO_IN_TEXT.sub(r"\1***@", scrub_text(text))


def _mask_pairs(text: str) -> str:
    pairs = parse_qsl(text, keep_blank_values=True)
    if not pairs or not any(is_secret_key(k) and v for k, v in pairs):
        return text
    return urlencode([(k, PLACEHOLDER if is_secret_key(k) and v else v) for k, v in pairs], safe="*")


def redact_url(url: str) -> str:
    """去掉 userinfo (留 ``***@`` 占位), 并遮蔽密钥类 query / fragment 参数的值、路径里的 ``/bot<token>`` 与像凭据的路径段.

    解析不出主机时原样返回.
    """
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
    path = _BOT_TOKEN_PATH.sub("/bot***", parts.path)
    if any(looks_like_secret_value(seg) for seg in path.split("/") if seg):
        path = "/".join(PLACEHOLDER if looks_like_secret_value(seg) else seg for seg in path.split("/"))
    return urlunsplit((parts.scheme, netloc, path, _mask_pairs(parts.query), _mask_pairs(parts.fragment)))


def redact_dsn(dsn: str) -> str:
    """数据库连接串: 密码与 query 里的 password / sslpassword 等换成 ``***`` (主机、库名保留); 解析失败整体打码."""
    try:
        url = make_url(dsn)
        query = {k: (PLACEHOLDER if is_secret_key(k) else v) for k, v in url.query.items()}
        return url.set(query=query).render_as_string(hide_password=True)
    except Exception:
        return PLACEHOLDER
