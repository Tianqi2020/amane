"""(fork, 审计 P6) 站点别名写入前的清洁度过滤 (纯函数, 无 I/O).

站点页面带来的别名有几类不该写进演员档案: 与展示名同一个比对键的 (简繁 / 异体 / 全半角, 纯重复)、本身就是库里另一位演员展示名的 (多半是同名异人或共演者)、
别的演员署过作品的旧名 (两个实体不共用一个别名, B-21; 本人已收着的不拦)、展示名的真前缀 (来源把名字截断了)、
含系列词的 (「素人…」「…ホイホイ」, 是企划 / 作品名, 不是艺名)、与前面的别名比对键重复的. 通用名 (``is_generic_name``) 是多人共用的短名, 不按「别人的展示名」拦.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable

from .actor_identity import identity_key
from .name_strength import is_generic_name

__all__ = ["SERIES_WORDS", "clean_site_aliases"]

SERIES_WORDS: tuple[str, ...] = ("素人", "ホイホイ", "シロウト")
"""别名里含这些词的是系列 / 企划名 (项目里 minnano 作品名过滤与署名清洗用同一批词)."""


def clean_site_aliases(
    display_name: str,
    aliases: Iterable[str],
    other_display_keys: Collection[str] = (),
    other_alias_keys: Collection[str] = (),
) -> tuple[list[str], list[tuple[str, str]]]:
    """返回 ``(留下的别名, [(被拦的别名, 原因)])``. ``other_display_keys``: 库里另一位非通用名演员的展示名的比对键;
    ``other_alias_keys``: 别的演员署过作品的旧名 (本演员没收着的) 的比对键."""
    shown = identity_key(display_name)
    others = set(other_display_keys)
    former = set(other_alias_keys)
    seen = {shown} if shown else set()
    kept: list[str] = []
    dropped: list[tuple[str, str]] = []
    for alias in aliases:
        key = identity_key(alias)
        if not key:
            kept.append(alias)
            continue
        if any(word in alias for word in SERIES_WORDS):
            dropped.append((alias, "series_word"))
        elif key == shown:
            dropped.append((alias, "same_key_as_display"))
        elif shown.startswith(key):
            dropped.append((alias, "display_prefix"))
        elif key in seen:
            dropped.append((alias, "duplicate_key"))
        elif key in others and not is_generic_name(alias):
            dropped.append((alias, "other_actor_display_name"))
        elif key in former and not is_generic_name(alias):
            dropped.append((alias, "other_actor_alias"))
        else:
            seen.add(key)
            kept.append(alias)
    return kept, dropped
