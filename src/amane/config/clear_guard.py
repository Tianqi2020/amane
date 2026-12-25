"""(fork) 设置写入防护: 已保存的凭据与站点出口不会被悄悄清空.

站点设置被部分补丁整条替换、会话回写、脚本整段 PATCH 都曾把用户导入的 cookie、账号与站点代理写成空, 用户只看到登录莫名丢了.
``ConfigManager.preview`` / ``update`` 对每次写入做这项检查, 不论来自设置页、接口还是程序内部.

受保护的项 (``protected_patterns``): 设置模型里 ``x-secret`` 为凭据 (``True``)、连接串 (``dsn``)、环境变量 (``env``) 的字段,
加上 ``EXTRA_PROTECTED`` 里的代理 / 出口字段. 插件配置 (``by-key``) 与列表里的字段不在内.

「清掉」: 原来有值 (非空串、非空容器), 写入后为空; 字典 (cookie、环境变量) 原有的键少了也算. 改成别的非空值不算.
没被调用方确认 (``confirmed``, 等于该路径或它的上级路径) 的清空抛 ``ClearConfirmRequired``; 接口据此回 409, 设置页弹窗确认后
在请求体带 ``CLEAR_CONFIRM_KEY`` 重新提交. 路径与错误里只有键名, 不含值.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from functools import cache
from typing import Any

from pydantic import BaseModel

from .secrets import iter_secret_paths

__all__ = [
    "CLEAR_CONFIRM_KEY",
    "EXTRA_PROTECTED",
    "ClearConfirmRequired",
    "check_clears",
    "cleared_paths",
    "protected_patterns",
]

CLEAR_CONFIRM_KEY = "_confirm_clear"
"""请求体保留键: 用户已确认清空的路径列表 (与 ``_confirm_rebind`` 同一用法)."""

EXTRA_PROTECTED: tuple[str, ...] = (
    "scraping.site_config.*.proxy",
    "scraping.site_config.*.proxy_exits",
    "network.proxy",
    "network.proxy_exits.*.url",
    "forum.proxy",
    "cloud115.proxy",
    "cloud115.repack_proxy",
    "network.browser.solver_reuse_proxy",
    "network.default_exits",
    "scraping.site_config.*.accounts.*.exits",
)
"""不是凭据、但丢了同样会让站点失效的项: 各处的代理、选的出口与代理池出口的地址 (javdb 退回全局日本出口就被地区封锁).

新增代理 / 出口 / 凭据类设置时在这里或模型的 ``x-secret`` 上登记; 漏了 ``tests/config/test_clear_guard_coverage.py`` 会失败."""

_CREDENTIAL_KINDS: frozenset[object] = frozenset({True, "dsn", "env"})


class ClearConfirmRequired(ValueError):
    """这次写入会清空已保存的项, 而调用方没有确认."""

    def __init__(self, paths: list[str]) -> None:
        self.paths = paths
        super().__init__(f"这次保存会清空已保存的设置, 确认后才能保存: {', '.join(paths)}")


@cache
def protected_patterns(model: type[BaseModel]) -> tuple[str, ...]:
    """受保护项的路径模式 (字典条目用 ``*``); 值本身是密钥的字典 (``cookie.*``) 按整个字典保护."""
    patterns: set[str] = set(EXTRA_PROTECTED)
    for path, kind in iter_secret_paths(model):
        if kind not in _CREDENTIAL_KINDS or "[]" in path:
            continue
        patterns.add(path.removesuffix(".*"))
    return tuple(sorted(patterns))


def cleared_paths(model: type[BaseModel], before: Mapping[str, Any], after: Mapping[str, Any]) -> list[str]:
    """``before`` → ``after`` (两份 ``model_dump``) 被清掉的受保护项的具体路径."""
    out: list[str] = []
    for pattern in protected_patterns(model):
        for parts, old in _expand(before, pattern.split(".")):
            if _lost(old, _get(after, parts)):
                out.append(".".join(parts))
    return out


def check_clears(
    model: type[BaseModel], before: Mapping[str, Any], after: Mapping[str, Any], confirmed: Collection[str]
) -> list[str]:
    """返回这次写入清掉的路径; 其中有没被确认的就抛 ``ClearConfirmRequired``."""
    cleared = cleared_paths(model, before, after)
    pending = [path for path in cleared if not any(path == c or path.startswith(f"{c}.") for c in confirmed)]
    if pending:
        raise ClearConfirmRequired(pending)
    return cleared


def _expand(node: Any, parts: list[str], prefix: tuple[str, ...] = ()) -> list[tuple[list[str], Any]]:
    """沿模式往下走, ``*`` 按 ``before`` 里实际有的键展开; 路径不存在的不返回."""
    if not parts:
        return [(list(prefix), node)]
    if not isinstance(node, Mapping):
        return []
    head, rest = parts[0], parts[1:]
    keys = [str(k) for k in node] if head == "*" else [head] if head in node else []
    out: list[tuple[list[str], Any]] = []
    for key in keys:
        out.extend(_expand(node[key], rest, (*prefix, key)))
    return out


def _get(node: Any, parts: list[str]) -> Any:
    for part in parts:
        if not isinstance(node, Mapping):
            return None
        node = node.get(part)
    return node


def _lost(old: Any, new: Any) -> bool:
    if not old:
        return False
    if isinstance(old, Mapping):
        return not isinstance(new, Mapping) or any(key not in new for key in old)
    return not new
