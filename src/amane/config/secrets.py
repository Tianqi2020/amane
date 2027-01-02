"""设置里的凭据: 在模型上显式标注 (schema 扩展键 ``x-secret``), 对外输出脱敏, 保存时认回占位.

标注方式 (``json_schema_extra`` 或 ``Annotated[str, Field(json_schema_extra=...)]``):

- ``{"x-secret": True}``: 整体是密钥 (api_key / password / cookie 值 ...). 输出时非空值换成 ``SECRET_PLACEHOLDER``.
- ``{"x-secret": "dsn"}``: 数据库连接串; 输出时只把密码 (含 query 里的 password / sslpassword) 换成 ``***``.
- ``{"x-secret": "url"}``: 可能带 ``user:pass@``、``?token=``、``/bot<token>/`` 的地址; 只遮蔽这些部分.
- ``{"x-secret": "by-key"}``: 自由格式字典 (插件配置): 键名像密钥或值像凭据的整体遮蔽, 地址值遮蔽凭据部分.
- ``{"x-secret": "env"}``: 环境变量字典: 默认全部遮蔽, 只有 ``SAFE_ENV_NAMES`` 里的名字显示.
- ``{"x-secret": "args"}``: 命令行参数列表: 跟在 ``--*token* / --*key* / --*auth* / --*pass*`` 之后的值与 ``--x=值`` 里的值遮蔽.
- ``{"x-secret-bound-to": "<兄弟字段>"}``: 该密钥是发往那个地址字段的; 地址 (协议 + 主机 + 端口) 变了而同一次提交没有给新密钥时拒绝.
- ``{"x-server-managed": True}``: 服务端自己维护, 提交时忽略.

保存时 (``restore_secrets``): 提交的值等于占位 (或带 ``***`` 的地址) 视为「没改」, 取回当前原值;
提交空串 / null 才是清除; 提交其他值就是新值. 带 ``***`` 的地址只有在协议、主机、端口 (dsn 还有用户名) 都与原值一致时才还原,
否则抛 ``SecretConfigError`` (接口回 422): 密码不能被悄悄装到另一个地址上.

遍历按类型注解进行; 遇到不认识的容器 / 联合类型 (多模型联合、``Any`` 等) 直接抛 ``UnsupportedSecretShape``, 不原样放过.

``x-secret-bound-to`` 的取值是字段名或字段名列表: 不带 ``/`` 的是同一模型里的兄弟字段; 以 ``/`` 开头的是从设置根算起的路径
(跨段, 如 ``/network.browser.solver_url``: 站点 cookie 与代理凭据经浏览器渲染时会发给 solver). 跨段的目标字段须标
``x-rebind-confirm``: 它改了地址而已保存的凭据会被沿用时, 保存须带 ``_confirm_rebind: [<目标路径>]`` (设置页弹窗确认),
否则拒绝 (``check_cross_bindings``). 绑定指向不存在的字段抛 ``SecretSchemaError`` (设置模型写错了, 不是用户输入的问题).

GET 的兜底 (``redact_urls_fallback``) 遮蔽过、而模型上没标注的地址, 原样带回时换回原值; 仍带遮蔽标记的拒绝 (``restore_masked_urls``).

威胁模型 (写明边界, 免得把加固当成隔离):

- 持有 API token 的人就是管理员: 能上传插件 (任意 Python 代码), 能把 ``llm.local_service.command`` / ``r18.psql_path`` /
  ``discard.rar_path`` / ``network.browser.bsk_path`` / ``nfo_import.cli_path`` 改成任意可执行文件 (运行时带着密钥),
  也能直接读本机的 config.toml. 这里的任何检查都挡不住这样的人.
- GET 遮蔽防的是「意外看到」: 设置页截图、脚本或 AI 线程 curl 接口、日志与任务记录、错误详情.
- PATCH 的还原与绑定是加固: 防止误操作或自动化脚本把已保存的凭据带去另一个地址; 不是安全隔离.
- 插件配置目前只按键名与值的形状判断 (by-key); 插件在自己的配置模型里声明 ``x-secret`` / ``x-secret-bound-to``
  由后端按 schema 处理, 尚未实现 (跟进项).
"""

from __future__ import annotations

import collections.abc as abc
import re
from contextlib import contextmanager
from types import UnionType
from typing import Annotated, Any, Literal, TypeAliasType, Union, get_args, get_origin
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

from pydantic import BaseModel, Field
from pydantic.fields import FieldInfo
from sqlalchemy.engine.url import make_url

from ..secret_scrub import is_secret_key, looks_like_secret_value, redact_dsn, redact_text, redact_url

SECRET_PLACEHOLDER = "__REDACTED__"
"""GET /api/config 里已设置的密钥字段的取值; 前端据此显示「已设置」, 提交时原样带回表示不改. 须与 web 端同名常量一致."""

_MASK = "***"
"""dsn / 地址里密码与 userinfo 的遮蔽标记 (``redact_dsn`` / ``redact_url`` 产生)."""

_UNCHANGED = (SECRET_PLACEHOLDER, _MASK)
"""(fork) 密钥字段收到这些值表示「没改」: 页面带回的占位, 或别处看到遮蔽后照抄的 ``***``."""

SECRET_KEY = "x-secret"
BOUND_KEY = "x-secret-bound-to"
MANAGED_KEY = "x-server-managed"

SAFE_ENV_NAMES: frozenset[str] = frozenset(
    name.lower()
    for name in (
        "OLLAMA_MODELS",
        "OLLAMA_HOST",
        "OLLAMA_KEEP_ALIVE",
        "OLLAMA_NUM_PARALLEL",
        "OLLAMA_MAX_LOADED_MODELS",
        "OLLAMA_FLASH_ATTENTION",
        "OLLAMA_KV_CACHE_TYPE",
        "OLLAMA_CONTEXT_LENGTH",
        "OLLAMA_DEBUG",
        "CUDA_VISIBLE_DEVICES",
        "HIP_VISIBLE_DEVICES",
        "NO_PROXY",
    )
)
"""环境变量里已知不含凭据的名字, 其值照常显示; 其余全部遮蔽."""

