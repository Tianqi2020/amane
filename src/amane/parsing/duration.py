"""片长核对的纯判定: 把一部影片的文件按「一份副本」分组, 分组内时长相加后对照标称片长.

不碰数据库与磁盘; 持久化与审核记录见 ``db/repos/identity_reviews.py``, 触发时机见 ``handlers/duration_review.py``.
"""

import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from .file_info import CD_MARKER_TAIL, parse_file_info

__all__ = [
    "CopyFile",
    "CopyGroup",
    "DurationGap",
    "DurationGapKind",
    "DurationMismatch",
    "bonus_runtime_hits",
    "copy_group_key",
    "copy_groups",
    "duration_judgeable",
    "explain_duration_gap",
    "is_far_duration",
    "judge_duration_group",
    "matching_site_runtimes",
    "mgs_bonus_minutes",
    "mgs_runtime_sites",
]


@dataclass(frozen=True)
class CopyFile:
    """分组需要的文件事实."""

    id: int
    library_id: int
    path: str
    duration: float | None


class CopyGroup(list[CopyFile]):
    """一份副本的文件 (按 id 升序). ``ambiguous`` 为真表示分集号对不上 (重复 / 不连续), 凑不出一份确定的副本: 不判."""

    ambiguous: bool = False


@dataclass(frozen=True)
class _Part:
    number: int
    strong: bool
    """文件名里的 cd / part 标记 (强); 否则是 -A / -B / -1 这类后缀或父目录 CDn (弱, 也可能是重名加的后缀)."""
    key: tuple[int, str, str]
    """(库, 分组目录, 去掉分集标记后的文件名小写)."""


_STRONG = re.compile(r"[-_.](?:CD|PART)(\d{1,2})", re.IGNORECASE)
_WEAK_LETTER = re.compile(r"-([AB])(?=\.|$)", re.IGNORECASE)
_WEAK_DIGIT = re.compile(rf"-([1-9])(?={CD_MARKER_TAIL})", re.IGNORECASE)


def _part_of(file: CopyFile) -> _Part | None:
    """文件在一份多段副本里的位置; 不是分段 (没有分集号) 为 None.

    分集号与解析器一致 (``parse_file_info(path).cd``): 先看文件名, 再看直接父目录 (CDn / PARTn). 来自父目录的按祖父目录分组.
    分组键含去掉分集标记后的文件名, 所以 ``X-cd1`` / ``X-cd2`` 一组, ``X-C-cd1`` (中字副本) 另成一组.
    """
    path = Path(file.path)
    stem = path.stem
    if (m := _STRONG.search(stem)) is not None:
        number, strong, bare = int(m[1]), True, stem[: m.start()] + stem[m.end() :]
    elif (m := _WEAK_LETTER.search(stem)) is not None:
        number, strong, bare = ord(m[1].upper()) - ord("A") + 1, False, stem[: m.start()] + stem[m.end() :]
    elif (m := _WEAK_DIGIT.search(stem)) is not None:
        # 分集号之后的中字 / 破解标记留在分组键里: X-1-U / X-2-U 一组, X-1 / X-2 另成一组.
        number, strong, bare = int(m[1]), False, stem[: m.start()] + stem[m.end() :]
    else:
        cd = parse_file_info(path=path).cd
        if cd is None:
            return None
        return _Part(cd, False, (file.library_id, str(path.parent.parent), stem.casefold()))
    return _Part(number, strong, (file.library_id, str(path.parent), bare.casefold()))


def copy_group_key(file: CopyFile) -> tuple[int, str, str] | None:
    """多段副本的分组键; 不是分段为 None. 供「同目录还有没挂上影片的分段」的判断复用."""
    part = _part_of(file)
    return part.key if part is not None else None


