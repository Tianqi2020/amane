"""(fork) 送给 sakura 的人名替身: 占位符 ``⟦T1⟧`` 换成真人样子的日文汉字名再送翻译, 译文回来换回占位符.

模型不知道 ``⟦T1⟧`` 是一个人, 日文以名字收尾的句子 (「…に悩む⟦T1⟧。」) 会被译成把记号原样挂在中文句末, 主语也容易弄反.
换成人名后名字的位置与主语都译得对. 只改发给模型的文字: 缓存、译文记录与译后核对仍按占位符的写法, 不受影响.

替身用字中日同形、简繁同形, 不与原文撞字, 不会在中文里由相邻两个词拼出来 (「里沙」会命中「房间里沙发」), 也不是假名人名常被译成的写法
(原文另有「さなえ」时模型写出的「早苗」会被当成替身). 纯函数, 名单由调用方经 ``playing`` 给出.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Generator, Iterable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from .term_guard import squash

__all__ = ["Dressed", "Role", "assign_roles", "current_roles", "dress", "playing"]

_WOMEN = (
    "奈津子",
    "佐知子",
    "美奈子",
    "由希子",
    "加奈子",
    "沙也加",
    "佐和子",
    "美佐子",
    "久美子",
    "千佳子",
    "佳代子",
    "多香子",
    "奈保子",
    "小夜子",
    "早智子",
    "志津子",
    "和歌子",
    "美智子",
    "千代子",
    "百合香",
    "杏奈",
    "朋美",
    "奈央",
    "茉奈",
    "香澄",
    "知佳",
)
_MEN = ("拓也", "秀明", "健二", "孝太郎", "康平", "慎一郎", "洋平", "幸太郎", "直人", "克己")
_SURNAMES = (
    "白石",
    "青木",
    "北川",
    "西村",
    "山本",
    "吉村",
    "石川",
    "松尾",
    "小林",
    "三浦",
    "水野",
    "石井",
    "川口",
    "高木",
    "大石",
)

_MARK = re.compile(r"⟦T(\d+)⟧(?!\s*[（(][ぁ-ゖァ-ヺー・\s]+[）)])")
"""要换替身的占位符. 括号里只写了读音的 (「⟦T1⟧（いとう なお）」) 不换: 读音与替身对不上, 模型会照读音另编一个名字."""
_NICKNAME = re.compile(r"(⟦T\d+⟧)(?:チャン|たん|タン)")
"""片假名称呼与「たん」会被音译 (「れむたん」→「小坦」), 统一写成「ちゃん」."""
_HAN = re.compile("[一-鿿]")


@dataclass(frozen=True, slots=True)
class Role:
    """一个占位符指的是谁. ``person`` 相同的是同一个人的整名与单独写的名."""

    person: int
    given_only: bool
    man: bool = False
    spaced: bool = False
    """原文的写法姓名之间有空格 (「水谷 あおい」)."""


def assign_roles(terms: Sequence[str], known: Iterable[str], men: Iterable[str] = ()) -> tuple[Role, ...]:
    """占位符的原名 ``terms`` (依编号) 各是谁. ``known`` 是本片所有人名写法: ``terms`` 里是其中某个写法结尾的, 是不带姓的名."""
    pool = {squash(k) for k in known}
    male = {squash(m) for m in men}
    names = [squash(t) for t in terms]
    given = [any(k != n and k.endswith(n) for k in pool) or not _is_full(n) for n in names]
    person: dict[int, int] = {}
    for i, name in enumerate(names):
        if not given[i]:
            person[i] = person.get(names.index(name), i)
    for i, name in enumerate(names):
        if given[i]:
            owner = next((j for j, full in enumerate(names) if not given[j] and full.endswith(name)), None)
            person[i] = person[owner] if owner is not None else names.index(name)
    return tuple(
        Role(person[i], given[i], name in male, not given[i] and name != terms[i].strip())
        for i, name in enumerate(names)
    )


def _is_full(name: str) -> bool:
    return len(name) >= 5 or (len(name) >= 3 and _HAN.search(name) is not None)


@dataclass(frozen=True, slots=True)
class Dressed:
    """换过替身的原文. ``owners``: 替身的写法 (整名、名、姓) -> 占位符编号."""

    text: str
    owners: dict[str, int]
    spellings: tuple[tuple[int, ...], ...] = ()
    """整名有几种写法的人: 原文里依次用的占位符编号."""

    def undress(self, translated: str) -> str:
        """译文里的替身换回占位符. 整名只剩姓或只剩名时也认得出是谁.

        模型常把姓名间的空格去掉, 同一个人的几种写法就分不开: 出现次数与原文一样时依次还原, 不一样时按 ``owners``.
        """
        if not self.owners:
            return translated
        pattern = re.compile("|".join(re.escape(s) for s in sorted(self.owners, key=lambda s: (-len(s), s))))
        found = [self.owners[m[0]] for m in pattern.finditer(translated)]
        for order in self.spellings:
            places = [at for at, owner in enumerate(found) if owner in order]
            if len(places) == len(order):
                for at, owner in zip(places, order, strict=True):
                    found[at] = owner
        owners = iter(found)
        return pattern.sub(lambda _: f"⟦T{next(owners)}⟧", translated)


def dress(text: str, roles: Sequence[Role]) -> Dressed:
    """``text`` 里的占位符换成替身. 同样的原文与名单永远得到同样的替身; 替身用完时其余的留着占位符."""
    text = _NICKNAME.sub(r"\1ちゃん", text)
    marks = [i for m in _MARK.finditer(text) if (i := int(m[1]) - 1) in range(len(roles))]
    used = Counter(marks)
    women, men, surnames = (_free(pool, text) for pool in (_WOMEN, _MEN, _SURNAMES))
    given_of: dict[int, str] = {}
    surname_of: dict[int, str] = {}
    shown: dict[int, str] = {}
    owners: dict[str, int] = {}
    loose: list[tuple[str, int]] = []
    # 同一个人有几种写法 (带不带空格) 时, 译文里认不准的归原文用得最多的那种
    for i in sorted(used, key=lambda i: (-used[i], i)):
        role = roles[i]
        given = given_of.get(role.person) or next(men if role.man else women, None)
        if given is None:
            continue
        given_of[role.person] = given
        if role.given_only:
            shown[i] = given
            owners[given] = i + 1  # 单独写的名优先归它自己, 不归同一人的整名
            continue
        surname = surname_of.get(role.person) or next(surnames, None)
        if surname is None:
            continue
        surname_of[role.person] = surname
        shown[i] = f"{surname} {given}" if role.spaced else surname + given
        owners.setdefault(shown[i], i + 1)
        loose += [(form, i + 1) for form in (surname + given, f"{surname} {given}", given, surname)]
    for form, owner in loose:
        owners.setdefault(form, owner)
    spellings = [
        tuple(i + 1 for i in marks if i in shown and roles[i].person == person and not roles[i].given_only)
        for person in surname_of
    ]
    return Dressed(
        _MARK.sub(lambda m: shown.get(int(m[1]) - 1, m[0]), text),
        owners,
        tuple(order for order in spellings if len(set(order)) > 1),
    )


def _free(pool: Sequence[str], text: str) -> Iterator[str]:
    return (name for name in pool if name not in text)


_ROLES: ContextVar[tuple[Role, ...]] = ContextVar("stand_in_roles", default=())


@contextmanager
def playing(roles: Sequence[Role]) -> Generator[None]:
    """这段时间里送翻译的原文, 占位符各是谁 (``assign_roles``). 没给时占位符原样送."""
    token = _ROLES.set(tuple(roles))
    try:
        yield
    finally:
        _ROLES.reset(token)


def current_roles() -> tuple[Role, ...]:
    return _ROLES.get()