SecretText = Annotated[str, Field(json_schema_extra={SECRET_KEY: True})]
"""字典 / 列表里每一项都是密钥 (如 cookie 值) 时用作元素类型."""

_DROP = object()
_SECRET_FLAG_PARTS = ("token", "key", "auth", "pass", "secret", "cred")


class SecretConfigError(ValueError):
    """提交的占位无法安全还原 (地址变了而密钥没重填等); 消息不含任何密钥值."""

    def __init__(self, message: str, *path: str) -> None:
        super().__init__(message)
        self.path = list(path)
        """(fork) 出错字段的设置路径 (各段); 接口按它把说明挂到字段下. 空表示说不出是哪一项."""


class UnsupportedSecretShape(TypeError):
    """设置模型里出现了遍历不认识的类型, 无法保证不漏掉凭据."""


class SecretSchemaError(TypeError):
    """设置模型上的凭据标注写错了 (``x-secret-bound-to`` 指向不存在的字段等); 是代码问题, 不回 422."""


CONFIRM_KEY = "_confirm_rebind"
"""PATCH /api/config 请求体里的保留键: 用户已确认「这些地址改了, 已保存的凭据照旧发往新地址」. 取值为目标路径列表."""

REBIND_CONFIRM_KEY = "x-rebind-confirm"


# ---- 类型形状 ----


def _unwrap(annotation: Any) -> Any:
    if isinstance(annotation, TypeAliasType):  # ``type X = ...``
        return _unwrap(annotation.__value__)
    origin = get_origin(annotation)
    if origin is Annotated:
        return _unwrap(get_args(annotation)[0])
    if origin is Union or origin is UnionType:
        members = [arg for arg in get_args(annotation) if arg is not type(None)]
        return _unwrap(members[0]) if len(members) == 1 else annotation
    return annotation


def _is_model(annotation: Any) -> bool:
    return isinstance(annotation, type) and issubclass(annotation, BaseModel)


_CONTAINER_TYPES = (dict, list, set, frozenset, tuple, object)


def _plain_scalar(annotation: Any) -> bool:
    base = _unwrap(annotation)
    origin = get_origin(base)
    if origin is Literal:
        return True
    if origin in (Union, UnionType):
        return all(_plain_scalar(arg) for arg in get_args(base) if arg is not type(None))
    if origin is not None:
        return False
    return isinstance(base, type) and not _is_model(base) and base not in _CONTAINER_TYPES


_DICT_ORIGINS = (dict, abc.Mapping, abc.MutableMapping)
_LIST_ORIGINS = (list, set, frozenset, abc.Sequence, abc.MutableSequence, abc.Set, abc.MutableSet)


def shape_of(annotation: Any) -> tuple[str, Any]:
    """返回 ``("model", 类) / ("dict", 值类型) / ("list", 元素类型) / ("leaf", None)``; 不认识的抛 ``UnsupportedSecretShape``."""
    base = _unwrap(annotation)
    origin = get_origin(base)
    if origin in (Union, UnionType):
        if _plain_scalar(base):
            return ("leaf", None)
        raise UnsupportedSecretShape(f"不支持含模型 / 容器的联合类型: {annotation!r}")
    if origin is Literal:
        return ("leaf", None)
    if origin in _DICT_ORIGINS:
        args = get_args(base)
        if len(args) != 2:
            raise UnsupportedSecretShape(f"字典缺少类型参数: {annotation!r}")
        return ("dict", args[1])
    if origin in _LIST_ORIGINS:
        args = get_args(base)
        if len(args) != 1:
            raise UnsupportedSecretShape(f"列表缺少类型参数: {annotation!r}")
        return ("list", args[0])
    if origin is tuple:
        args = get_args(base)
        if len(args) == 2 and args[1] is Ellipsis:
            return ("list", args[0])
        if all(_plain_scalar(a) and _unwrap(a) is not str for a in args):
            return ("leaf", None)
        raise UnsupportedSecretShape(f"不支持的元组类型: {annotation!r}")
    if origin is not None:
        raise UnsupportedSecretShape(f"不支持的泛型: {annotation!r}")
    if base in _CONTAINER_TYPES or base is Any:
        raise UnsupportedSecretShape(f"类型不明确, 无法判断是否含凭据: {annotation!r}")
    if _is_model(base):
        return ("model", base)
    if isinstance(base, type):
        return ("leaf", None)
    raise UnsupportedSecretShape(f"不支持的类型: {annotation!r}")


def _extra_dict(info: FieldInfo) -> dict[str, Any]:
    extra = info.json_schema_extra
    return dict(extra) if isinstance(extra, dict) else {}


