"""设置里的凭据: 在模型上显式标注 (schema 扩展键 ``x-secret``), 对外输出脱敏, 保存时认回占位.

标注方式 (``json_schema_extra`` 或 ``Annotated[str, Field(json_schema_extra=...)]``):

- ``{"x-secret": True}``: 整体是密钥 (api_key / password / cookie 值 ...). 输出时非空值换成 ``SECRET_PLACEHOLDER``.
- ``{"x-secret": "dsn"}``: 数据库连接串; 输出时只把密码换成 ``***`` (``redact_dsn``), 主机与库名照常显示.
- ``{"x-secret": "url"}``: 可能带 ``user:pass@`` 或 ``?token=`` 的地址 (代理 / 服务地址); 输出时只遮蔽这两处 (``redact_url``).
- ``{"x-secret": "by-key"}``: 自由格式的字典 (环境变量、插件配置), 键名像密钥的值整体遮蔽, 地址值遮蔽 userinfo.

保存时 (``restore_secrets``): 提交的值等于占位 (或带 ``***`` 的 dsn / 地址) 视为「没改」, 取回当前配置里的原值;
提交空串 / null 才是清除; 提交其他值就是新值. 原值不存在而收到占位时, 该项丢弃 (按未设置处理).
"""

from __future__ import annotations

from types import UnionType
from typing import Annotated, Any, Union, get_args, get_origin
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic import BaseModel, Field
from pydantic.fields import FieldInfo
from sqlalchemy.engine.url import make_url

from ..secret_scrub import is_secret_key, redact_dsn, redact_url

SECRET_PLACEHOLDER = "__REDACTED__"
"""GET /api/config 里已设置的密钥字段的取值; 前端据此显示「已设置」, 提交时原样带回表示不改. 须与 web 端同名常量一致."""

_MASK = "***"
"""dsn / 地址里密码与 userinfo 的遮蔽标记 (``redact_dsn`` / ``redact_url`` 产生)."""

SECRET_KEY = "x-secret"

SecretText = Annotated[str, Field(json_schema_extra={SECRET_KEY: True})]
"""字典 / 列表里每一项都是密钥 (如 cookie 值) 时用作元素类型."""

_DROP = object()


def _unwrap(annotation: Any) -> Any:
    origin = get_origin(annotation)
    if origin is Annotated:
        return _unwrap(get_args(annotation)[0])
    if origin is Union or origin is UnionType:
        members = [arg for arg in get_args(annotation) if arg is not type(None)]
        return _unwrap(members[0]) if len(members) == 1 else annotation
    return annotation


def _is_model(annotation: Any) -> bool:
    return isinstance(annotation, type) and issubclass(annotation, BaseModel)


def _extra_dict(info: FieldInfo) -> dict[str, Any]:
    extra = info.json_schema_extra
    return dict(extra) if isinstance(extra, dict) else {}


def _annotated_extra(annotation: Any) -> dict[str, Any]:
    """``Annotated[str, Field(json_schema_extra=...)]`` 里的扩展键 (没有则空)."""
    out: dict[str, Any] = {}
    if get_origin(annotation) is Annotated:
        for meta in get_args(annotation)[1:]:
            if isinstance(meta, FieldInfo):
                out.update(_extra_dict(meta))
    return out


def schema_secret_kind(schema: dict[str, Any]) -> bool | str | None:
    """JSON schema 节点上的 ``x-secret`` (测试与前端共用的读法)."""
    value = schema.get(SECRET_KEY)
    return value if isinstance(value, bool | str) and value is not False else None


# ---- 单个值 ----


def _restore_dsn(value: str, old: object) -> object:
    """提交的 dsn 里密码是 ``***`` 时, 换回当前 dsn 的密码 (当前没有密码就按提交的处理)."""
    try:
        url = make_url(value)
    except Exception:
        return value
    if url.password != _MASK:
        return value
    try:
        old_password = make_url(old).password if isinstance(old, str) and old else None
    except Exception:
        old_password = None
    if not old_password:
        return value
    return url.set(password=old_password).render_as_string(hide_password=False)


def _restore_url(value: str, old: object) -> object:
    if not isinstance(old, str) or not old or _MASK not in value:
        return value
    if value == redact_url(old):
        return old
    try:
        new_parts, old_parts = urlsplit(value), urlsplit(old)
    except ValueError:
        return value
    netloc = new_parts.netloc
    userinfo, sep, authority = netloc.rpartition("@")
    old_userinfo, old_sep, _ = old_parts.netloc.rpartition("@")
    if sep and userinfo == _MASK and old_sep:
        netloc = f"{old_userinfo}@{authority}"
    query = new_parts.query
    if query:
        old_query = dict(parse_qsl(old_parts.query, keep_blank_values=True))
        pairs = [(k, old_query.get(k, v) if v == _MASK else v) for k, v in parse_qsl(query, keep_blank_values=True)]
        query = urlencode(pairs)
    return urlunsplit((new_parts.scheme, netloc, new_parts.path, query, new_parts.fragment))


def _redact_leaf(kind: bool | str, value: Any, placeholder: str) -> Any:
    if not isinstance(value, str) or not value:
        return value
    if kind is True:
        return placeholder
    if kind == "dsn":
        return redact_dsn(value)
    if kind == "url":
        return redact_url(value)
    return value


