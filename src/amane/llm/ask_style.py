"""(fork) 日文简介 (影片、演员) 送给 sakura 系模型时的问法, 以及不合格后换哪一种问.

sakura 不照通用的 system 提示词 (指令、字段说明、占位符说明) 做事, 却会被它带坏译文: 本机实测会把占位符换成自己起的名字或整段留着日文.
所以先用它的官方格式, 不合格再换另一种: 影片简介只发原文; 演员简介仍用通用提示词 (只发原文时它会编造履历、换掉名字).
两种问法各有对方译不好的原文, 所以轮着用: 先用没问过的, 都问过就用最久没问的. 问过没有看译文缓存 (同一原文在不同 system 提示词下各留一行),
跨任务有效, 排到队尾的重译因此不会反复用同一种.

只管 sakura 系模型的日译简中简介; 其余模型、字段与用户自定义了提示词的, 照通用的 system 提示词问一种.
纯函数, 不依赖缓存与模型.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

__all__ = ["AskRequest", "configured_request", "is_sakura", "next_request", "sakura_requests"]


@dataclass(frozen=True, slots=True)
class AskRequest:
    """一次请求的内容. ``system`` 为空时不发 system 消息; ``echo_source`` 是原文以外发给模型的全部文字 (查提示词回显用)."""

    system: str
    user: str
    echo_source: str
    source: str
    """实际发出的原文: 可能换过人名替身 (``stand_in``) 与固定译错的词 (``plot_words``)."""
    settle: Callable[[str], str] = str
    """模型的答复怎么换回送翻译的写法 (替身换回占位符); 缺省不变."""


def is_sakura(model_name: str) -> bool:
    return "sakura" in model_name.lower()


def configured_request(text: str, system_prompt: str) -> AskRequest:
    """通用问法: 组装好的 system 提示词加原文."""
    return AskRequest(system_prompt, text, system_prompt, text)


def sakura_requests(
    text: str, official: tuple[str, str], other: AskRequest | None = None, settle: Callable[[str], str] = str
) -> tuple[AskRequest, ...]:
    """sakura 系模型的两种问法, 排前面的先用: 官方格式 ``official`` (system, user); ``other``, 缺省为只发原文."""
    system, user = official
    first = AskRequest(system, user, f"{system} {user.removesuffix(text)}", text, settle)
    return first, other or AskRequest("", text, "", text, settle)


def next_request(requests: Sequence[AskRequest], asked_at: Sequence[str | None]) -> AskRequest:
    """这次用哪种问法. ``asked_at`` 与 ``requests`` 逐项对应, 是各问法上次得到译文的时间 (ISO 8601, 没问过为 ``None``)."""
    if len(requests) != len(asked_at):
        raise ValueError(f"问法 {len(requests)} 种, 时间 {len(asked_at)} 个, 数目不一致")
    return requests[min(range(len(requests)), key=lambda i: (asked_at[i] is not None, asked_at[i] or "", i))]