def _annotated_extra(annotation: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if get_origin(annotation) is Annotated:
        for meta in get_args(annotation)[1:]:
            if isinstance(meta, FieldInfo):
                out.update(_extra_dict(meta))
    return out


def _field_extra(info: FieldInfo) -> dict[str, Any]:
    return {**_annotated_extra(info.annotation), **_extra_dict(info)}


def schema_secret_kind(schema: dict[str, Any]) -> bool | str | None:
    """JSON schema 节点上的 ``x-secret`` (测试与前端共用的读法)."""
    value = schema.get(SECRET_KEY)
    return value if isinstance(value, bool | str) and value is not False else None


# ---- 地址 ----


_BAD_ADDRESS_CHARS = re.compile(r"[\\\x00-\x20\x7f]")
"""反斜杠、空白与控制字符: ``urlsplit`` 与浏览器 (WHATWG) 对 ``https://evil\\@host`` 的主机判断不一致, 地址里不许出现."""


_URL_START = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")


def _check_address_text(value: str) -> None:
    if _BAD_ADDRESS_CHARS.search(value.strip(" ")):
        raise SecretConfigError("地址里不能含反斜杠、空白或控制字符")


def _address_key(kind: object, value: object) -> tuple[Any, ...] | None:
    """地址的「去向」: dsn 取 (主机, 端口), 其余取 (协议, 主机, 端口); 空值为 None."""
    if not isinstance(value, str) or not value.strip():
        return None
    if kind != "dsn" and _BAD_ADDRESS_CHARS.search(value.strip(" ")):
        return ("?", value)  # 无法可靠比较: 与任何别的值都不同, 走「地址改了」的拒绝流程
    try:
        if kind == "dsn":
            url = make_url(value)
            # 参数整串算进去: ``?host=`` / ``hostaddr`` / ``service`` 都能改变实际连接的主机
            return ((url.host or "").lower(), url.port, _dsn_query(url))
        parts = urlsplit(value.strip())
        return (parts.scheme.lower(), (parts.hostname or "").lower(), parts.port)
    except Exception:
        return ("?", value)


def _has_mask(value: str) -> bool:
    return _MASK in value


def _dsn_query(url: Any) -> tuple[tuple[str, tuple[str, ...]], ...]:
    return tuple(sorted((k, (v,) if isinstance(v, str) else tuple(v)) for k, v in url.query.items()))


def _dsn_target(url: Any) -> tuple[Any, ...]:
    """连接串除密码与库名以外的全部: 驱动、主机、端口、用户名、全部参数. 占位只在这些都不变时还原."""
    return (url.drivername, (url.host or "").lower(), url.port, url.username, _dsn_query(url))


def _restore_dsn(value: str, old: object) -> str:
    try:
        url = make_url(value)
    except Exception:
        return value
    masked_query = [k for k, v in url.query.items() if v == _MASK]
    if url.password != _MASK and not masked_query:
        return value
    try:
        old_url = make_url(old) if isinstance(old, str) and old else None
    except Exception:
        old_url = None
    if old_url is None:
        raise SecretConfigError("连接串里的密码还是 ***, 原来又没有可沿用的值, 请把它换成真实密码")
    if (url.drivername, (url.host or "").lower(), url.port, url.username) != (
        old_url.drivername,
        (old_url.host or "").lower(),
        old_url.port,
        old_url.username,
    ):
        raise SecretConfigError(
            "连接串的地址改了 (协议 / 主机 / 端口 / 用户名), 连接串里的密码还是 ***, 请把它换成真实密码"
        )
    if url.password == _MASK:
        if old_url.password is None:
            raise SecretConfigError("原来的连接串没有密码, 连接串里的密码还是 ***, 请把它换成真实密码")
        url = url.set(password=old_url.password)
    if masked_query:
        query = dict(url.query)
        for key in masked_query:
            if key not in old_url.query:
                raise SecretConfigError("连接串参数里的密码还是 ***, 原来又没有可沿用的值, 请把它换成真实密码")
            query[key] = old_url.query[key]
        url = url.set(query=query)
    if _dsn_target(url) != _dsn_target(old_url):
        raise SecretConfigError(
            "连接串的参数改了 (含 host / hostaddr / service 等), 连接串里的密码还是 ***, 请把它换成真实密码"
        )
    return url.render_as_string(hide_password=False)


def _restore_pairs(text: str, old_text: str, masked_text: str) -> str:
    old_map = dict(parse_qsl(old_text, keep_blank_values=True))
    masked_map = dict(parse_qsl(masked_text, keep_blank_values=True))
    out = []
    for k, v in parse_qsl(text, keep_blank_values=True):
        if v == _MASK:
            if masked_map.get(k) != _MASK or k not in old_map:
                raise SecretConfigError("地址参数里的凭据是占位, 但原来没有可沿用的值, 请重新填写")
            v = old_map[k]
        out.append((k, v))
    return urlencode(out)


def _restore_url(value: str, old: object) -> str:
    if not _has_mask(value):
        return value
    try:
        new = urlsplit(value)
        new_host = new.hostname
    except ValueError:
        return value
    if new_host is None:
        return value
    userinfo, sep, authority = new.netloc.rpartition("@")
    path_masked = any(_has_mask(seg) for seg in new.path.split("/"))
    query_masked = any(v == _MASK for _, v in parse_qsl(new.query, keep_blank_values=True))
    frag_masked = _has_mask(new.fragment)
    user_masked = bool(sep) and userinfo == _MASK
    if not (user_masked or path_masked or query_masked or frag_masked):
        return value
    if not isinstance(old, str) or not old:
        raise SecretConfigError("地址里的凭据是占位, 但原来没有可沿用的值, 请重新填写")
    try:
        new_port = new.port  # (fork) 端口不是数字或超范围时抛 ValueError
    except ValueError:
        raise SecretConfigError("地址的端口写错了, 请重新填写地址和密码或密钥") from None
    try:
        old_parts = urlsplit(old)
        old_host, old_port = old_parts.hostname, old_parts.port
    except ValueError:
        raise SecretConfigError("原地址无法解析, 请重新填写") from None
    if (new.scheme.lower(), new_host.lower(), new_port) != (
        old_parts.scheme.lower(),
        (old_host or "").lower(),
        old_port,
    ):
        raise SecretConfigError("地址改了 (协议 / 主机 / 端口), 请重新填写密码或密钥")
    masked_old = urlsplit(redact_url(old))

    netloc = new.netloc
    if user_masked:
        old_userinfo, old_sep, _ = old_parts.netloc.rpartition("@")
        if not old_sep:
            raise SecretConfigError("原地址没有用户信息, 请重新填写")
        netloc = f"{old_userinfo}@{authority}"

    path = new.path
    if path_masked:
        segs, old_segs, masked_segs = new.path.split("/"), old_parts.path.split("/"), masked_old.path.split("/")
        out_segs = []
        for i, seg in enumerate(segs):
            if _has_mask(seg):
                if i >= len(masked_segs) or masked_segs[i] != seg:
                    raise SecretConfigError("地址路径里的凭据改了, 请重新填写")
                out_segs.append(old_segs[i])
            else:
                out_segs.append(seg)
        path = "/".join(out_segs)

    query = new.query
    if query_masked:
        if path != old_parts.path:
            raise SecretConfigError("地址路径改了, 请重新填写参数里的密钥")
        query = _restore_pairs(new.query, old_parts.query, masked_old.query)
    fragment = new.fragment
    if frag_masked:
        if path != old_parts.path:
            raise SecretConfigError("地址路径改了, 请重新填写片段里的密钥")
        fragment = (
            old_parts.fragment
            if new.fragment == _MASK
            else _restore_pairs(new.fragment, old_parts.fragment, masked_old.fragment)
        )
    return urlunsplit((new.scheme, netloc, path, query, fragment))


# ---- 采集已提交的凭据 (用于错误文本脱敏) ----


def _url_credentials(value: str) -> list[str]:
    out: list[str] = []
    try:
        parts = urlsplit(value)
        if parts.password:
            out.append(parts.password)
        if parts.username and parts.password:
            out.append(f"{parts.username}:{parts.password}")
        elif parts.username:  # ``http://TOKEN@proxy``: 只有用户名的形式, 用户名本身就是凭据
            out.append(parts.username)
        for text in (parts.query, parts.fragment):
            out.extend(v for k, v in parse_qsl(text, keep_blank_values=True) if is_secret_key(k) and v)
        out.extend(seg for seg in parts.path.split("/") if seg and looks_like_secret_value(seg))
    except ValueError:
        pass
    return [v for v in out if v and v != _MASK]


def _dsn_credentials(value: str) -> list[str]:
    try:
        url = make_url(value)
    except Exception:
        return []
    out = [url.password] if url.password else []
    out.extend(str(v) for k, v in url.query.items() if is_secret_key(k) and v)
    return [v for v in out if v and v != _MASK]


def _flag_is_secret(flag: str) -> bool:
    name = flag.lstrip("-").lower()
    return any(part in name for part in _SECRET_FLAG_PARTS)


def _contains_placeholder(value: Any) -> bool:
    if isinstance(value, str):
        return value == SECRET_PLACEHOLDER
    if isinstance(value, dict):
        return any(_contains_placeholder(v) for v in value.values())
    if isinstance(value, list):
        return any(_contains_placeholder(v) for v in value)
    return False


def _check_list_aligned(value: list[Any], old: Any, *, text: bool = False) -> None:
    """列表按下标还原占位: 长度变了 (增删或插入过元素), 下标就对不上原值, 拒绝而不是还原成别的元素."""
    found = (
        any(isinstance(v, str) and SECRET_PLACEHOLDER in v for v in value)
        if text
        else any(_contains_placeholder(v) for v in value)
    )
    if found and (not isinstance(old, list) or len(old) != len(value)):
        raise SecretConfigError("列表的长度变了, 占位无法对应到原来的项, 请重新填写这些密钥")


# ---- 遍历 ----


@contextmanager
def _at(key: str) -> abc.Generator[None]:
    """(fork) 里层的 ``SecretConfigError`` 往外抛时补上这一段路径."""
    try:
        yield
    except SecretConfigError as e:
        e.path.insert(0, key)
        raise


class _Walker:
    def __init__(self, mode: str, placeholder: str = SECRET_PLACEHOLDER) -> None:
        self.mode = mode  # redact / restore / collect
        self.placeholder = placeholder
        self.sink: list[str] = []
        self.at: list[str] = []  # (fork) 当前走到哪 (字段名; 字典 / 列表的键记作 ``*``), 报错里的栏名按它取

    @contextmanager
    def _within(self, part: str) -> abc.Generator[None]:
        self.at.append(part)
        try:
            yield
        finally:
            self.at.pop()

    # -- 叶子 --

    def leaf(self, kind: bool | str, value: Any, old: Any) -> Any:
        if not isinstance(value, str):
            return value
        if self.mode == "collect":
            self.sink.extend(self._leaf_values(kind, value))
            return value
        if self.mode == "redact":
            if not value:
                return value
            if kind is True:
                return self.placeholder
            if kind == "dsn":
                return redact_dsn(value)
            if kind == "url":
                return redact_url(value)
            return value
        if kind is True:
            if value not in _UNCHANGED:  # (fork) 字面 *** 也是「没改」, 不能把真密钥盖掉
                return value
            return old if isinstance(old, str) and old else _DROP
        if kind == "dsn":
            return _restore_dsn(value, old)
        if kind == "url":
            if value:
                _check_address_text(value)
            return _restore_url(value, old)
        return value

    @staticmethod
    def _leaf_values(kind: bool | str, value: str) -> list[str]:
        if not value or value in (SECRET_PLACEHOLDER, _MASK):
            return []
        if kind is True:
            return [value]
        if kind == "dsn":
            return _dsn_credentials(value)
        if kind == "url":
            return _url_credentials(value)
        return []

    # -- 自由格式字典 --

    def by_key(self, value: Any, old: Any, *, key: object = None, env: bool = False, merged: bool = False) -> Any:
        if isinstance(value, dict):
            out: dict[Any, Any] = {}
            for k, v in value.items():
                old_v = old.get(k) if isinstance(old, dict) else None
                new = self.by_key(v, old_v, key=k, env=env, merged=merged)
                if new is not _DROP:
                    out[k] = new
            if self.mode == "restore" and not env:
                self._check_dict_binding(value, out, old, merged)
            return out
        if isinstance(value, list):
            if self.mode == "restore":
                _check_list_aligned(value, old)
            items = []
            for i, v in enumerate(value):
                old_v = old[i] if isinstance(old, list) and i < len(old) else None
                new = self.by_key(v, old_v, key=key, env=env, merged=merged)
                if new is not _DROP:
                    items.append(new)
            return items
        if not isinstance(value, str) or not value:
            return value
        if env:
            secret = key is not None and str(key).lower() not in SAFE_ENV_NAMES
        else:
            secret = self._is_secret_entry(key, value)
        if self.mode == "collect":
            if value in (SECRET_PLACEHOLDER, _MASK):
                return value
            if "://" in value:
                self.sink.extend(_url_credentials(value))
            if secret and "://" not in value:
                self.sink.append(value)
            return value
        if self.mode == "redact":
            if "://" in value and not (env and secret):
                return redact_url(value)
            return self.placeholder if secret else value
        if value == SECRET_PLACEHOLDER or (secret and value == _MASK):  # (fork)
            return old if isinstance(old, str) and old else _DROP
        if "://" in value:
            if _URL_START.match(value.strip(" ")):  # 整个值就是一个地址才查 (插件配置里可能是含地址的多行文本)
                _check_address_text(value)
            return _restore_url(value, old)
        return value

    @staticmethod
    def _is_secret_entry(key: object, value: str) -> bool:
        return (key is not None and is_secret_key(key)) or looks_like_secret_value(value)

    def _check_dict_binding(self, patch: dict[str, Any], out: dict[str, Any], old: Any, merged: bool) -> None:
        """自由格式字典里有地址值变了、而密钥值仍是沿用的旧值时拒绝 (地址与密钥不能拆开改)."""
        old_d = old if isinstance(old, dict) else {}
        changed = any(
            isinstance(v, str) and "://" in v and _address_key("url", v) != _address_key("url", old_d.get(k))
            for k, v in out.items()
        )
        if not changed:
            return
        for k, v in patch.items():
            if isinstance(v, str) and v == SECRET_PLACEHOLDER:
                raise SecretConfigError(f"地址改了, 请重新填写 {k}")
        if merged:
            for k, v in old_d.items():
                if isinstance(v, str) and v and k not in patch and self._is_secret_entry(k, v):
                    raise SecretConfigError(f"地址改了, 请重新填写 {k}")

    # -- 命令行参数 --

    def args(self, value: list[Any], old: Any) -> list[Any]:
        out: list[Any] = []
        pending = False
        old_list = old if isinstance(old, list) else []
        if self.mode == "restore":
            _check_list_aligned(value, old, text=True)
        for i, item in enumerate(value):
            if not isinstance(item, str):
                out.append(item)
                pending = False
                continue
            old_item = old_list[i] if i < len(old_list) else None
            if item.startswith("-"):
                pending = False
                if "=" in item:
                    flag, _, val = item.partition("=")
                    if _flag_is_secret(flag):
                        out.append(self._arg_value(item, flag + "=", val, old_item, None, None))
                        continue
                elif _flag_is_secret(item):
                    pending = True
                out.append(item)
                continue
            if pending and item:
                out.append(
                    self._arg_value(
                        item, "", item, old_item, value[i - 1], old_list[i - 1] if 0 < i <= len(old_list) else None
                    )
                )
                pending = False
                continue
            out.append(item)
        return [item for item in out if item is not _DROP]

    def _arg_value(self, item: str, prefix: str, val: str, old_item: Any, prev: Any, old_prev: Any) -> Any:
        if self.mode == "collect":
            if val and val != SECRET_PLACEHOLDER:
                self.sink.append(val)
            return item
        if self.mode == "redact":
            return prefix + self.placeholder if val else item
        if val not in _UNCHANGED:  # (fork)
            return item
        if not isinstance(old_item, str) or (prev is not None and prev != old_prev):
            raise SecretConfigError("命令行参数的位置变了, 占位找不到对应的原值, 请重新填写")
        if prefix and not old_item.startswith(prefix):
            raise SecretConfigError("命令行参数的位置变了, 占位找不到对应的原值, 请重新填写")
        return old_item

    # -- 沿类型 --

    def value(self, annotation: Any, extra: dict[str, Any], value: Any, old: Any, *, merged: bool = False) -> Any:
        extra = {**_annotated_extra(annotation), **extra}
        kind = extra.get(SECRET_KEY)
        if kind == "by-key":  # 自由格式字典整体替换, 省略的键即被删除, 不会沿用旧密钥
            return self.by_key(value, old) if isinstance(value, dict) else value
        if kind == "env":
            return self.by_key(value, old, env=True) if isinstance(value, dict) else value
        if kind == "args":
            return self.args(value, old) if isinstance(value, list) else value
        shape, inner = shape_of(annotation)
        inherited = {SECRET_KEY: kind} if kind else {}
        if shape == "model":
            if isinstance(value, dict):
                return self.model(inner, value, old if isinstance(old, dict) else {}, merged=merged)
            return value
        if shape == "dict":
            if not isinstance(value, dict):
                return value
            out: dict[Any, Any] = {}
            for k, v in value.items():
                old_v = old.get(k) if isinstance(old, dict) else None
                # 字典里已有的模型条目按字段合并 (``manager.py::_deep_merge``), 条目内省略的密钥会沿用旧值
                with _at(str(k)), self._within("*"):
                    new = self.value(inner, inherited, v, old_v, merged=merged)
                if new is not _DROP:
                    out[k] = new
            return out
        if shape == "list":
            if not isinstance(value, list):
                return value
            if self.mode == "restore":
                _check_list_aligned(value, old)
            items = []
            for i, v in enumerate(value):
                old_v = old[i] if isinstance(old, list) and i < len(old) else None
                with _at(str(i)), self._within("*"):
                    new = self.value(inner, inherited, v, old_v, merged=False)
                if new is not _DROP:
                    items.append(new)
            return items
        if kind in (True, "dsn", "url"):
            return self.leaf(kind, value, old)
        return value

    def model(
        self, model: type[BaseModel], data: dict[str, Any], old: dict[str, Any], *, merged: bool
    ) -> dict[str, Any]:
        out = dict(data)
        for name, info in model.model_fields.items():
            if name not in out:
                continue
            extra = _extra_dict(info)
            if self.mode == "restore" and extra.get(MANAGED_KEY):
                del out[name]  # 服务端维护的字段, 提交的值一律忽略
                continue
            with _at(name), self._within(name):
                new = self.value(info.annotation, extra, out[name], old.get(name), merged=merged)
            if new is _DROP:
                del out[name]
            else:
                out[name] = new
        if self.mode == "restore":
            self._check_bound(model, data, out, old, merged)
        return out

    def _check_bound(
        self,
        model: type[BaseModel],
        patch: dict[str, Any],
        out: dict[str, Any],
        old: dict[str, Any],
        merged: bool,
    ) -> None:
        fields = model.model_fields
        for name, info in fields.items():
            for bound in bound_targets(_field_extra(info)):
                if bound.startswith("/"):
                    continue  # 跨段绑定由 check_cross_bindings 在合并后的整份设置上检查
                if bound not in fields:
                    raise SecretSchemaError(f"{model.__name__}.{name} 的 x-secret-bound-to 指向不存在的字段 {bound}")
                addr_kind = _field_extra(fields[bound]).get(SECRET_KEY)
                new_addr = out.get(bound) if bound in patch else (old.get(bound) if merged else None)
                if _address_key(addr_kind, new_addr) == _address_key(addr_kind, old.get(bound)):
                    continue
                if name in patch:
                    if _contains_placeholder(patch[name]):
                        raise SecretConfigError(self._refill_message(bound, name), name)
                elif merged and old.get(name) and old.get(name) != info.default:  # 默认值是公开的, 不算凭据
                    raise SecretConfigError(self._refill_message(bound, name), name)

    def _refill_message(self, bound: str, name: str) -> str:
        """(fork)"""
        changed, refill = (_label(".".join((*self.at, part))) for part in (bound, name))
        return f"「{changed}」改了, 请重新填写「{refill}」"


#: (fork) 带绑定关系的凭据字段与地址字段在界面上的栏名, 报错里用它, 不用内部字段名. 先按完整路径查 ``PATH_LABELS``
#: (``*`` = 字典的键), 查不到按字段名查 ``FIELD_LABELS``. 和界面文案是否一致由测试对照 zh-CN 的 settings.json.
PATH_LABELS = {
    "scraping.site_config.*.base_url": "自定义域名",
    "scraping.site_config.*.proxy": "站点代理",
    "scraping.site_config.*.api_user": "站点用户名",
    "scraping.site_config.*.login_username": "登录用户名",
    "scraping.site_config.*.login_password": "登录密码",
    "scraping.site_config.*.accounts.*.login_username": "登录用户名",
    "scraping.site_config.*.accounts.*.login_password": "登录密码",
    "llm.base_url": "API 端点",
    "agent.base_url": "API 端点",
    "nfo_import.base_url": "API 端点",
    "media_server.url": "地址",
    "media_server.api_key": "API Key",
    "forum.base_url": "论坛地址",
    "forum.proxy": "论坛专用代理",
    "network.browser.solver_url": "Solver 地址",
    "network.proxy_exits.*.url": "代理地址",
}
FIELD_LABELS = {
    "dsn": "PostgreSQL 连接串",
    "read_password": "只读角色密码",
    "base_url": "API 端点",
    "url": "地址",
    "proxy": "代理",
    "api_key": "API 密钥",
    "api_token": "API Token",
    "api_user": "API 用户名",
    "cookie": "Cookie",
    "login_username": "账号",
    "login_password": "密码",
}


def _label(path: str) -> str:
    """``path`` 是点分路径; 具体的字典键也能对上 ``PATH_LABELS`` 里的 ``*``."""
    parts = path.split(".")
    for pattern, label in PATH_LABELS.items():
        tokens = pattern.split(".")
        if len(tokens) == len(parts) and all(t in ("*", part) for t, part in zip(tokens, parts, strict=True)):
            return label
    return FIELD_LABELS.get(parts[-1], parts[-1])


def _keyed_label(model: type[BaseModel], path: str) -> str:
    """(fork) 具体路径的栏名, 字典里的条目带上它的键 (如站点名): ``javdb 的「Cookie」``."""
    parts = path.lstrip("/").split(".")
    keys: list[str] = []
    current: Any = model
    in_dict = False
    for part in parts:
        if in_dict:
            if part != "*":
                keys.append(part)
            in_dict = False
            continue
        info = current.model_fields.get(part) if current is not None else None
        if info is None:
            break
        shape, inner = shape_of(info.annotation)
        in_dict = shape == "dict"
        if in_dict:
            shape, inner = shape_of(inner)
        current = inner if shape == "model" else None
    label = f"「{_label('.'.join(parts))}」"
    return f"{' '.join(keys)} 的{label}" if keys else label


def bound_targets(extra: dict[str, Any]) -> list[str]:
    """``x-secret-bound-to`` 的取值统一成列表 (字段名或 ``/`` 开头的根路径)."""
    raw = extra.get(BOUND_KEY)
    if raw is None:
        return []
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, list | tuple) and all(isinstance(x, str) for x in raw):
        return list(raw)
    raise SecretSchemaError(f"x-secret-bound-to 须是字段名或字段名列表: {raw!r}")


