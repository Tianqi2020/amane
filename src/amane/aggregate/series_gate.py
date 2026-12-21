"""(fork) 系列取值的闸 (纯函数, 无 I/O).

系列名只认官方来源 (``actor_merge.OFFICIAL_ACTOR_SITES``: DMM 及其镜像、片商官网) 给的; 官方没给系列的, 别的来源给的可以补 (前提是它不是明显不是系列名的值; 这些来源各执一词时照旧按字段链顺序取第一个). 明显不是系列名的值一律不取, 按规则判, 不写死番号:

- 单个字符 (「B」): 站点把页面上的别的角标当成了系列 (官方来源也检查);
- 省略号截断的残片 (「in…」): 站点只登记了系列名的一小截, 不是完整的系列名 (官方来源也检查); 更长的截断写法在别的来源给了以它开头的完整写法时也不取;
- 与影片的类型标签相同 (「AV Debut」对「デビュー作品」: 按分类归一词表比, 见 ``SeriesCensus.canon``): 那是类别, 不是系列;
- 整句片名: 与任一来源的片名相同, 或包含了整个片名 (片名只有 1~2 个字时不做「包含」判断, 免得误挡), 或占了片名绝大部分 (系列名常是片名的一部分, 但不会是整句片名);
  片名在系列名后面紧接独立的卷号 (``○○ 14``、``○○ VOL.3``、``○○ 第5弾``) 时是「系列名 + 卷号」的标准写法, 不算整句片名.
  比对用的片名与标签只取网上来源的, 旧 NFO 的不算 (调用方负责排除).
- 后两项只对非官方来源做: 官方系列名常常就是第一部片名去掉演员名 / 卷号 (DMM 用首部片名命名系列), 官方站自己的类别也可能与系列同名.
  非官方来源还有两条库内佐证 (``SeriesCensus``, 只读): 同一系列值出现在库里别的番号上、且那部片的片名不是整句片名 → 它是真系列, 不做整句片名否决
  (两个番号的片名都等于系列值的, 是同一部片的两个番号, 仍挡); 值恰好等于库里另一部片的整句片名, 且没有别的片用它做系列 → 挡.

官方没给系列、只有非官方站给的 (12-21 审计 P5, 用户 A-20/A-21「系列要有官方来源佐证」): 库里别的番号上官方来源给过同名系列 (官方只是漏了这一部), 或至少两个独立站点组
各自给出同一个系列名时才补; 单个非官方站给的、库里也没有官方同名系列的不取 (留空, 不再写进影片与 NFO). 没有库内统计 (``census`` 为 ``None``) 时不做这一关.

官方都没给系列、别的来源说法不一时, 按独立站点组 (``site_group``) 多数取; 票数打平就不取 (留空), 由调用方写日志 (``SeriesGate.note``).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from ..utils.language import is_romanized
from ..utils.name_key import match_key
from .actor_merge import OFFICIAL_ACTOR_SITES, site_group

__all__ = ["SeriesCensus", "SeriesGate", "build_series_gate", "not_a_series_reason", "title_reason"]

_MIN_CONTAINED = 8
"""系列名包含在片名里时, 至少要有这么多个字、且占片名 ``_MIN_SHARE`` 以上才当作「整句片名」(短系列名常是片名的一部分: 「○○シリーズ」)."""
_MIN_SHARE = 0.8
_ELLIPSES = ("…", "...", "‥", "・・・", "．．．")
_MAX_TRUNCATED_KEY = 3
"""以省略号结尾、去掉省略号后比对键不超过这么多个字的系列名是截断的残片 (「in…」); 更长的 (「あの日…」) 可能是真名, 不挡."""
_MIN_TITLE_KEY_FOR_CONTAINS = 3
"""片名比对键不到这么多个字时, 不做「系列名包含整个片名」的否决 (1~2 字的片名几乎什么系列名里都包含得了)."""
_MIN_INDEPENDENT_SITES = 2
"""官方没给系列时, 非官方的系列名没有库内官方佐证也能采用的最少独立站点组数 (不是「单站」)."""
_VOLUME_AFTER = re.compile(
    r"^\W*(?:vol|no|part|第)?\W*(?:\d+|[Ⅰ-Ⅻⅰ-ⅻ]+)(?:st|nd|rd|th|弾|巻|章|話|集|作|部)?(?!\w)", re.IGNORECASE
)
"""片名里系列名后面紧接的独立卷号; 数字后面直接跟字 (``4時間``、``14人``) 的是片长 / 人数, 不算卷号."""


@dataclass(frozen=True, slots=True)
class SeriesCensus:
    """库里网上来源快照 (不含旧 NFO、旧快照与身份存疑的) 的系列 / 片名统计 (只读, 由 ``db/series_census.py`` 载入)."""

    films: Mapping[str, Mapping[str, tuple[str, ...]]] = field(default_factory=dict)
    """系列比对键 -> {番号: 该片各来源片名的比对键}: 这个系列值出现在哪些番号上."""
    titles: Mapping[str, frozenset[str]] = field(default_factory=dict)
    """片名比对键 -> 有这个片名的番号."""
    canon: Callable[[str], str | None] | None = None
    """标签 / 系列值的分类归一键 (同一类别的各种写法给同一个键, 不是类别给 ``None``), 按项目的分类归一词表 (``parsing/genre_canon``)."""
    writings: Mapping[str, str] = field(default_factory=dict)
    """系列比对键 -> 库里的原写法 (官方来源给的优先, 再取出现最多的): 截断写法换成完整写法时写它 (``full_writing``)."""

    official: Mapping[str, frozenset[str]] = field(default_factory=dict)
    """(12-21 审计 P5) 系列比对键 -> 官方来源 (``OFFICIAL_ACTOR_SITES``) 给了这个系列值的番号."""

    def official_elsewhere(self, value: str, number: str) -> bool:
        """这个系列值在库里别的番号上有官方来源给的 (不含本片): 官方给过同名系列, 本片只是官方漏了."""
        me = number.upper()
        return any(n.upper() != me for n in self.official.get(match_key(value), frozenset()))

    def other_films(self, value: str, number: str) -> Mapping[str, tuple[str, ...]]:
        """这个系列值在库里别的番号上的出现 (不含本片)."""
        me = number.upper()
        return {n: t for n, t in self.films.get(match_key(value), {}).items() if n.upper() != me}

    def full_writing(self, value: str, number: str) -> str | None:
        """截断写法 (以省略号结尾) 在库里的完整写法: 别的番号上同一部片的来源同时给了这个截断写法和一个以它开头、更长的写法 (同一部片的两个来源
        写的是同一个系列), 而且这样的更长写法只有一个、那部片与本片番号前缀相同 (同一厂牌的番号) 时, 返回那个完整写法; 否则 ``None``.
        只读库内统计, 不看本片自己的来源 (本片来源里有完整写法时由 ``build_series_gate`` 处理)."""
        text = value.strip()
        if not text.endswith(_ELLIPSES):
            return None
        stem = match_key(text)
        if not stem:
            return None
        prefix = _number_prefix(number)
        holders = {n for n in self.other_films(text, number) if _number_prefix(n) == prefix}
        if not prefix or not holders:
            return None
        found = {
            key
            for key, films in self.films.items()
            if key != stem and key.startswith(stem) and any(n in holders for n in films)
        }
        if len(found) != 1:
            return None
        (key,) = found
        return self.writings.get(key)

    def other_title_numbers(self, value: str, number: str) -> frozenset[str]:
        """库里别的番号中, 片名等于这个值的."""
        me = number.upper()
        return frozenset(n for n in self.titles.get(match_key(value), frozenset()) if n.upper() != me)


_NUMBER_PREFIX = re.compile(r"^\d*([A-Za-z]+)")


def _number_prefix(number: str) -> str:
    """番号的字母前缀 (``MEYD-115`` -> ``MEYD``; 开头的数字段不算): 同一厂牌的番号共用它."""
    match = _NUMBER_PREFIX.match(number.strip())
    return match.group(1).upper() if match else ""


def title_reason(key: str, titles: Iterable[str]) -> str | None:
    """系列值 (比对键) 是整句片名的理由, 不是则 ``None``."""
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


def _is_genre(value: str, tags: Sequence[str], census: SeriesCensus | None) -> bool:
    key = match_key(value)
    if key in {k for tag in tags if (k := match_key(tag))}:
        return True
    if census is None or census.canon is None:
        return False
    canon = census.canon(value)
    return canon is not None and canon in {c for tag in tags if (c := census.canon(tag)) is not None}


def not_a_series_reason(
    value: str,
    *,
    titles: Iterable[str],
    tags: Iterable[str],
    official: bool = False,
    census: SeriesCensus | None = None,
    number: str = "",
) -> str | None:
    """明显不是系列名的理由 (是系列名则为 ``None``). ``official``: 官方来源只查单个字符与截断残片."""
    text = value.strip()
    key = match_key(text)
    if len(key) <= 1:
        return "单个字符"
    if text.endswith(_ELLIPSES) and len(key) <= _MAX_TRUNCATED_KEY:
        return "省略号截断的残片, 不是完整的系列名"
    if official:
        return None
    title_list, tag_list = list(titles), list(tags)
    if _is_genre(text, tag_list, census):
        return "与影片的类型标签相同, 是类别不是系列"
    why = title_reason(key, title_list)
    if census is None:
        return why
    others = census.other_films(text, number)
    if why is not None:
        # 跨片豁免: 别的番号也用这个系列值, 且其中有一部的片名不是整句片名 → 真系列
        if any(title_reason(key, ts) is None for ts in others.values()):
            return None
        return why
    if not others and census.other_title_numbers(text, number):
        return "与库内另一部片的整句片名相同"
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
    candidates: Sequence[tuple[str, str]],
    *,
    titles: Iterable[str],
    tags: Iterable[str],
    census: SeriesCensus | None = None,
    number: str = "",
    untrusted: Collection[str] = (),
) -> SeriesGate:
    """``candidates``: 链上各来源 (来源键, 系列名), 按链顺序. 官方来源给的 (过形状关) 一律可取; 官方都没给时, 别的来源给的都可取 (各执一词时由字段链顺序定).

    ``untrusted``: 身份还没定下的来源键 (存疑的站, 或第一段没能定下主群): 即使是官方站也不享受「只认官方」的优先, 与别的来源一样按链顺序 / 多数取."""
    gate = SeriesGate()
    title_list, tag_list = list(titles), list(tags)
    distrust = set(untrusted)

    def is_official(key: str) -> bool:
        return key.split(":", 1)[0] in OFFICIAL_ACTOR_SITES and key not in distrust

    shaped: list[tuple[str, str]] = []
    for key, value in candidates:
        why = not_a_series_reason(
            value,
            titles=title_list,
            tags=tag_list,
            official=is_official(key),
            census=census,
            number=number,
        )
        if why is None and _truncated(value, (v for k, v in candidates if k != key)):
            why = "被截断的写法, 别的来源有完整写法"
        if why is not None:
            gate.rejected[key] = why
        else:
            shaped.append((key, value))
    official = [(k, v) for k, v in shaped if is_official(k)]
    if official:
        gate.allowed = {k for k, _ in official}
        gate.rejected.update({k: "官方来源有系列名, 只认官方的" for k, _ in shaped if k not in gate.allowed})
        return gate
    if census is not None:
        # (fork, 12-21 审计 P5) 官方没给: 非官方站的系列名要有佐证才补 (库内别处官方给过同名系列, 或两个独立站点组都给了); 身份未定的官方站不查这一关
        sites: dict[str, set[str]] = {}
        for key, value in shaped:
            sites.setdefault(match_key(value), set()).add(site_group(key))
        kept: list[tuple[str, str]] = []
        for key, value in shaped:
            if (
                key.split(":", 1)[0] in OFFICIAL_ACTOR_SITES
                or census.official_elsewhere(value, number)
                or len(sites[match_key(value)]) >= _MIN_INDEPENDENT_SITES
            ):
                kept.append((key, value))
            else:
                gate.rejected[key] = (
                    "官方没给系列, 只有非官方站给了这个系列名, 库里别的片上也没有官方来源的同名系列佐证, 不取"
                )
        shaped = kept
        if not shaped:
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