def copy_groups(files: Sequence[CopyFile]) -> list[CopyGroup]:
    """按「一份副本」分组: 没有分集号的文件各算一份; 有分集号的按 (库, 目录, 去掉分集标记的文件名) 合成一份 (多段).

    同一影片的普通 / 无码 / 破解 / 流出 / 中字、保留两份、跨库的多份副本因此不会相加. 分集号对不上的组 (重复, 或全由
    -A / -B / -1 这类弱后缀构成却不是从 1 起连续编号; 弱后缀也可能是重名时加的) 标为 ``ambiguous``; 单个弱后缀文件当作独立一份.
    组按最小文件 id 排序, 组内按 id 排序.
    """
    singles: list[CopyGroup] = []
    parted: dict[tuple[int, str, str], list[tuple[CopyFile, _Part]]] = {}
    for file in sorted(files, key=lambda f: f.id):
        part = _part_of(file)
        if part is None:
            singles.append(CopyGroup([file]))
        else:
            parted.setdefault(part.key, []).append((file, part))
    groups = list(singles)
    for members in parted.values():
        group = CopyGroup(f for f, _ in members)
        numbers = [p.number for _, p in members]
        if len(members) == 1 and not members[0][1].strong:
            pass  # 孤立的弱后缀: 就是一份普通副本
        elif len(set(numbers)) != len(numbers) or (
            not any(p.strong for _, p in members) and sorted(numbers) != list(range(1, len(numbers) + 1))
        ):
            group.ambiguous = True
        groups.append(group)
    return sorted(groups, key=lambda group: group[0].id)


@dataclass(frozen=True)
class DurationMismatch:
    """实际片长与标称片长相差超出容差."""

    runtime_minutes: int
    total_seconds: float
    precise: bool
    """两个容差都为 0 时按一位小数显示实际分钟数, 否则取整."""

    @property
    def actual_minutes(self) -> int | float:
        minutes = self.total_seconds / 60
        return round(minutes, 1) if self.precise else round(minutes)

    @property
    def reason(self) -> str:
        actual = f"{self.actual_minutes:.1f}" if self.precise else str(self.actual_minutes)
        return f"片长不符：标称 {self.runtime_minutes} 分 / 实际 {actual} 分"


def duration_judgeable(runtime_minutes: int | None, durations: Sequence[float | None]) -> bool:
    """能不能判: 有标称片长 (大于 0)、有文件, 且每个文件都有时长 (多段缺一段凑不出总长). 不能判时 ``judge_duration_group`` 也返回 None."""
    if runtime_minutes is None or runtime_minutes <= 0 or not durations:
        return False
    return all(d is not None and d > 0 for d in durations)


def judge_duration_group(
    runtime_minutes: int | None, durations: Sequence[float | None], *, percent: float, minutes: float
) -> DurationMismatch | None:
    """一份副本的判定; ``None`` 表示相符或不判.

    容差 ``max(标称 × percent / 100, minutes)``; 差值大于容差才判 (恰好等于算相符), 偏长偏短同样判.
    标称缺失 / 为 0、没有文件、任一文件时长缺失都不判 (多段缺一段凑不出总长).
    """
    if not duration_judgeable(runtime_minutes, durations):
        return None
    assert runtime_minutes is not None
    seconds = sum(d for d in durations if d is not None)
    expected = runtime_minutes * 60.0
    tolerance = max(expected * percent / 100, minutes * 60.0)
    if abs(seconds - expected) <= tolerance:
        return None
    return DurationMismatch(
        runtime_minutes=runtime_minutes, total_seconds=seconds, precise=percent == 0 and minutes == 0
    )


MGS_RUNTIME_SITES = frozenset({"mgstage", "wayback_mgstage"})
"""片长来自 MGS 配信页的来源 (现行页与网页存档里的旧页): 配信版带特典, 比 DMM 的 DVD 片长长."""


def mgs_runtime_sites(site_runtimes: Mapping[str, int | None]) -> dict[str, int]:
    """各站片长里来自 MGS 配信页的 (站名 -> 片长, 有值的)."""
    return {site: rt for site, rt in site_runtimes.items() if site in MGS_RUNTIME_SITES and rt is not None and rt > 0}


def matching_site_runtimes(
    site_runtimes: Mapping[str, int | None], durations: Sequence[float | None], *, percent: float, minutes: float
) -> dict[str, int]:
    """文件总时长与哪些 MGS 配信页 (``MGS_RUNTIME_SITES``) 的片长对得上 (容差同 ``judge_duration_group``): 站名 -> 片长.
    只认 MGS: 别的来源对上了仍按不符报, 留给人看."""
    return {
        site: rt
        for site, rt in site_runtimes.items()
        if site in MGS_RUNTIME_SITES
        and rt is not None
        and judge_duration_group(rt, durations, percent=percent, minutes=minutes) is None
        and duration_judgeable(rt, durations)
    }


_BONUS_MINUTES = re.compile(r"\+\s*(\d{1,3})\s*分")