# ---- 跨段绑定 ----


def iter_field_extras(model: type[BaseModel]) -> list[tuple[str, dict[str, Any], type[BaseModel], str]]:
    """模型树里每个字段: (路径, 扩展键, 所在模型, 字段名). 字典值用 ``*``, 列表元素用 ``[]``; by-key / env / args 不再往下."""
    found: list[tuple[str, dict[str, Any], type[BaseModel], str]] = []

    def visit_model(m: type[BaseModel], prefix: str) -> None:
        for name, info in m.model_fields.items():
            path = f"{prefix}.{name}" if prefix else name
            extra = _field_extra(info)
            found.append((path, extra, m, name))
            if extra.get(SECRET_KEY) in ("by-key", "env", "args"):
                continue
            visit_type(info.annotation, path)

    def visit_type(annotation: Any, path: str) -> None:
        shape, inner = shape_of(annotation)
        if shape == "model":
            visit_model(inner, path)
        elif shape == "dict":
            visit_type(inner, f"{path}.*")
        elif shape == "list":
            visit_type(inner, f"{path}[]")

    visit_model(model, "")
    return found


def resolve_root_path(model: type[BaseModel], path: str) -> tuple[type[BaseModel], str]:
    """``/a.b.c`` → (c 所在的模型, "c"); 中间只许经过子模型, 或 ``*`` (字典里的模型条目). 找不到抛 ``SecretSchemaError``."""
    parts = path.lstrip("/").split(".")
    current = model
    pending_dict = False
    for i, part in enumerate(parts):
        if part == "*":
            if not pending_dict:
                raise SecretSchemaError(f"绑定路径 {path} 的 * 前面须是字典")
            pending_dict = False
            continue
        info = current.model_fields.get(part)
        if info is None:
            raise SecretSchemaError(f"绑定路径 {path} 不存在 ({part})")
        if i == len(parts) - 1:
            return current, part
        shape, inner = shape_of(info.annotation)
        if shape == "dict":
            inner_shape, inner_model = shape_of(inner)
            if inner_shape != "model":
                raise SecretSchemaError(f"绑定路径 {path} 只能经过子模型 ({part} 不是)")
            pending_dict = True
            current = inner_model
        elif shape == "model":
            current = inner
        else:
            raise SecretSchemaError(f"绑定路径 {path} 只能经过子模型 ({part} 不是)")
    raise SecretSchemaError(f"绑定路径为空: {path!r}")


