"""(fork) 同一个 DMM 系列编号下, 打码写法与唯一的完整写法合并后叫什么名字 (用户 2026-12-17 定).

合并本身一律自动. 取名按顺序判:
(a) 泛指写法, 用打码写法: 各片网上片名里打码处填的字多数各不相同 (「僕と○○の異世界性活」里是みおん、りょう...), ○○ 是泛指;
(b) 后来才打码, 用老的完整写法: 填的字一致, 且用完整写法的片发售都不晚于用打码写法的片, 并且网上片名里出现过完整的字 (只来自旧 NFO 的写法没有这个佐证, 不算);
(c) 都判不出, 用 DMM 写法.
还原开关关着, 或还原出涉及未成年的词而设置不让还原时, (b) 不用, 退到 (c). 只用网上来源的片名, 旧 NFO 不当依据."""

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from ..aggregate.unmask import MASK_CHARS

type FilmTitles = Mapping[str, Sequence[tuple[str, str | None, list[str]]]]
"""系列名 → 每部影片 (番号, 发售日, 网上来源给的片名)."""


@dataclass(frozen=True)
class NamingVerdict:
    canonical: str
    rule: str
    """``a`` / ``b`` / ``c``."""
    reason: str


def _squash(text: str) -> str:
    return "".join(text.split())


def _fill_pattern(masked: str) -> re.Pattern[str] | None:
    """打码写法 → 正则: 每段打码是一个捕获组 (打码处实际填的字); 在结尾的按打码的字数取, 其余懒匹配 1~8 个字."""
    text = _squash(masked)
    parts: list[str] = []
    index = 0
    runs = 0
    while index < len(text):
        if text[index] in MASK_CHARS:
            end = index
            while end < len(text) and text[end] in MASK_CHARS:
                end += 1
            parts.append(f"(.{{{end - index}}})" if end >= len(text) else "([^\\s()（）「」『』\\[\\]【】]{1,8}?)")
            runs += 1
            index = end
        else:
            parts.append(re.escape(text[index]))
            index += 1
    return re.compile(r"\s*".join(parts)) if runs else None  # 片名里字与字之间可以夹空白, 但打码处填的字不含空白 / 括号


def _fill(pattern: re.Pattern[str], text: str) -> str | None:
    found = pattern.search(text)
    if found is None:
        return None
    value = "".join(found.groups())
    return None if not value or any(c in MASK_CHARS for c in value) else value


def decide_name(
    masked: Sequence[str], full: str, dmm_name: str, films: FilmTitles, *, restore_block: str = ""
) -> NamingVerdict:
    """``masked``: 组里的打码写法; ``full``: 唯一的完整写法; ``dmm_name``: DMM 的打码写法; ``restore_block``: 开关 / 未成年词挡住还原的原因."""
    pattern = _fill_pattern(dmm_name)
    if pattern is None:
        return NamingVerdict(dmm_name, "c", f"打码处取不到上下文, 取 DMM 写法「{dmm_name}」")
    samples: list[tuple[str, str, str | None, str]] = []  # (番号, 系列名, 发售日, 填的字)
    for series in [*masked, full]:
        for number, release, titles in films.get(series, ()):
            fills = [f for title in titles if (f := _fill(pattern, title)) is not None]
            if fills:
                samples.append((number, series, release, Counter(fills).most_common(1)[0][0]))
    shown = "、".join(f"{n} ({r or '无发售日'}) 填「{f}」" for n, _s, r, f in sorted(samples)[:6])
    if len(samples) >= 2:
        distinct = {f for *_x, f in samples}
        if len(distinct) >= 2 and len(distinct) * 2 > len(samples):
            return NamingVerdict(
                dmm_name,
                "a",
                f"打码处在 {len(samples)} 部片的片名里填的字 {len(distinct)} 种各不相同, 是泛指写法, 取 DMM 写法「{dmm_name}」: {shown}",
            )
    full_fill = _fill(pattern, full) if pattern.search(full) else None
    full_films = [s for s in samples if s[1] == full]
    fills_here = {f for *_x, f in samples}
    if not restore_block and full_fill and full_films and fills_here == {full_fill}:
        dated_full = [r for _n, _s, r in _all_dates(films, [full]) if r]
        dated_masked = [r for _n, _s, r in _all_dates(films, masked) if r]
        if dated_full and dated_masked and max(dated_full) <= min(dated_masked):
            return NamingVerdict(
                full,
                "b",
                f"填的字一致 (「{full_fill}」), 用完整写法的片 (最晚 {max(dated_full)}) 不晚于用打码写法的片 (最早 {min(dated_masked)}), "
                f"网上片名里出现过完整的字, 是后来才打码的, 取老的完整写法「{full}」: {shown}",
            )
    why = f"; {restore_block}" if restore_block else ""
    basis = f"依据: {shown}" if samples else "网上片名里取不到打码处填的字"
    return NamingVerdict(dmm_name, "c", f"判不出是泛指还是后来才打码{why}, 取 DMM 写法「{dmm_name}」({basis})")


def _all_dates(films: FilmTitles, names: Sequence[str]) -> list[tuple[str, str, str | None]]:
    return [(number, series, release) for series in names for number, release, _titles in films.get(series, ())]
