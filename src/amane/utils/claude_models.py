"""(fork) Claude 型号名的公共判定: 「某一档的最新版 / 上一版」写法, 两个型号是不是同一档, 版本谁新谁旧.

型号名形如 ``claude-<档>-<版本>``; 档是 opus / sonnet / haiku / fable, 版本升级不换档.
设置里可以写 ``claude-<档>-latest``: 本机 Claude Code 由它自己换成最新型号 (``llm/claude_cli.py``),
HTTP 接口由 ``llm/latest_model.py`` 查型号列表.
``claude-<档>-previous`` 是「上一版」: 同一档里比现在用的版本低的最高一个正式型号 (备用型号用, ``llm/fallback.py``).
"""

import re
from collections.abc import Iterable

CLAUDE_LINES = ("opus", "sonnet", "haiku", "fable")
"""可以写成 ``claude-<档>-latest`` 的档; 前端下拉的选项与它一致 (``web/src/lib/claude-models.ts``)."""

KNOWN_VERSIONS: dict[str, tuple[str, ...]] = {
    "opus": ("claude-opus-5-6", "claude-opus-5-5", "claude-opus-5", "claude-opus-4-8"),
    "sonnet": ("claude-sonnet-5-6", "claude-sonnet-5-5", "claude-sonnet-5"),
    "haiku": ("claude-haiku-5-5",),
    "fable": ("claude-fable-5-2", "claude-fable-5-1", "claude-fable-5"),
}
"""查不到型号列表时找「上一版」用的已知版本; 只用来找比现在低的, 出了新版不改这张表也算得对."""

_LINES = "|".join(CLAUDE_LINES)
_LATEST_RE = re.compile(rf"claude-({_LINES})-latest")
_PREVIOUS_RE = re.compile(rf"claude-({_LINES})-previous")
_ALIAS_RE = re.compile(rf"({_LINES})(?:\[.*\])?")
# 正式型号: 版本号, 可带日期; 带别的后缀的 (-fast, -preview) 不算.
_VERSION_RE = re.compile(rf"claude-({_LINES})-(\d{{1,2}}(?:-\d{{1,2}})*)(-\d{{8}})?")
# 收新旧两种写法 (claude-opus-5-6, claude-3-5-sonnet-20241022), 带服务商前缀的 (anthropic/claude-…、us.anthropic.claude-…),
# 以及 Claude Code 自己的别名 (opus、opus[1m]).
_LINE_RE = re.compile(rf"(?:(?:.*[/.])?claude-(?:[\d.]+-)*({_LINES})(?:[-@:.\[].*)?|({_LINES})(?:\[.*\])?)")


def latest_line(name: str) -> str | None:
    """``claude-opus-latest`` → ``opus``; 不是这种写法返回 None."""
    hit = _LATEST_RE.fullmatch(name.strip().lower())
    return hit.group(1) if hit else None


def previous_line(name: str) -> str | None:
    """``claude-opus-previous`` → ``opus``; 不是这种写法返回 None."""
    hit = _PREVIOUS_RE.fullmatch(name.strip().lower())
    return hit.group(1) if hit else None


def alias_line(name: str) -> str | None:
    """指「这一档现在最新版」的两种写法: ``claude-opus-latest`` 与 Claude Code 的别名 ``opus`` / ``opus[1m]``."""
    hit = _ALIAS_RE.fullmatch(name.strip().lower())
    return hit.group(1) if hit else latest_line(name)


def version_of(name: str) -> tuple[str, tuple[int, ...], bool] | None:
    """正式型号名 → (档, 版本号, 是否不带日期); 别名、带后缀或别家模型返回 None."""
    hit = _VERSION_RE.fullmatch(name)
    if hit is None:
        return None
    return hit.group(1), tuple(int(part) for part in hit.group(2).split("-")), hit.group(3) is None


def newest_version(line: str, ids: Iterable[str]) -> str | None:
    """``ids`` 里这一档版本最高的正式型号; 同版本取不带日期的写法."""
    found = [(v[1], v[2], name) for name in ids if (v := version_of(name)) is not None and v[0] == line]
    return max(found)[2] if found else None


def previous_version(current: str, ids: Iterable[str]) -> str | None:
    """``ids`` 里与 ``current`` 同档、版本比它低的最高一个正式型号; ``current`` 不是正式型号名或没有更低的返回 None."""
    base = version_of(current)
    if base is None:
        return None
    line, version, _ = base
    return newest_version(line, (name for name in ids if (v := version_of(name)) is not None and v[1] < version))


def model_line(name: str) -> str:
    """比较「换没换模型」时用的名字: Claude 型号只留档, 其余模型原样."""
    text = name.strip()
    hit = _LINE_RE.fullmatch(text.lower())
    if hit is None:
        return text
    return f"claude-{hit.group(1) or hit.group(2)}"