def _get_path(dump: Any, parts: list[str]) -> Any:
    node = dump
    for part in parts:
        if not isinstance(node, dict):
            return None
        node = node.get(part)
    return node


def _extract(dump: Any, parts: list[str]) -> Any:
    """只保留 ``parts`` (可含 ``*``) 指到的值的剪枝副本; 没有则 None."""
    if not parts:
        return dump
    if not isinstance(dump, dict):
        return None
    head, rest = parts[0], parts[1:]
    keys = list(dump) if head == "*" else [head] if head in dump else []
    out = {}
    for k in keys:
        sub = _extract(dump[k], rest)
        if sub is not None:
            out[k] = sub
    return out or None


def check_cross_bindings(
    model: type[BaseModel], result: dict[str, Any], current: dict[str, Any], confirmed: set[str] | frozenset[str]
) -> None:
    """跨段绑定: 目标地址 (如 solver_url) 改了, 而合并后的设置里仍有沿用的旧凭据会发往那里, 且没有确认时拒绝.

    ``result`` 是合并后的整份设置 (``preview.model_dump(mode='json')``), ``current`` 是保存前的. 「沿用」= 合并后仍在、
    保存前也在同一处的凭据值; 本次新填的不算. 只比路径与凭据是否相同, 错误消息不含任何值.
    """
    by_target: dict[str, list[str]] = {}
    for path, extra, _m, _name in iter_field_extras(model):
        for target in bound_targets(extra):
            if target.startswith("/"):
                by_target.setdefault(target, []).append(path)
    for target, secret_paths in by_target.items():
        if any("[]" in path for path in secret_paths):
            raise SecretSchemaError(f"跨段绑定暂不支持列表里的字段: {secret_paths}")
        owner, field = resolve_root_path(model, target)
        target_extra = _field_extra(owner.model_fields[field])
        if not target_extra.get(REBIND_CONFIRM_KEY):
            raise SecretSchemaError(f"跨段绑定的目标 {target} 须标 {REBIND_CONFIRM_KEY}")
        kind = target_extra.get(SECRET_KEY)
        for concrete, concrete_secrets in _expand_wildcard(target, secret_paths, result, current):
            parts = concrete.lstrip("/").split(".")
            if _address_key(kind, _get_path(result, parts)) == _address_key(kind, _get_path(current, parts)):
                continue
            if concrete in confirmed:
                continue
            carried: list[str] = []
            for path in concrete_secrets:
                tokens = path.split(".")
                new_sub, old_sub = _extract(result, tokens), _extract(current, tokens)
                if new_sub is None or old_sub is None:
                    continue
                new_vals = set(_collect_values(model, new_sub))
                old_vals = set(_collect_values(model, old_sub))
                if new_vals & old_vals:
                    carried.append(path)
            if carried:
                names = "、".join(_keyed_label(model, path) for path in carried)  # (fork) 界面栏名
                raise SecretConfigError(
                    f"{_keyed_label(model, concrete)}改了: 已保存的凭据 ({names}) 会发往新地址, 请确认后再保存",
                    *concrete.lstrip("/").split("."),  # 哪个地址: 接口按它挂到字段下, 直接调接口的按它填确认
                )


