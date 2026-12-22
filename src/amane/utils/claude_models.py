"""(fork) Claude 型号名的两条公共判定: 「某一档的最新版」写法, 与两个型号是不是同一档.

型号名形如 ``claude-<档>-<版本>``; 档是 opus / sonnet / haiku / fable, 版本升级不换档.
设置里可以写 ``claude-<档>-latest``: 本机 Claude Code 由它自己换成最新型号 (``llm/claude_cli.py``),
HTTP 接口由 ``llm/latest_model.py`` 查型号列表.
"""

import re

CLAUDE_LINES = ("opus", "sonnet", "haiku", "fable")
"""可以写成 ``claude-<档>-latest`` 的档; 前端下拉的选项与它一致 (``web/src/lib/claude-models.ts``)."""

_LINES = "|".join(CLAUDE_LINES)
_LATEST_RE = re.compile(rf"claude-({_LINES})-latest")
# 收新旧两种写法 (claude-opus-5-6, claude-3-5-sonnet-20241022), 带服务商前缀的 (anthropic/claude-…、us.anthropic.claude-…),
# 以及 Claude Code 自己的别名 (opus、opus[1m]).
_LINE_RE = re.compile(rf"(?:(?:.*[/.])?claude-(?:[\d.]+-)*({_LINES})(?:[-@:.\[].*)?|({_LINES})(?:\[.*\])?)")


def latest_line(name: str) -> str | None:
    """``claude-opus-latest`` → ``opus``; 不是这种写法返回 None."""
    hit = _LATEST_RE.fullmatch(name.strip().lower())
    return hit.group(1) if hit else None


def model_line(name: str) -> str:
    """比较「换没换模型」时用的名字: Claude 型号只留档, 其余模型原样."""
    text = name.strip()
    hit = _LINE_RE.fullmatch(text.lower())
    if hit is None:
        return text
    return f"claude-{hit.group(1) or hit.group(2)}"