def mgs_bonus_minutes(title: str | None) -> int | None:
    """(fork) MGS 配信页片名写明的特典分钟数 (「【MGSだけのおまけ映像付き+30分】」); 没写为 ``None``."""
    match = _BONUS_MINUTES.search(unicodedata.normalize("NFKC", title or ""))
    return int(match.group(1)) or None if match else None


def bonus_runtime_hits(
    site_runtimes: Mapping[str, int | None],
    durations: Sequence[float | None],
    bonus: int,
    *,
    percent: float,
    minutes: float,
) -> dict[str, int]:
    """(fork) MGS 配信版比普通版多 ``bonus`` 分钟的特典: 哪些非 MGS 来源的片长加上它和文件总时长对得上 (站名 -> 普通版片长)."""
    plus = {
        site: rt + bonus
        for site, rt in site_runtimes.items()
        if site not in MGS_RUNTIME_SITES and rt is not None and rt > 0
    }
    return {
        site: total - bonus
        for site, total in plus.items()
        if judge_duration_group(total, durations, percent=percent, minutes=minutes) is None
        and duration_judgeable(total, durations)
    }


FAR_RATIO = 0.3
"""「差得很远」的比例下限: 差距超过标称的 30%."""
FAR_MINUTES = 30
"""「差得很远」的绝对下限 (分钟)."""


def is_far_duration(runtime_minutes: int, seconds: float, *, percent: float, minutes: float) -> bool:
    """文件时长与标称片长差得很远: 差距大于 ``max(标称 × 30%, 30 分, 2 × 片长核对容差)`` (取三者里最严的).

    ``FileDuration.far_from`` 与片长不符的细分说明 (``explain_duration_gap``) 共用这一口径; 调用方保证标称 > 0、时长 > 0.
    """
    expected = runtime_minutes * 60.0
    tolerance = max(expected * percent / 100, minutes * 60.0)
    return abs(seconds - expected) > max(expected * FAR_RATIO, FAR_MINUTES * 60.0, 2 * tolerance)


class DurationGapKind(StrEnum):
    LIKELY_EXTRA = "likely_extra"
    """文件比各站标称都长: 可能含预告或特典."""
    LIKELY_TRIMMED = "likely_trimmed"
    """文件比各站标称都短: 可能被剪短."""


@dataclass(frozen=True)
class DurationGap:
    """文件时长对不上任何站、但每个站都只差一点且方向一致时的细分说明 (只用于展示, 不改变任何判定)."""

    kind: DurationGapKind
    minutes: int
    """各站差距里最小的一个 (取整分钟): 至少这么多, 再小解释不了任何一个站."""


def explain_duration_gap(
    site_runtimes: Sequence[int | None], total_seconds: float, *, percent: float, minutes: float
) -> DurationGap | None:
    """文件总时长与各站标称片长的差距细分; 不满足条件返回 None.

    条件: 至少一个站给了片长 (大于 0); 所有给了片长的站都「差一点」(超出容差、没到 ``is_far_duration``;
    落在容差内的站说明不是对不上, 也不加说明); 且方向一致 (都是文件更长或都是文件更短). 阈值全部来自片长核对容差, 没有新数字.
    差多少分钟取各站差距的最小值: 它是「无论以哪个站为准至少差这么多」的下限, 不受个别偏离大的站拉扯 (中位数会被站数奇偶与离群值影响).
    """
    valid = [r for r in site_runtimes if r is not None and r > 0]
    if not valid or total_seconds <= 0:
        return None
    signs: set[int] = set()
    gaps: list[float] = []
    for runtime in valid:
        delta = total_seconds - runtime * 60.0
        if judge_duration_group(runtime, [total_seconds], percent=percent, minutes=minutes) is None:
            return None  # 有站吻合: 不是「谁都对不上」
        if is_far_duration(runtime, total_seconds, percent=percent, minutes=minutes):
            return None
        signs.add(1 if delta > 0 else -1)
        gaps.append(abs(delta) / 60.0)
    if len(signs) != 1:
        return None
    rounded = round(min(gaps))
    if rounded <= 0:
        return None  # 取整后不足一分钟: 没有可说的
    kind = DurationGapKind.LIKELY_EXTRA if signs == {1} else DurationGapKind.LIKELY_TRIMMED
    return DurationGap(kind=kind, minutes=rounded)