def _expand_wildcard(
    target: str, secret_paths: list[str], result: dict[str, Any], current: dict[str, Any]
) -> list[tuple[str, list[str]]]:
    """目标路径里的 ``*`` (字典条目, 如 ``/scraping.site_config.*.proxy``) 按实际存在的键展开成具体路径;
    凭据路径在同一位置的 ``*`` 取同一个键 (只看同一个站点自己的 cookie), 其余原样."""
    tokens = target.lstrip("/").split(".")
    if "*" not in tokens:
        return [(target, secret_paths)]
    star = tokens.index("*")
    prefix = tokens[:star]
    keys: dict[str, None] = {}
    for dump in (result, current):
        node = _get_path(dump, prefix)
        if isinstance(node, dict):
            keys.update(dict.fromkeys(node))
    out: list[tuple[str, list[str]]] = []
    for key in keys:
        concrete = "/" + ".".join([*prefix, key, *tokens[star + 1 :]])
        secrets = []
        for path in secret_paths:
            ptoks = path.split(".")
            if ptoks[:star] == prefix and len(ptoks) > star and ptoks[star] == "*":
                ptoks[star] = key
                secrets.append(".".join(ptoks))
            else:
                secrets.append(path)
        out.append((concrete, secrets))
    return out


def _collect_values(model: type[BaseModel], sub: dict[str, Any]) -> list[str]:
    walker = _Walker("collect")
    walker.model(model, sub, {}, merged=True)
    return [v for v in walker.sink if v]


