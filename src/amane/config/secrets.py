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
"""

from __future__ import annotations

import collections.abc as abc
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


class UnsupportedSecretShape(TypeError):
    """设置模型里出现了遍历不认识的类型, 无法保证不漏掉凭据."""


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


def _address_key(kind: object, value: object) -> tuple[Any, ...] | None:
    """地址的「去向」: dsn 取 (主机, 端口), 其余取 (协议, 主机, 端口); 空值为 None."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        if kind == "dsn":
            url = make_url(value)
            return ((url.host or "").lower(), url.port)
        parts = urlsplit(value.strip())
        return (parts.scheme.lower(), (parts.hostname or "").lower(), parts.port)
    except Exception:
        return ("?", value)


def _has_mask(value: str) -> bool:
    return _MASK in value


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
        raise SecretConfigError("连接串里的密码是占位, 但原来没有可沿用的值, 请重新填写密码")
    if (url.drivername, (url.host or "").lower(), url.port, url.username) != (
        old_url.drivername,
        (old_url.host or "").lower(),
        old_url.port,
        old_url.username,
    ):
        raise SecretConfigError("地址改了 (协议 / 主机 / 端口 / 用户名), 请重新填写密码")
    if url.password == _MASK:
        if old_url.password is None:
            raise SecretConfigError("原连接串没有密码, 请重新填写")
        url = url.set(password=old_url.password)
    if masked_query:
        query = dict(url.query)
        for key in masked_query:
            if key not in old_url.query:
                raise SecretConfigError("连接串参数里的密码是占位, 但原来没有可沿用的值, 请重新填写")
            query[key] = old_url.query[key]
        url = url.set(query=query)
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
        old_parts = urlsplit(old)
        old_host = old_parts.hostname
    except ValueError:
        raise SecretConfigError("原地址无法解析, 请重新填写") from None
    if (new.scheme.lower(), new_host.lower(), new.port) != (
        old_parts.scheme.lower(),
        (old_host or "").lower(),
        old_parts.port,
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


# ---- 遍历 ----


class _Walker:
    def __init__(self, mode: str, placeholder: str = SECRET_PLACEHOLDER) -> None:
        self.mode = mode  # redact / restore / collect
        self.placeholder = placeholder
        self.sink: list[str] = []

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
            if value != SECRET_PLACEHOLDER:
                return value
            return old if isinstance(old, str) and old else _DROP
        if kind == "dsn":
            return _restore_dsn(value, old)
        if kind == "url":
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
        if value == SECRET_PLACEHOLDER:
            return old if isinstance(old, str) and old else _DROP
        if "://" in value:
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
        if val != SECRET_PLACEHOLDER:
            return item
        if not isinstance(old_item, str) or (prev is not None and prev != old_prev):
            return _DROP
        if prefix and not old_item.startswith(prefix):
            return _DROP
        return old_item

    # -- 沿类型 --

    def value(self, annotation: Any, extra: dict[str, Any], value: Any, old: Any, *, merged: bool = False) -> Any:
        extra = {**_annotated_extra(annotation), **extra}
        kind = extra.get(SECRET_KEY)
        if kind == "by-key":
            return self.by_key(value, old, merged=merged) if isinstance(value, dict) else value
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
                # 字典里的模型条目整体替换 (不是合并), 条目内省略的字段即被重置
                new = self.value(inner, inherited, v, old_v, merged=False)
                if new is not _DROP:
                    out[k] = new
            return out
        if shape == "list":
            if not isinstance(value, list):
                return value
            items = []
            for i, v in enumerate(value):
                old_v = old[i] if isinstance(old, list) and i < len(old) else None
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
            new = self.value(info.annotation, extra, out[name], old.get(name), merged=merged)
            if new is _DROP:
                del out[name]
            else:
                out[name] = new
        if self.mode == "restore":
            self._check_bound(model, data, out, old, merged)
        return out

    @staticmethod
    def _check_bound(
        model: type[BaseModel], patch: dict[str, Any], out: dict[str, Any], old: dict[str, Any], merged: bool
    ) -> None:
        fields = model.model_fields
        for name, info in fields.items():
            bound = _field_extra(info).get(BOUND_KEY)
            if not bound or bound not in fields:
                continue
            addr_kind = _field_extra(fields[bound]).get(SECRET_KEY)
            new_addr = out.get(bound) if bound in patch else (old.get(bound) if merged else None)
            if _address_key(addr_kind, new_addr) == _address_key(addr_kind, old.get(bound)):
                continue
            if name in patch:
                if _contains_placeholder(patch[name]):
                    raise SecretConfigError(f"{bound} 改了, 请重新填写 {name}")
            elif merged and old.get(name) and old.get(name) != info.default:  # 默认值是公开的, 不算凭据
                raise SecretConfigError(f"{bound} 改了, 请重新填写 {name}")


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