def _restore_leaf(kind: bool | str, value: Any, old: Any) -> Any:
    if not isinstance(value, str):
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


# ---- 自由格式字典 (by-key) ----


def _by_key(value: Any, old: Any, mode: str, placeholder: str, *, key: object = None) -> Any:
    if isinstance(value, dict):
        out: dict[Any, Any] = {}
        for k, v in value.items():
            old_v = old.get(k) if isinstance(old, dict) else None
            new = _by_key(v, old_v, mode, placeholder, key=k)
            if new is not _DROP:
                out[k] = new
        return out
    if isinstance(value, list):
        return [
            item
            for i, v in enumerate(value)
            if (
                item := _by_key(
                    v, old[i] if isinstance(old, list) and i < len(old) else None, mode, placeholder, key=key
                )
            )
            is not _DROP
        ]
    if not isinstance(value, str) or not value:
        return value
    if "://" in value:  # 地址值: 只处理 userinfo / 密钥类 query
        return redact_url(value) if mode == "redact" else _restore_url(value, old)
    if key is not None and is_secret_key(key):
        return placeholder if mode == "redact" else _restore_leaf(True, value, old)
    return value


# ---- 沿模型遍历 ----


def _walk_value(annotation: Any, extra: dict[str, Any], value: Any, old: Any, mode: str, placeholder: str) -> Any:
    extra = {**_annotated_extra(annotation), **extra}
    kind = extra.get(SECRET_KEY)
    if kind == "by-key":
        return _by_key(value, old, mode, placeholder)
    base = _unwrap(annotation)
    if _is_model(base):
        if isinstance(value, dict):
            return _walk_model(base, value, old if isinstance(old, dict) else {}, mode, placeholder)
        return value
    origin = get_origin(base)
    inherited = {SECRET_KEY: kind} if kind else {}
    if origin is dict and isinstance(value, dict):
        args = get_args(base)
        value_type = args[-1] if args else Any
        out: dict[Any, Any] = {}
        for k, v in value.items():
            old_v = old.get(k) if isinstance(old, dict) else None
            new = _walk_value(value_type, inherited, v, old_v, mode, placeholder)
            if new is not _DROP:
                out[k] = new
        return out
    if origin is list and isinstance(value, list):
        args = get_args(base)
        item_type = args[0] if args else Any
        items = []
        for i, v in enumerate(value):
            old_v = old[i] if isinstance(old, list) and i < len(old) else None
            new = _walk_value(item_type, inherited, v, old_v, mode, placeholder)
            if new is not _DROP:
                items.append(new)
        return items
    if kind in (True, "dsn", "url"):
        if mode == "redact":
            return _redact_leaf(kind, value, placeholder)
        return _restore_leaf(kind, value, old)
    return value


def _walk_model(
    model: type[BaseModel], data: dict[str, Any], old: dict[str, Any], mode: str, placeholder: str
) -> dict[str, Any]:
    out = dict(data)
    for name, info in model.model_fields.items():
        if name not in out:
            continue
        new = _walk_value(info.annotation, _extra_dict(info), out[name], old.get(name), mode, placeholder)
        if new is _DROP:
            del out[name]
        else:
            out[name] = new
    return out


def redact_secrets(
    model: type[BaseModel], dump: dict[str, Any], *, placeholder: str = SECRET_PLACEHOLDER
) -> dict[str, Any]:
    """``model.model_dump(mode='json')`` 的对外副本: 按 ``x-secret`` 标注遮蔽凭据, 空值保持原样."""
    return _walk_model(model, dump, {}, "redact", placeholder)


def restore_secrets(model: type[BaseModel], patch: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """补丁里的占位换回 ``current`` (当前配置 dump) 的原值; ``patch`` 本身不被改动."""
    return _walk_model(model, patch, current, "restore", SECRET_PLACEHOLDER)


def redact_by_key(value: dict[str, Any], *, placeholder: str = SECRET_PLACEHOLDER) -> dict[str, Any]:
    """自由格式字典 (插件配置) 的遮蔽."""
    out = _by_key(value, None, "redact", placeholder)
    assert isinstance(out, dict)
    return out


def restore_by_key(value: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    out = _by_key(value, current, "restore", SECRET_PLACEHOLDER)
    assert isinstance(out, dict)
    return out


def iter_secret_paths(model: type[BaseModel], prefix: str = "") -> list[tuple[str, bool | str]]:
    """列出模型里所有带 ``x-secret`` 的字段路径 (供说明与测试; 字典值用 ``*``)."""
    found: list[tuple[str, bool | str]] = []

    def visit(annotation: Any, path: str, extra: dict[str, Any]) -> None:
        extra = {**_annotated_extra(annotation), **extra}
        kind = extra.get(SECRET_KEY)
        if kind:
            found.append((path, kind))
        base = _unwrap(annotation)
        if _is_model(base):
            for name, info in base.model_fields.items():
                visit(info.annotation, f"{path}.{name}" if path else name, _extra_dict(info))
            return
        origin = get_origin(base)
        if origin is dict:
            visit(get_args(base)[-1], f"{path}.*", {})
        elif origin is list:
            visit(get_args(base)[0], f"{path}[]", {})

    for name, info in model.model_fields.items():
        visit(info.annotation, f"{prefix}{name}", _extra_dict(info))
    return found