def restore_masked_urls(patch: Any, current: Any) -> Any:
    """GET 兜底遮蔽过的地址 (模型上没标注的字段): 原样带回 = 不改, 换回原值; 仍带 ``***`` 标记的拒绝, 不把遮蔽标记写进设置.

    在 ``restore_secrets`` 之后调用: 标注过的字段那时已是原值.
    """
    if isinstance(patch, dict):
        cur = current if isinstance(current, dict) else {}
        return {k: restore_masked_urls(v, cur.get(k)) for k, v in patch.items()}
    if isinstance(patch, list):
        cur_list = current if isinstance(current, list) else []
        return [restore_masked_urls(v, cur_list[i] if i < len(cur_list) else None) for i, v in enumerate(patch)]
    if isinstance(patch, str) and "://" in patch and patch != current:
        if isinstance(current, str) and redact_urls_fallback(current) == patch:
            return current
        if _looks_masked_url(patch):
            raise SecretConfigError("地址里有遮蔽标记 ***, 请重新填写完整地址")
    return patch


def _looks_masked_url(value: str) -> bool:
    try:
        parts = urlsplit(value)
    except ValueError:
        return False
    userinfo, sep, _ = parts.netloc.rpartition("@")
    if sep and (userinfo == _MASK or parts.password == _MASK):
        return True
    if any(seg in (_MASK, "bot" + _MASK) for seg in parts.path.split("/")):
        return True
    return any(v == _MASK for text in (parts.query, parts.fragment) for _, v in parse_qsl(text, keep_blank_values=True))


