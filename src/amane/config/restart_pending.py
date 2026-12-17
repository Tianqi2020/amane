"""(fork) 改了但要重启才生效的设置: 标了 ``x-apply: restart`` 的字段, 当前值与本次启动时的值不同.

设置页据此常驻提醒「有 N 项设置重启后才生效」, 保存后也据此问一次是否现在重启 (用户 2026-12-17).
只比对取值, 返回字段路径, 不返回值 (避免把密钥带进接口).
"""

from __future__ import annotations

import types
from typing import TYPE_CHECKING, Any, Union, get_args, get_origin

from pydantic import BaseModel

if TYPE_CHECKING:
    from collections.abc import Iterator

RESTART = "restart"


def _model_in(annotation: Any) -> tuple[type[BaseModel] | None, bool]:
    """注解里的子模型; 第二项为真表示 ``dict[str, 子模型]`` (路径段用 ``*``)."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation, False
    origin = get_origin(annotation)
    args = get_args(annotation)
    if origin in (Union, types.UnionType):
        for arg in args:
            if arg is type(None):
                continue
            found = _model_in(arg)
            if found[0] is not None:
                return found
        return None, False
    if origin is dict and len(args) == 2:
        sub, _ = _model_in(args[1])
        if sub is not None:
            return sub, True
    return None, False


def restart_paths(model: type[BaseModel], prefix: str = "") -> list[str]:
    """``model`` 里标了重启生效的字段路径 (按 ``model_dump`` 的键名; ``dict`` 子模型的键写成 ``*``)."""
    out: list[str] = []
    for name, field in model.model_fields.items():
        path = f"{prefix}{name}"
        extra = field.json_schema_extra
        if isinstance(extra, dict) and extra.get("x-apply") == RESTART:
            out.append(path)
            continue
        sub, keyed = _model_in(field.annotation)
        if sub is not None:
            out.extend(restart_paths(sub, f"{path}.*." if keyed else f"{path}."))
    return out


_MISSING = object()


def _values(node: Any, segments: list[str], prefix: str) -> Iterator[tuple[str, Any]]:
    if not segments:
        yield prefix, node
        return
    head, rest = segments[0], segments[1:]
    if not isinstance(node, dict):
        return
    keys = list(node) if head == "*" else [head]
    for key in keys:
        yield from _values(node.get(key, _MISSING), rest, f"{prefix}.{key}" if prefix else str(key))


def pending_restart(startup: BaseModel, now: BaseModel) -> list[str]:
    """``now`` 与 ``startup`` 在重启生效字段上取值不同的路径, 升序. 同一对象直接返回空."""
    if startup is now:
        return []
    old_dump, new_dump = startup.model_dump(mode="json"), now.model_dump(mode="json")
    changed: set[str] = set()
    for rule in restart_paths(type(now)):
        segments = rule.split(".")
        old = dict(_values(old_dump, segments, ""))
        new = dict(_values(new_dump, segments, ""))
        changed.update(path for path in old.keys() | new.keys() if old.get(path, _MISSING) != new.get(path, _MISSING))
    return sorted(changed)
