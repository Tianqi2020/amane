"""(fork) 只写名不写姓的演员署名 (官网的「りか」「ほのか」, DMM 的「MINAMI」): 单凭它说明不了是谁.

* 身份核对: 与别的站写的全名比不出交集时不算冲突; 全名以它结尾, 或演员库里它可能指的人正是对方写的那位, 算一致
  (``identity._compare_actors``). 素人系列的官网常只给化名 (「えりか」), 别的站写出演员的真名, 两者对不上也不说明是另一部片.
* 共演缺口: 官方来源的名单只有这种署名时不算「齐全」(``costar_gate.official_cast_settled``), 照常请第三段的完整演员表来源;
  它们给的全名在写库时帮共用署名定人 (``db/actor_lookup.generic_witness``).

两处判定用同一口径 (``given_only``): 只看写法, 不看演员库 (同名异人的全名照样是全名, 两个不同的全名仍算冲突).
"""

import re
import unicodedata
from collections.abc import Iterable, Mapping

from ..parsing.actor_name import split_actor_aliases
from .actor_merge import ActorEntity, is_alias_note, is_note_word, live_web_cast_lists

__all__ = ["GIVEN_KANA_MAX", "GIVEN_LATIN_MAX", "given_fits", "given_only", "is_given_name", "web_credits"]

GIVEN_KANA_MAX = 4
"""只写名的假名署名最多几个字: 艺名的名多为两到三个假名, 再长的多半是整个艺名."""

GIVEN_LATIN_MAX = 10
"""只写名的拉丁字母署名 (一个词、不带空格) 最多几个字母."""

_KANA = re.compile(r"[\u3041-\u3096\u30a1-\u30fa\u30fc]+")
_LATIN = re.compile(r"[A-Za-z]+")


def _given_piece(piece: str) -> bool:
    if _KANA.fullmatch(piece):
        return len(piece) <= GIVEN_KANA_MAX
    return bool(_LATIN.fullmatch(piece)) and len(piece) <= GIVEN_LATIN_MAX


def is_given_name(name: str) -> bool:
    """署名本身与括号里的写法 (注记不算) 都只是一个名: 括号里写了全名 (``つくし（大沢つくし）``) 的不算."""
    canonical, aliases = split_actor_aliases(unicodedata.normalize("NFKC", name or "").strip())
    pieces = [canonical, *(alias for alias in aliases if not is_alias_note(alias))]
    return bool(canonical) and all(_given_piece(piece) for piece in pieces)


def given_only(names: Iterable[str]) -> bool:
    """名单 (至少一人) 全是只写名的署名."""
    listed = [name for name in names if name]
    return bool(listed) and all(is_given_name(name) for name in listed)


def given_fits(
    given_names: Iterable[str],
    given_keys: Iterable[str],
    full_keys: Iterable[str],
    full_ids: frozenset[int],
    entities: Mapping[str, ActorEntity] | None = None,
) -> bool:
    """只写名的一方与对方对得上: 对方某个全名的比对键以它的比对键结尾 (比更长), 或它在演员库里指的人 (唯一实体, 或同名异人时的 ``ActorEntity.candidates``)
    里有对方认出的实体."""
    longer = [key for key in full_keys if key]
    if any(key != g and key.endswith(g) for g in given_keys if g for key in longer):
        return True
    if not full_ids or not entities:
        return False
    return any(
        (entity := entities.get(name)) is not None and (entity.ids | entity.candidates) & full_ids
        for name in given_names
        if name
    )


def web_credits(raw: Mapping[str, object]) -> list[tuple[str, ...]]:
    """同片网上来源 (不含旧 NFO) 名单里的每个署名: ``(括号外的写法, 括号里的写法...)``, 注记不算. 一个署名里的几个写法是同一个人."""
    credits: dict[tuple[str, ...], None] = {}
    for names in live_web_cast_lists(raw):
        for name in names:
            head, spelled = split_actor_aliases(name)
            if head:
                credits[(head, *(s for s in spelled if not is_note_word(s)))] = None
    return list(credits)
