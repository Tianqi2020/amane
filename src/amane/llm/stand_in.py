"""(fork) 送给 sakura 的人名替身: 占位符 ``⟦T1⟧`` 换成真人样子的日文汉字名再送翻译, 译文回来换回占位符.

模型不知道 ``⟦T1⟧`` 是一个人, 日文以名字收尾的句子 (「…に悩む⟦T1⟧。」) 会被译成把记号原样挂在中文句末, 主语也容易弄反.
换成人名后名字的位置与主语都译得对. 只改发给模型的文字: 缓存、译文记录与译后核对仍按占位符的写法, 不受影响.

替身用字中日同形、简繁同形, 不与原文撞字, 不会在中文里由相邻两个词拼出来 (「里沙」会命中「房间里沙发」), 也不是假名人名常被译成的写法
(原文另有「さなえ」时模型写出的「早苗」会被当成替身). 纯函数, 名单由调用方经 ``playing`` 给出.

同一篇再问时换一个名 (``turn``): 有的替身总被模型换成称呼, 换问法也留不住, 换个名就留得住.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Generator, Iterable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from .term_guard import squash

__all__ = ["Dressed", "Role", "assign_roles", "current_roles", "current_turn", "dress", "playing"]

_WOMEN = {
    "奈津子": "Natsuko",
    "佐知子": "Sachiko",
    "美奈子": "Minako",
    "由希子": "Yukiko",
    "加奈子": "Kanako",
    "沙也加": "Sayaka",
    "佐和子": "Sawako",
    "美佐子": "Misako",
    "久美子": "Kumiko",
    "千佳子": "Chikako",
    "佳代子": "Kayoko",
    "多香子": "Takako",
    "奈保子": "Nahoko",
    "小夜子": "Sayoko",
    "早智子": "Sachiko",
    "志津子": "Shizuko",
    "和歌子": "Wakako",
    "美智子": "Michiko",
    "千代子": "Chiyoko",
    "百合香": "Yurika",
    "杏奈": "Anna",
    "朋美": "Tomomi",
    "奈央": "Nao",
    "茉奈": "Mana",
    "香澄": "Kasumi",
    "知佳": "Chika",
}
_MEN = {
    "拓也": "Takuya",
    "秀明": "Hideaki",
    "健二": "Kenji",
    "孝太郎": "Kotaro",
    "康平": "Kohei",
    "慎一郎": "Shinichiro",
    "洋平": "Yohei",
    "幸太郎": "Kotaro",
    "直人": "Naoto",
    "克己": "Katsumi",
}
"""名 -> 罗马字: 模型有时在译文里替名字加注读音."""
_ROMAJI = _WOMEN | _MEN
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
    romaji: tuple[str, ...] = ()
    """用到的替身名的罗马字."""

    def undress(self, translated: str) -> str:
        """译文里的替身换回占位符. 整名只剩姓或只剩名时也认得出是谁.

        模型常把姓名间的空格去掉, 同一个人的几种写法就分不开: 出现次数与原文一样时依次还原, 不一样时按 ``owners``.
        """
        if not self.owners:
            return translated
        translated = _without_romaji(translated, self.romaji)
        pattern = re.compile("|".join(re.escape(s) for s in sorted(self.owners, key=lambda s: (-len(s), s))))
        found = [self.owners[m[0]] for m in pattern.finditer(translated)]
        for order in self.spellings:
            places = [at for at, owner in enumerate(found) if owner in order]
            if len(places) == len(order):
                for at, owner in zip(places, order, strict=True):
                    found[at] = owner
        owners = iter(found)
        return pattern.sub(lambda _: f"⟦T{next(owners)}⟧", translated)


def _without_romaji(text: str, romaji: Sequence[str]) -> str:
    """去掉括号里替身名的罗马字 (「（日语：…，英语：Shiraishi Natsuko）」), 括号空了连括号一起去掉."""
    if not romaji:
        return text
    noted = re.compile(rf"\b(?:{'|'.join(romaji)})\b", re.IGNORECASE)

    def clean(match: re.Match[str]) -> str:
        if noted.search(match[2]) is None:
            return match[0]
        kept = [part for part in re.split("([、，,;；])", match[2]) if noted.search(part) is None]
        inner = re.sub("([、，,;；])[、，,;；]+", r"\1", "".join(kept)).lstrip("、，,;； ").rstrip("、，,;；")
        return f"{match[1]}{inner}{match[3]}" if inner else ""

    return re.sub("([（(])([^（）()]*)([）)])", clean, text)


def dress(text: str, roles: Sequence[Role], turn: int = 0) -> Dressed:
    """``text`` 里的占位符换成替身. 同样的原文、名单与 ``turn`` (这是第几次再问) 永远得到同样的替身; 替身用完时其余的留着占位符."""
    text = _NICKNAME.sub(r"\1ちゃん", text)
    marks = [i for m in _MARK.finditer(text) if (i := int(m[1]) - 1) in range(len(roles))]
    used = Counter(marks)
    women, men, surnames = _free(_WOMEN, text, turn), _free(_MEN, text, turn), _free(_SURNAMES, text)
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
        tuple(sorted({_ROMAJI[given] for given in given_of.values()})),
    )


def _free(pool: Iterable[str], text: str, turn: int = 0) -> Iterator[str]:
    """不与原文撞字的替身, 从第 ``turn`` 个开始轮着给."""
    lowered = text.lower()
    names = [name for name in pool if name not in text and _ROMAJI.get(name, name).lower() not in lowered]
    start = turn % len(names) if names else 0
    return iter(names[start:] + names[:start])


_ROLES: ContextVar[tuple[Role, ...]] = ContextVar("stand_in_roles", default=())
_TURN: ContextVar[int] = ContextVar("stand_in_turn", default=0)


@contextmanager
def playing(roles: Sequence[Role], turn: int = 0) -> Generator[None]:
    """这段时间里送翻译的原文, 占位符各是谁 (``assign_roles``), 这是第几次再问 (``turn``). 没给时占位符原样送."""
    token, turn_token = _ROLES.set(tuple(roles)), _TURN.set(turn)
    try:
        yield
    finally:
        _ROLES.reset(token)
        _TURN.reset(turn_token)


def current_roles() -> tuple[Role, ...]:
    return _ROLES.get()


def current_turn() -> int:
    return _TURN.get()
