"""(fork) 片名里写的出演人数 (「4名収録」「美人上司2人」) 与名单人数的核对 (用户 12-20): 纯函数, 不读库.

用户原话: 能确认真实存在、也没有别的反证的演员可以写入, 但片名或封面写了人数时人数要对上; 官方名单没列这个人, 而总人数与官方名单的人数对上了,
就按官方的来. 判定收拢在 ``headcount_verdicts`` 一处 (主合并后与共演补入时 ``engine`` 都调它), 规则按顺序:

1. **片名有人数 N、官方名单完整** (``official_list_is_complete``: 某份官方名单的非男人数 == N): 按官方. 官方没列的人 —— 不论几个来源、是否身份确认、
   是主合并定的还是共演补入的 —— 都不写入, 转待审 ``official_count_matched`` (可撤回). 用户采纳过的、只是名单里已有的人的另一种写法的不算.
   前提: 拿掉这些人之后名单仍不少于 N 人; 少于 N 说明官方列的人在名单里换了写法没认出来, 这时删人有风险, 退到第 2 条.
2. **片名有人数 N、官方名单不完整或没有**: 名单原有的人、两个以上独立来源一致的补入 (用户 12-18 规则)、身份确认的单源补入照常写入; 没确认的单源补入
   (``LOOSE``) 在全部写入后名单人数 (按演员库认同一人后不重复的人数, 曾用名不重复算) 不超过 N 时写入; 少于 N 多半是有人没认出来,
   不拦 (用户 12-21). 超过 N 才转待审 ``count_mismatch``. 名单本来就多于 N 时同样转待审 (以前的「片名人数不可靠就不拦」例外已删:
   它唯一能放进来的就是没确认的单源补入).
3. **片名没写人数**: 不拦, 维持各自的判定.

现行规则本来就不补的候选 (``PENDING``) 不算人数; 第 1 条里官方没列的也改记 ``official_count_matched`` (决定性的原因是官方名单).

片名里的人数只认「N人 / N名」写法 (全角数字与一位汉字数字也认), 排除不是人数的用法 (「10年に1人」「2人きり」「3人目」「人間」); 同一部片的几个片名写了不同的人数
(或同一片名里有几个不同的数字) 时取不出, 当没写. 1 人不算 (单人片名名单只有一人, 没有可核对的共演).
数的不是出演女优全体的写法一律当没写 (宁可不用): 数的是男人 (「男3人」「3人の痴漢」「夫の上司3人」「上司3人に」「黒人3人と」「3人の暴漢に」「おじさん3人」
「3人がかり」「3人組の男」「見知らぬ3人に輪姦され」)、只数一部分 (「妻と娘2人」「母と娘2人」)、混着男性亲属的「N人で」(「姉妹弟」等)、
成语或「二人の / 二人は」(汉字二人多是「两人的……」)、「十人十色」.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum

from ..crawlers.models import FilmActor
from ..enums import ActorGender

__all__ = [
    "Seat",
    "SeatKind",
    "SeatVerdict",
    "count_matches",
    "headcount_verdicts",
    "official_list_is_complete",
    "stated_cast_size",
]

_KANJI = {"二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_COUNT = re.compile(
    r"(?<![0-9０-９に])(?P<n>[0-9０-９]{1,2}|[二三四五六七八九十])\s*(?P<unit>人|名)(?![間目前中気分生達きだっ数ず])"
)
_MALE_BEFORE = re.compile(
    r"(?:男優?|男性|男子|男達|男たち|男ども|おじさん|オジサン|おじいさん|おっさん|おやじ|オヤジ|親父|痴漢師?|チカン|暴漢|黒人|ヤクザ|チンピラ|"
    r"不良|オタク|変態|少年|父|兄|弟|息子|義父|叔父|(?<![女人妻嬢])上司)\s*$"
)
"""数字前面是男人的写法. 「上司」前面是「女 / 美人 / 人妻 / 嬢」的 (「女上司」「美人上司2人」) 是女性, 不算."""
_MALE_AFTER = re.compile(
    r"^\s*組?の?\s*(?:男優?|男性|男子|男達|男たち|おじさん|オジサン|おっさん|おやじ|オヤジ|親父|痴漢|チカン|暴漢|ヤクザ|チンピラ|不良|オタク|変態|少年|"
    r"父|兄|弟|息子|義父|叔父|客|ガキ|上司の|教師)"
)
_GANG_AFTER = re.compile(r"^\s*に")
_GANG_WORD = re.compile(r"輪姦|犯され|犯さる|レイプ|凌辱|陵辱")
_FEMALE_BEFORE = re.compile(r"(?:女|娘|嬢|ギャル|姉|妹|妻|ママ|母|JK|JD|OL|ナース|メイド)\s*$")
"""「N人に…輪姦 / 犯され」数的是施暴的男人; 数字前面是女性 (「痴女3人に犯される」) 时数的是女优, 照取."""
_NOT_CAST_AFTER = re.compile(r"^\s*(?:がかり|掛かり|掛け|十色)")
_TWO_IDIOM = re.compile(r"^\s*(?:の|は|で|だけ|が)")
_PARTIAL_BEFORE = re.compile(r"(?:娘|姉妹|姉|妹|母娘|息子)\s*$")
_MOTHER_WORD = re.compile(r"母|妻|嫁|ママ|お母さん")
_MIXED_FAMILY = re.compile(r"姉妹弟|姉弟|兄妹|兄弟|家族")
_MAX_STATED = 20
"""写得出的上限: 再多的 (「100人斬り」「50人」) 是噱头, 不是名单人数."""


def _value(token: str) -> int:
    if token in _KANJI:
        return _KANJI[token]
    return int(token.translate(str.maketrans("０１２３４５６７８９", "0123456789")))


def stated_cast_size(titles: Iterable[str]) -> int | None:
    """各片名里写的出演人数; 没写、写了不同的数字、或超出 2..``_MAX_STATED`` 时为 ``None``."""
    found: set[int] = set()
    for title in titles:
        for match in _COUNT.finditer(title or ""):
            if _not_the_cast(title, match):
                continue
            found.add(_value(match.group("n")))
    found = {n for n in found if 2 <= n <= _MAX_STATED}
    return next(iter(found)) if len(found) == 1 else None


def _not_the_cast(title: str, match: re.Match[str]) -> bool:
    """这个「N人」数的不是出演女优全体 (男人 / 一部分人 / 混着男性亲属 / 成语), 拿不准的也算."""
    token = match.group("n")
    before, after = title[: match.start()], title[match.end() :]
    return bool(
        (token == "二" and _TWO_IDIOM.match(after))  # 汉字「二人の / 二人は / 二人きり」多是「两人的……」, 不是人数
        or _MALE_BEFORE.search(before)
        or _MALE_AFTER.match(after)
        or _NOT_CAST_AFTER.match(after)
        or (_PARTIAL_BEFORE.search(before) and (_MOTHER_WORD.search(before) or _MIXED_FAMILY.search(title)))
        or (_MIXED_FAMILY.search(title) and after.lstrip().startswith("で"))
        or (_GANG_AFTER.match(after) and _GANG_WORD.search(after) and not _FEMALE_BEFORE.search(before))
    )


def count_matches(stated: int | None, *, non_male: int, total: int | None = None) -> bool:
    """名单 (补入后) 的非男人数 ``non_male`` (或含男优的总人数 ``total``) 等于片名人数; 片名没写人数 (``None``) 不拦."""
    if stated is None:
        return True
    return non_male == stated or (total is not None and total == stated)


def official_list_is_complete(stated: int | None, official: Sequence[FilmActor]) -> bool:
    """片名写了人数、且某份官方名单的非男人数等于它: 官方名单就是完整的名单."""
    if stated is None:
        return False
    return sum(1 for item in official if item.name and item.gender != ActorGender.MALE) == stated


class SeatKind(StrEnum):
    """``headcount_verdicts`` 的一个人: 名单上的, 或共演补入候选按现行规则 (``rescue.judge_costar``) 的判定分类."""

    LISTED = "listed"
    """已在名单上 (主合并定的)."""
    FIRM = "firm"
    """候选: 两个以上独立来源 (站点组) 一致、或用户采纳过的补入 (不受单源人数限制, 用户 12-18)."""
    CONFIRMED = "confirmed"
    """候选: 只有一个站点组列了, 身份确认 (``identity_confirmed``: 演员页作品列表有本片)."""
    LOOSE = "loose"
    """候选: 只有一个站点组列了, 没有身份确认 (``profile_backed``: 演员库资料撑着)."""
    PENDING = "pending"
    """候选: 现行规则本来就不补 (待审), 不算人数."""


class SeatVerdict(StrEnum):
    """``headcount_verdicts`` 的结论; 两种待审的值就是 ``rescue.CostarReason`` 的原因码."""

    KEEP = "keep"
    """人数核对不改变原来的判定 (名单上的留着, 候选照现行规则)."""
    OFFICIAL_COUNT_MATCHED = "official_count_matched"
    """官方名单完整 (人数 == 片名人数) 而没列他: 不写入, 转待审."""
    COUNT_MISMATCH = "count_mismatch"
    """没确认的单源补入, 全部写入后名单人数与片名人数对不上: 不写入, 转待审."""


@dataclass(frozen=True)
class Seat:
    kind: SeatKind
    official: bool = False
    """完整的官方名单 (``official_list_is_complete``) 列了他 (同一人比对由调用方做)."""
    approved: bool = False
    """用户在待审里采纳过他."""
    same_person: bool = False
    """写进去只是名单里已有的人的另一种写法: 不多一个人."""

    @property
    def head(self) -> bool:
        """写进名单会多一个人."""
        return self.kind is not SeatKind.PENDING and not self.same_person


def headcount_verdicts(
    stated: int | None, seats: Sequence[Seat], *, official_complete: bool, males: int = 0
) -> list[SeatVerdict]:
    """片名人数 ``stated`` 对名单上的人与共演补入候选 (``seats``, 只含非男) 的核对, 逐个给出结论 (规则见模块说明).

    ``official_complete``: 有一份官方名单的非男人数 == ``stated``. ``males``: 名单上的男优人数 (第 2 条只看非男人数是否超过 ``stated``, 用不到; 留给调用方一致传参)."""
    keep = [SeatVerdict.KEEP] * len(seats)
    if stated is None:
        return keep
    if official_complete:
        unlisted = [not (seat.official or seat.approved or seat.same_person) for seat in seats]
        remaining = sum(1 for seat, gone in zip(seats, unlisted, strict=True) if seat.head and not gone)
        if remaining >= stated:
            return [SeatVerdict.OFFICIAL_COUNT_MATCHED if gone else SeatVerdict.KEEP for gone in unlisted]
    heads = sum(1 for seat in seats if seat.head)
    if heads <= stated:  # 用户 12-21: 不重复的人数少于片名人数, 多半是有人没认出来, 不拦
        return keep
    return [
        SeatVerdict.COUNT_MISMATCH
        if seat.kind is SeatKind.LOOSE and seat.head and not seat.official and not seat.approved
        else SeatVerdict.KEEP
        for seat in seats
    ]
