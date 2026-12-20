"""(fork) 系列取值的闸 (纯函数, 无 I/O).

系列名只认官方来源 (``actor_merge.OFFICIAL_ACTOR_SITES``: DMM 及其镜像、片商官网) 给的; 官方没给系列的, 别的来源给的可以补 (前提是它不是明显不是系列名的值; 这些来源各执一词时照旧按字段链顺序取第一个). 明显不是系列名的值一律不取, 按规则判, 不写死番号:

- 单个字符 (「B」): 站点把页面上的别的角标当成了系列;
- 省略号截断的残片 (「in…」): 站点只登记了系列名的一小截, 不是完整的系列名; 更长的截断写法在别的来源给了以它开头的完整写法时也不取;
- 与影片的类型标签相同 (「AV Debut」): 那是类别, 不是系列;
- 整句片名 (只查非官方来源): 与任一来源的片名相同, 或包含了整个片名 (片名只有 1~2 个字时不做「包含」判断, 免得误挡), 或占了片名绝大部分;
  片名在系列名后面紧接独立的卷号 (``○○ 14``、``○○ VOL.3``、``○○ 第5弾``) 时是「系列名 + 卷号」的标准写法, 不算整句片名.
  官方来源的系列名是站点登记的系列, 以片名命名的系列 (首卷片名就是系列名、片名是系列名加女优名) 很常见, 片商官网与 DMM 各自登记的也对得上, 不查这一条.
  比对用的片名与标签只取网上来源的, 旧 NFO 的不算 (调用方负责排除).

官方都没给系列、别的来源说法不一时, 按独立站点组 (``site_group``) 多数取; 票数打平就不取 (留空), 由调用方写日志 (``SeriesGate.note``).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from ..utils.language import is_romanized
from ..utils.name_key import match_key
from .actor_merge import OFFICIAL_ACTOR_SITES, site_group

__all__ = ["SeriesGate", "build_series_gate", "not_a_series_reason"]

_MIN_CONTAINED = 8
"""系列名包含在片名里时, 至少要有这么多个字、且占片名 ``_MIN_SHARE`` 以上才当作「整句片名」(短系列名常是片名的一部分: 「○○シリーズ」)."""
_MIN_SHARE = 0.8
_ELLIPSES = ("…", "...", "‥", "・・・", "．．．")
_MAX_TRUNCATED_KEY = 3
"""以省略号结尾、去掉省略号后比对键不超过这么多个字的系列名是截断的残片 (「in…」); 更长的 (「あの日…」) 可能是真名, 不挡."""
_MIN_TITLE_KEY_FOR_CONTAINS = 3
"""片名比对键不到这么多个字时, 不做「系列名包含整个片名」的否决 (1~2 字的片名几乎什么系列名里都包含得了)."""
_VOLUME_AFTER = re.compile(
    r"^\W*(?:vol|no|part|第)?\W*(?:\d+|[Ⅰ-Ⅻⅰ-ⅻ]+)(?:st|nd|rd|th|弾|巻|章|話|集|作|部)?(?!\w)", re.IGNORECASE
)
"""片名里系列名后面紧接的独立卷号; 数字后面直接跟字 (``4時間``、``14人``) 的是片长 / 人数, 不算卷号."""


def not_a_series_reason(value: str, *, titles: Iterable[str], tags: Iterable[str]) -> str | None:
    """明显不是系列名的理由 (是系列名则为 ``None``). ``titles`` 为空即不查整句片名."""
    text = value.strip()
    key = match_key(text)
    if len(key) <= 1:
        return "单个字符"
    if text.endswith(_ELLIPSES) and len(key) <= _MAX_TRUNCATED_KEY:
        return "省略号截断的残片, 不是完整的系列名"
    if key in {k for tag in tags if (k := match_key(tag))}:
        return "与影片的类型标签相同, 是类别不是系列"
    for title in titles:
        title_key = match_key(title)
        if not title_key:
            continue
        if key == title_key or (len(title_key) >= _MIN_TITLE_KEY_FOR_CONTAINS and title_key in key):
            return "是整句片名"
        if (
            len(key) >= _MIN_CONTAINED
            and key in title_key
            and len(key) / len(title_key) >= _MIN_SHARE
            and not _volume_follows(key, title)
        ):
            return "是整句片名"
    return None


def _volume_follows(key: str, title: str) -> bool:
    """片名里比对键 ``key`` 那一段 (系列名) 后面紧接独立的卷号."""
    for end in range(1, len(title) + 1):
        if key in match_key(title[:end]):
            return _VOLUME_AFTER.match(title[end:]) is not None
    return False


def _truncated(value: str, others: Iterable[str]) -> bool:
    """以省略号结尾, 且别的写法以它 (去掉省略号) 开头而更长: 站点截短了的系列名."""
    text = value.strip()
    if not text.endswith(_ELLIPSES):
        return False
    stem = match_key(text)
    return bool(stem) and any((k := match_key(o)) != stem and k.startswith(stem) for o in others)


@dataclass
class SeriesGate:
    """一部片系列字段的取舍结果: ``allowed`` 是链上可取的来源键, ``rejected`` 是被闸挡下的来源键 -> 理由."""

    allowed: set[str] = field(default_factory=set)
    rejected: dict[str, str] = field(default_factory=dict)
    note: str = ""
    """(日志用) ``majority`` 非官方各站说法不同、按独立站点组多数取定 / ``tie`` 打平不取; 其余为空."""


def build_series_gate(
    candidates: Sequence[tuple[str, str]], *, titles: Iterable[str], tags: Iterable[str]
) -> SeriesGate:
    """``candidates``: 链上各来源 (来源键, 系列名), 按链顺序. 官方来源给的 (过形状关) 一律可取; 官方都没给时, 别的来源给的都可取 (各执一词时由字段链顺序定)."""
    gate = SeriesGate()
    title_list, tag_list = list(titles), list(tags)
    shaped: list[tuple[str, str]] = []
    for key, value in candidates:
        why = not_a_series_reason(value, titles=() if _is_official(key) else title_list, tags=tag_list)
        if why is None and _truncated(value, (v for k, v in candidates if k != key)):
            why = "被截断的写法, 别的来源有完整写法"
        if why is not None:
            gate.rejected[key] = why
        else:
            shaped.append((key, value))
    official = [(k, v) for k, v in shaped if _is_official(k)]
    if official:
        gate.allowed = {k for k, _ in official}
        gate.rejected.update({k: "官方来源有系列名, 只认官方的" for k, _ in shaped if k not in gate.allowed})
        return gate
    # 官方没给: 别的来源补. 各站说法不同时按独立站点组多数取, 票数打平就不取 (留空).
    # 罗马字写法与日文写法是同一个系列的两种写法 (后面按字段语言取日文), 不参与票数
    voters = [(k, v) for k, v in shaped if not is_romanized(v)]
    groups: dict[str, set[str]] = {}
    for key, value in voters:
        groups.setdefault(match_key(value), set()).add(site_group(key))
    if len(groups) <= 1:
        gate.allowed = {k for k, _ in shaped}
        return gate
    ranked = sorted((len(g) for g in groups.values()), reverse=True)
    if ranked[0] == ranked[1]:
        gate.note = "tie"
        # 打平: 所有候选 (含不参与票数的罗马字写法) 一起拒掉, 否则 engine 的罗马字退路会采用其中一个落败的写法
        gate.rejected.update({k: "官方没给系列, 各站说法不同且票数打平, 不取" for k, _ in shaped})
        return gate
    winner = max(groups, key=lambda k: len(groups[k]))
    gate.note = "majority"
    gate.allowed = {k for k, v in voters if match_key(v) == winner}
    # 罗马字写法不能与胜者逐字对上, 各站说法已不同时一并拒掉 (只放行写法与胜者对得上的)
    gate.rejected.update(
        {
            k: "官方没给系列, 各站说法不同, 按独立站点组多数取"
            for k, v in shaped
            if is_romanized(v) or match_key(v) != winner
        }
    )
    return gate


def _is_official(source_key: str) -> bool:
    return source_key.split(":", 1)[0] in OFFICIAL_ACTOR_SITES


def series_candidates(chain_keys: Sequence[str], values: Mapping[str, str | None]) -> list[tuple[str, str]]:
    """链上有系列值的来源 (保持链顺序)."""
    return [(key, value) for key in chain_keys if (value := values.get(key))]
