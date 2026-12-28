"""(fork) 只靠别名认到一位演员的署名, 要不要改认同名的另一位; 纯函数, 不读库.

两种依据合起来用:

1. 别名的适用范围: minnano 写 ``甲（某企划）`` 的别名只在那个片商 / 企划的片上用 (``alias_scopes``). 范围外的片不能单凭它认人;
   另有一位展示名就是它的 (库里已有, 或本次改认就要建) 时直接归那一位.
2. 作品表反证: 署名只是这位演员的别名 (没有一处写她的展示名), 她各页面的作品表都没有这部片, 而另有一位叫这个名字的人 ——
   片上这个署名带的官方女优编号不是她的, 或库里展示名就是它的那一位的作品表列着这部片 —— 归那一位. 她的作品表不完整、或只知道有
   另一位但没有哪边列着这部片的进待审; 根本没有另一位的迹象时不动. 她自己的页面认这个名字的 (完整作品表页面列作别名, 或某页主名
   就是它) 不动: 改名前后在 DMM 也会各有一个编号.

``alias`` 按身份比对键比较. 调用方: ``db/repos/alias_reassign.py`` (改认库里已有的片)、``db/alias_films.py::alias_owner`` (写库时).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum

from .actor_identity import fold_number, identity_key

__all__ = ["AliasFilm", "AliasHolder", "Decision", "Namesake", "Verdict", "in_scope", "judge", "scope_key"]


class Verdict(StrEnum):
    STAY = "stay"
    MOVE = "move"
    REVIEW = "review"


@dataclass(frozen=True)
class Decision:
    verdict: Verdict
    reason: str = ""


@dataclass(frozen=True)
class AliasFilm:
    number: str
    names: frozenset[str]
    """网上来源署名 (含括号内外各写法) 的身份比对键."""
    person_ids: frozenset[str] = frozenset()
    """这个别名的署名带的官方女优编号 (DMM)."""
    labels: tuple[str, ...] = ()
    """片商 / 发行商 / 系列的各写法 (库里的与各来源快照的), 判别名适用范围用."""
    locked: bool = False


@dataclass(frozen=True)
class AliasHolder:
    """靠别名认到这部片的那一位."""

    name: str
    other_names: frozenset[str] = frozenset()
    """展示名以外、这次判的别名以外的名字 (身份比对键): 片上署了其中一个就另有依据."""
    scopes: tuple[str, ...] = ()
    """这个别名的适用范围 (空 = 不带范围)."""
    works: frozenset[str] = frozenset()
    """各资料页作品表的番号 (``fold_number``)."""
    complete: bool = False
    """至少一页作品表是完整的."""
    person_ids: frozenset[str] = frozenset()
    """资料页给的她自己的官方女优编号."""
    claimed: frozenset[str] = frozenset()
    """她自己的页面认的名字 (身份比对键): sougouwiki / avwiki_perfect 列出的各名字, 加各页面的主名."""


@dataclass(frozen=True)
class Namesake:
    """库里展示名就是这个别名的另一位."""

    works: frozenset[str] = frozenset()
    person_ids: frozenset[str] = field(default_factory=frozenset)


def scope_key(text: str) -> str:
    """适用范围与片商名的比对键: 去空白标点、大小写与全半角归一."""
    return re.sub(r"[\W_]+", "", identity_key(text) or "")


#: 范围写的是企划 / 网站名, 片上常常只有番号前缀 (MGS 的素人企划).
_SCOPE_PREFIXES: Mapping[str, tuple[str, ...]] = {
    scope_key("シロウトTV"): ("siro",),
    scope_key("ラグジュTV"): ("259luxu", "luxu"),
}


def in_scope(scopes: Iterable[str], number: str, labels: Iterable[str]) -> bool:
    keys = [key for text in labels if (key := scope_key(text))]
    folded = fold_number(number)
    prefix = re.match(r"\d*[a-z]+", folded)
    for scope in scopes:
        wanted = scope_key(scope)
        if not wanted:
            continue
        if any(wanted in key for key in keys):
            return True
        if prefix is not None and prefix.group() in _SCOPE_PREFIXES.get(wanted, ()):
            return True
    return False


def judge(film: AliasFilm, holder: AliasHolder, alias: str, namesake: Namesake | None) -> Decision:
    """``alias``: 身份比对键. 只管「片上署 ``alias``、挂在 ``holder`` 名下」的片."""
    shown = identity_key(holder.name)
    if alias == shown or alias not in film.names:
        return Decision(Verdict.STAY)
    if film.locked or film.names & (holder.other_names | {shown}) or alias in holder.claimed:
        return Decision(Verdict.STAY)
    number = fold_number(film.number)
    if number in holder.works:
        return Decision(Verdict.STAY)
    if holder.scopes and in_scope(holder.scopes, film.number, film.labels):
        return Decision(Verdict.STAY)
    if film.person_ids & holder.person_ids or (namesake is not None and namesake.person_ids & holder.person_ids):
        return Decision(Verdict.STAY)
    other_id = bool(film.person_ids and holder.person_ids)
    listed = namesake is not None and number in namesake.works
    if not (other_id or namesake is not None or holder.scopes):
        return Decision(Verdict.STAY)
    if (other_id or listed) and holder.complete:
        why = (
            f"官方女优编号 {'、'.join(sorted(film.person_ids))} 不是她的"
            if other_id
            else "同名另一位的作品表列着这部片"
        )
        return Decision(Verdict.MOVE, f"署名只是她的别名, 她的作品表没有这部片; {why}")
    # 范围外的带范围别名认不了她, 署名就按主名归属给展示名是它的那一位 (与重刮一致); 署名带的编号两边都不是的除外
    if (
        holder.scopes
        and namesake is not None
        and not (film.person_ids and namesake.person_ids and not film.person_ids & namesake.person_ids)
    ):
        return Decision(Verdict.MOVE, "署名只是她带适用范围的别名, 片不在范围内; 有以它为展示名的另一位")
    missing = "她的作品表不完整" if other_id or listed else "两边的作品表都没有这部片"
    return Decision(Verdict.REVIEW, f"署名只是她的别名, {missing}")
