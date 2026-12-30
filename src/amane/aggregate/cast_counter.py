"""(fork) 只凭演员资料页补人 (``cast_ruling``) 时的反证: 有任何一条就不自动补, 进待审写明是哪一条.

* 本片有被身份判定排除的同番号来源: 同一番号是两部不同的片, 页面写的可能是另一部 (页面条目的发行日与片名都和本片一致的放行);
* 现名单只有一人, 同一个站的资料页却要给它加两人以上: 页面那部多半是合集或另一部 (页面条目把名单里那位写成共演者时不算);
* 这张页面上本片的条目写了共演者, 而与现名单零交集;
* 年代对不上: 本片比她库里别的作品 (不含资料页补进的) 最晚一部晚十年以上;
* 她的名字和名单里某一位可能是同一人: 一方的名 (整个名字、空格后的末段、汉字姓后面的假名名) 是另一方某个写法的末尾, 或读音相同.
  读音只从库里已有的假名 / 罗马字写法取, 没有就只比写法. 两边都是全名、生日都有而不同的是两个人, 不算;
* 这张页面是唯一列她的独立来源, 本片条目点到了名单上的人, 却漏了名单上多源一致的人, 又另列了影片来源与各人资料页都没有本片的人
  (实现在 ``cast_ruling._entry_mismatch``: 它要用名单和来源).
"""

import re
from collections.abc import Callable, Sequence

from ..utils.name_variants import romaji_keys
from .actor_merge import costar_pieces

__all__ = ["MIN_NAME_PART", "may_be_same_name"]

MIN_NAME_PART = 2
"""拿来比末尾的名至少几个字: 单字名太容易撞."""

_MIN_ROMAJI = 3
"""比读音的名转成罗马字至少几个字母."""

_SEPARATOR = re.compile(r"[\s・·･]+")
_HAN_THEN_KANA = re.compile(r"[㐀-鿿豈-﫿々ヶ]+([ぁ-ゖァ-ヺー]{2,})")


def _given_parts(name: str) -> set[str]:
    """名字里能单独当「名」比的部分: 整个名字、分开写的末段、汉字姓后面的假名名."""
    out: set[str] = set()
    for piece in costar_pieces(name):
        words = [w for w in _SEPARATOR.split(piece.strip()) if w]
        if not words:
            continue
        out.add("".join(words))
        if len(words) > 1 and not piece.isascii():  # 拉丁字母写法的姓名顺序不定, 末段不一定是名
            out.add(words[-1])
        if found := _HAN_THEN_KANA.fullmatch("".join(words)):
            out.add(found[1])
    return out


def _same_reading(part: str, spelling: str) -> bool:
    """``part`` (假名或拉丁字母的名) 是不是拉丁字母写法 ``spelling`` (姓和名分开写) 里的一段."""
    words = [w for w in _SEPARATOR.split(spelling.strip()) if w]
    if len(words) < 2 or not spelling.isascii() or part.isascii():
        return False
    wanted = {key for key in romaji_keys(part) if len(key) >= _MIN_ROMAJI}
    return any(wanted & romaji_keys(word) for word in words)


def _part_in(name: str, spellings: Sequence[str], key: Callable[[str], str]) -> str | None:
    for part in _given_parts(name):
        wanted = key(part)
        if len(wanted) < MIN_NAME_PART:
            continue
        for spelling in spellings:
            if any(key(piece).endswith(wanted) or _same_reading(part, piece) for piece in costar_pieces(spelling)):
                return spelling
    return None


def may_be_same_name(
    name: str,
    spellings: Sequence[str],
    other: str,
    other_spellings: Sequence[str],
    key: Callable[[str], str],
) -> str | None:
    """两个人可能是同一人时返回对上的那个写法. ``name`` / ``other`` 是两人的署名, 后面各带库里知道的全部写法 (含读音);
    只拿署名里的「名」去比对方的写法 (两个方向), 不拿旧艺名互比. ``key`` 是写法的比对键 (假名折叠后)."""
    return _part_in(name, (other, *other_spellings), key) or _part_in(other, (name, *spellings), key)