# ---- 对外接口 ----


def redact_secrets(
    model: type[BaseModel], dump: dict[str, Any], *, placeholder: str = SECRET_PLACEHOLDER
) -> dict[str, Any]:
    """``model.model_dump(mode='json')`` 的对外副本: 按 ``x-secret`` 标注遮蔽凭据, 空值保持原样."""
    return _Walker("redact", placeholder).model(model, dump, {}, merged=True)


def restore_secrets(model: type[BaseModel], patch: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """补丁里的占位换回 ``current`` (当前配置 dump) 的原值; ``patch`` 本身不被改动.

    抛 ``SecretConfigError``: 带占位的地址已指向别处, 或地址变了却没有重新给出绑定的密钥.
    """
    return _Walker("restore").model(model, patch, current, merged=True)


def collect_submitted_secrets(model: type[BaseModel], patch: dict[str, Any]) -> list[str]:
    """补丁里这次新提交的凭据值 (不含占位), 不论长短; 用来给错误文本与日志脱敏."""
    walker = _Walker("collect")
    walker.model(model, patch, {}, merged=True)
    return [v for v in dict.fromkeys(walker.sink) if v]


def redact_by_key(value: dict[str, Any], *, placeholder: str = SECRET_PLACEHOLDER) -> dict[str, Any]:
    """自由格式字典 (插件配置) 的遮蔽."""
    out = _Walker("redact", placeholder).by_key(value, None)
    assert isinstance(out, dict)
    return out


def restore_by_key(value: dict[str, Any], current: dict[str, Any], *, merged: bool = True) -> dict[str, Any]:
    """``merged=True``: 调用方会把结果并进 ``current`` (插件 PATCH), 省略的密钥会沿用旧值, 所以地址变了时也要重填."""
    out = _Walker("restore").by_key(value, current, merged=merged)
    assert isinstance(out, dict)
    return out


def collect_by_key_secrets(value: dict[str, Any]) -> list[str]:
    walker = _Walker("collect")
    walker.by_key(value, None)
    return [v for v in dict.fromkeys(walker.sink) if v]


def redact_urls_fallback(value: Any) -> Any:
    """兜底: 任何还带 ``scheme://`` 的字符串都再过一遍 ``redact_url`` (已遮蔽的不变), 新增 URL 字段忘了标注也不会带出 userinfo."""
    if isinstance(value, dict):
        return {k: redact_urls_fallback(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_urls_fallback(v) for v in value]
    if isinstance(value, str) and "://" in value and value != SECRET_PLACEHOLDER:
        try:
            parts = urlsplit(value)
            if parts.scheme and parts.password != _MASK:  # ``user:***@`` 是已遮蔽的 dsn / 地址, 保留用户名
                return redact_url(value)
        except ValueError:
            return _MASK
    return value


def scrub_with(text: str, extra: list[str]) -> str:
    """错误文本脱敏: 已登记的密钥值 + 本次提交的 ``extra`` (不论长短) + 任何 ``scheme://user:pass@``."""
    out = redact_text(text)
    for secret in sorted(extra, key=len, reverse=True):
        out = out.replace(secret, _MASK).replace(quote(secret, safe=""), _MASK)
    return out


def iter_secret_paths(model: type[BaseModel]) -> list[tuple[str, bool | str]]:
    """列出模型里所有带 ``x-secret`` 的字段路径 (字典值用 ``*``, 列表元素用 ``[]``); 遇到不认识的类型抛 ``UnsupportedSecretShape``."""
    found: list[tuple[str, bool | str]] = []

    def visit(annotation: Any, path: str, extra: dict[str, Any]) -> None:
        extra = {**_annotated_extra(annotation), **extra}
        kind = extra.get(SECRET_KEY)
        if kind:
            found.append((path, kind))
        if kind in ("by-key", "env", "args"):
            return
        shape, inner = shape_of(annotation)
        if shape == "model":
            for name, info in inner.model_fields.items():
                visit(info.annotation, f"{path}.{name}" if path else name, _extra_dict(info))
        elif shape == "dict":
            visit(inner, f"{path}.*", {})
        elif shape == "list":
            visit(inner, f"{path}[]", {})

    visit(model, "", {})
    return found
