"""一个原名的中文版怎么定 (不读库、不联网): 手动 > 公认 > 字形 > 机翻.

- 手动的永远不动.
- 公认只用于含假名的演员名: 不含假名的名字字形转换就是中文写法, 公认来源给出别的写法时多半是本人另一个艺名的中文
  (12-20 开发版实测 536 位纯汉字演员里 10 位如此), 只记进依据 (``recognized_other``) 不采用.
- 机翻: 已有成功的机翻结果就沿用, 不重翻; 失败的下次机翻时重试.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..db.localized_name_models import LocalizedName, LocalizedNameStatus, NameOrigin
from ..enums import Language, NameKind
from ..utils import zhconv
from ..utils.language import has_kana
from ..utils.refusal import is_translation_refusal
from .rules import Agreement, agree, rule_value
from .sources import SOURCE_MDCX, SOURCE_WIKI

__all__ = ["Decision", "check_machine_output", "decide", "recognized_for_actor"]

_ZH_LOCALE = {Language.ZH_CN: "zh-cn", Language.ZH_TW: "zh-tw"}
_MAX_NAME_GROWTH = 4


@dataclass(frozen=True, slots=True)
class Decision:
    draft: LocalizedName | None
    """要写入的行; ``None`` 表示保持现有的行 (手动的、已有的机翻)."""
    needs_machine: bool = False
    drop: bool = False
    """现有的字形转换行已不合规则 (规则改过), 删掉; 有机翻就等机翻补上."""


def recognized_for_actor(
    name: str,
    target: Language,
    *,
    mdcx: Mapping[str, Sequence[str]] | None,
    wiki: Sequence[str],
    min_sources: int,
) -> Agreement | None:
    """MDCx 对照表 (按日文名精确匹配) 与维基 (日文标签就是这个展示名时的中文标签) 两个独立来源."""
    candidates: dict[str, Sequence[str]] = {SOURCE_WIKI: wiki}
    if mdcx is not None:
        candidates[SOURCE_MDCX] = mdcx.get(name, ())
    return agree(candidates, target, min_sources=min_sources)


def _draft(
    kind: NameKind, text: str, target: Language, value: str, origin: NameOrigin, evidence: dict[str, Any]
) -> LocalizedName:
    return LocalizedName(
        kind=kind,
        source_key="",
        source_text=text,
        target=target,
        value=value,
        origin=origin,
        status=LocalizedNameStatus.OK,
        evidence=evidence,
    )


def decide(
    kind: NameKind,
    text: str,
    target: Language,
    *,
    existing: LocalizedName | None,
    recognized: Agreement | None,
    machine_allowed: bool,
) -> Decision:
    if existing is not None and existing.origin is NameOrigin.MANUAL:
        return Decision(None)
    rule = rule_value(text, target)
    if recognized is not None and rule is None:
        return Decision(
            _draft(kind, text, target, recognized.value, NameOrigin.RECOGNIZED, {"sources": recognized.sources})
        )
    if rule is not None:
        evidence: dict[str, Any] = {"rule": "glyph"}
        if recognized is not None and recognized.value != rule:
            evidence["recognized_other"] = recognized.sources
        return Decision(_draft(kind, text, target, rule, NameOrigin.RULE, evidence))
    # (fork) 公认高于机翻: 这一轮缺来源 (对照表没下到、维基快照没有) 时保留已有的公认行, 不删也不送机翻
    # (机翻结果不论成败都会写回这一行).
    if existing is not None and existing.origin is NameOrigin.RECOGNIZED:
        return Decision(None)
    if (
        existing is not None
        and existing.origin is NameOrigin.MACHINE
        and existing.status is LocalizedNameStatus.OK
        and not is_translation_refusal(existing.value, text)  # (fork) 写进去的拒答句重做
    ):
        return Decision(None)
    # 字形行只由规则决定, 规则不再给值就删.
    return Decision(
        None, needs_machine=machine_allowed, drop=existing is not None and existing.origin is NameOrigin.RULE
    )


def check_machine_output(
    kind: NameKind, text: str, output: str | None, target: Language
) -> tuple[str | None, str | None]:
    """机翻结果是否可用: ``(值, 失败原因)``. 名字里还留着假名、和原文一样或长得离谱都算没翻成; 片名假名占比过高算没翻成."""
    if not output or not output.strip():
        return None, "empty"
    locale = _ZH_LOCALE.get(target)
    value = zhconv.convert(output.strip(), locale) if locale is not None else output.strip()
    if value == text.strip():
        return None, "unchanged"
    if is_translation_refusal(value, text):
        return None, "refusal"
    if kind is NameKind.TITLE:
        kana = sum(1 for ch in value if has_kana(ch))
        if kana > len(value) * 0.3:
            return None, "kana_left"
        return value, None
    if has_kana(value):
        return None, "kana_left"
    if len(value) > len(text) * _MAX_NAME_GROWTH + 8:
        return None, "too_long"
    return value, None
