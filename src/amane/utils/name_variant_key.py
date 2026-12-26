"""比对键之外的两把键与相近写法判定, 供分类查重 (``handlers/facet_dedup.py``) 用; 不改存库的名字与 ``match_key`` 列.

- ``variant_key``: 在 ``match_key`` 之前把日文新字体折成旧字体 (``気→氣``, 之后繁转简成 ``气``), 并把夹在两个字母之间、
  落了单的括号当撇号去掉 (旧 NFO 里的 ``OFFICE K」S`` 与 ``OFFICE K’S``). 对照表 ``data/jp_old_variants.json``
  由 ``scripts/gen_jp_old_variants.py`` 从 Unicode 官方 Unihan 数据生成, 不手写条目. 键相同 = 确定是同一个名字.
- ``loose_key``: 再把有歧义的新字体 (``弁``、``芸`` 等在中文里另有其字的) 也折掉; 只用来提待审候选.
- ``distinct_kanji``: 两个名字的键相同只是因为简体转换把两个不同的日文汉字并到了一起 (``嬢``/``娘``、``復``/``複``): 这样的不自动合并.
- ``same_only_by_phrase``: 只有按词组转简体才相同 (``仲介``/``中介``): 查重只提待审, 刮削写入不归并.
- ``near_difference``: 两个键只差一两个字时说明差在哪 (长音、小假名、浊点、一个汉字、末尾数字、其它), 相差太多返回 None.
- ``near_pairs``: 在一批键里找相近的对, 用「删字邻域」索引, 不做全量两两比较: 每个键生成删掉 1 个字的变体 (长度 >= 7 的再删 2 个字),
  按变体建字典, 同一变体下的键才互为候选, 再交给 ``near_difference`` 判定; 差 1~2 个字的对不会漏.
"""

import json
import unicodedata
from collections import defaultdict
from collections.abc import Iterable
from difflib import SequenceMatcher
from functools import cache
from importlib.resources import files

from .name_key import match_key, strip_custom_marker, strip_unimportant

TABLE_FILE = "jp_old_variants.json"
_OPEN = "([<{（［＜｛【〈《「『"
_CLOSE = ")]>}）］＞｝】〉》」』"
_SMALL_KANA = str.maketrans(
    "ぁぃぅぇぉっゃゅょゎゕゖァィゥェォッャュョヮヵヶ", "あいうえおつやゆよわかけアイウエオツヤユヨワカケ"
)
_MIN_NEAR = 4
"""短于这个长度的键不提相近 (两三个字的名字差一个字多半是另一个名字)."""
_DEEP_LEN = 7
"""长度达到这个值的键再生成删 2 个字的变体 (相近判定里最长的一方超过 8 个字才允许差 2 个字, 另一方至少 7 个字)."""


@cache
def _tables() -> tuple[dict[int, str], dict[int, str]]:
    data = json.loads(files("amane.data").joinpath(TABLE_FILE).read_text(encoding="utf-8"))
    strict = {ord(new): old for new, old in data["fold"].items()}
    loose = {**strict, **{ord(new): olds[0] for new, olds in data["ambiguous"].items()}}
    return strict, loose


def _latin(ch: str) -> bool:
    return ch.isascii() and ch.isalnum()


def _stray_brackets(name: str) -> str:
    """去掉夹在两个字母 / 数字之间、配不上对的括号 (``K」S``): 这是撇号的误写, 不是括号."""
    text = unicodedata.normalize("NFKC", name)
    out = []
    for index, ch in enumerate(text):
        between = 0 < index < len(text) - 1 and _latin(text[index - 1]) and _latin(text[index + 1])
        if between and ch in _CLOSE and not any(c in _OPEN for c in text[:index]):
            continue
        if between and ch in _OPEN and not any(c in _CLOSE for c in text[index + 1 :]):
            continue
        out.append(ch)
    return "".join(out)


TAIL_PUNCT = "。!?！？…‥"
"""句末标点 (``match_key`` 的 NFKC 已把全角 ！？ 折成半角, 这里两种都列以防万一); 只在名字末尾忽略, 中间的照常比较."""


def _fold_key(name: str, table: dict[int, str]) -> str:
    key = match_key(_stray_brackets(strip_custom_marker(name)).translate(table))
    stripped = key.rstrip(TAIL_PUNCT)
    return stripped or key


def variant_key(name: str) -> str:
    """新字体折成旧字体、落单括号当撇号之后的 ``match_key``; 另外去掉开头的「(自定义)」标记与末尾的句末标点
    (「ヲタサーの姫。」与「ヲタサーの姫」同键). 它是 ``match_key`` 的再折叠, 不保证 ``match_key`` 相同就键相同 (緒/绪、餅/饼 这类字不一样)."""
    strict, _ = _tables()
    return _fold_key(name, strict)


def loose_key(name: str) -> str:
    """``variant_key`` 再折掉有歧义的新字体; 只用来提候选."""
    _, loose = _tables()
    return _fold_key(name, loose)


def _japanese(ch: str) -> bool:
    """日文里在用的汉字 (能用 cp932 编码): 简体字 (时、东) 不在其中."""
    try:
        ch.encode("cp932")
    except UnicodeEncodeError:
        return False
    return _is_han(ch)


def _unconverted(name: str) -> str:
    """``decor_key`` 的同一套整理, 只差不做简体转换和新旧字体折叠."""
    text = unicodedata.normalize("NFKC", _stray_brackets(strip_custom_marker(name))).casefold()
    text = strip_unimportant(text).rstrip(TAIL_PUNCT)
    bare = "".join(ch for ch in text if not _is_decor(ch))
    return bare if len(bare) >= _MIN_DECOR_BASE else text


def same_only_by_phrase(first: str, second: str) -> bool:
    """两个名字只有按词组转简体才相同, 逐字看是不同的字 (``仲介``/``中介``、``反覆``/``反復``)."""
    a, b = _unconverted(first), _unconverted(second)
    return match_key(a) == match_key(b) and "".join(map(match_key, a)) != "".join(map(match_key, b))


def distinct_kanji(first: str, second: str) -> bool:
    """两个名字对得上的位置上有两个不同的日文汉字, 是靠简体转换才算相同的 (``乾``/``幹``、``発射``/``髪射``).

    只靠按词组转换才相同的 (``same_only_by_phrase``) 也算.
    新旧字形 (``広``/``廣``、``沢``/``澤``、``台``/``臺``) 与简体写法对日文写法 (``时间``/``時間``) 不算."""
    if same_only_by_phrase(first, second):
        return True
    a, b = _unconverted(first), _unconverted(second)
    if len(a) != len(b):
        return False
    strict, loose = _tables()
    return any(
        x != y
        and _japanese(x)
        and _japanese(y)
        and x.translate(strict) != y.translate(strict)
        and x.translate(loose) != y.translate(loose)
        and match_key(x.translate(strict)) == match_key(y.translate(strict))
        for x, y in zip(a, b, strict=True)
    )


_DECOR_KEEP = frozenset("●○〇◯■□◎♂♀")
"""看着像装饰符号、实际有别的意思的字符: 打码用字 (``aggregate/unmask.py`` 的 ``MASK_CHARS``) 与性别符号, ``decor_key`` 不去掉它们."""


def _is_decor(ch: str) -> bool:
    """装饰符号: Unicode 「其它符号」类 (☆ ★ ♪ ♡ ♥ ◆ ※ 之类), 不含打码用字."""
    return ch not in _DECOR_KEEP and (unicodedata.category(ch) == "So" or ch == "※")


def decor_key(name: str) -> str:
    """``variant_key`` 再去掉装饰符号 (☆ ★ ♪ ♡ 等): 键相同 = 两个写法只差装饰符号, 是同一个名字 (「サマンサ☆田畑」与「サマンサ★田畑」).

    去掉后只剩不到 2 个字符的名字 (整个名字几乎全是装饰) 不去, 免得不同的符号名都折成空键."""
    key = variant_key(name)
    bare = "".join(ch for ch in key if not _is_decor(ch))
    return bare if len(bare) >= _MIN_DECOR_BASE else key


_MIN_DECOR_BASE = 2


def _is_han(ch: str) -> bool:
    return "㐀" <= ch <= "鿿" or "豈" <= ch <= "﫿" or "\U00020000" <= ch <= "\U0003134f"


def _strip_marks(text: str) -> str:
    return "".join(ch for ch in unicodedata.normalize("NFD", text) if ch not in "゙゚")


def near_difference(first: str, second: str) -> str | None:
    """两个键 (``variant_key``) 只差一两个字时返回中文说明, 否则 None. 两个键相同也返回 None.

    键是简体、小写后的写法, 不拿来显示, 所以说明里不引用具体的字; 审核页会列出原来的各个写法."""
    if first == second or min(len(first), len(second)) < _MIN_NEAR:
        return None
    limit = 1 if max(len(first), len(second)) <= 8 else 2
    ops = [op for op in SequenceMatcher(None, first, second, autojunk=False).get_opcodes() if op[0] != "equal"]
    edits = sum(max(i2 - i1, j2 - j1) for _tag, i1, i2, j1, j2 in ops)
    if edits > limit:
        return None
    removed = "".join(first[i1:i2] for _t, i1, i2, _j1, _j2 in ops)
    added = "".join(second[j1:j2] for _t, _i1, _i2, j1, j2 in ops)
    changed = set(removed + added)
    if changed <= {"ー"}:
        return "只差长音「ー」"
    if first.translate(_SMALL_KANA) == second.translate(_SMALL_KANA):
        return "只差小假名"
    if _strip_marks(first) == _strip_marks(second):
        return "只差浊点 / 半浊点"
    tail = all(i2 == len(first) and j2 == len(second) for _t, _i1, i2, _j1, j2 in ops)
    if tail and changed and all(ch.isdigit() for ch in changed):
        return "只差末尾数字, 可能是同一系列的不同期, 也可能是两个系列"
    if (
        len(ops) == 1
        and ops[0][0] == "replace"
        and len(removed) == len(added) == 1
        and all(_is_han(ch) for ch in removed + added)
    ):
        return "只差一个汉字, 可能是笔误"
    return f"差 {edits} 个字"


def _deletions(key: str) -> set[str]:
    """键本身与删掉 1 个字 (长度 >= 7 的再删 2 个字) 的所有变体."""
    out = {key}
    singles = {key[:i] + key[i + 1 :] for i in range(len(key))}
    out |= singles
    if len(key) >= _DEEP_LEN:
        out |= {single[:i] + single[i + 1 :] for single in singles for i in range(len(single))}
    return out


def near_pairs(keys: Iterable[str]) -> list[tuple[str, str, str]]:
    """一批键里相近的对 ``(键 1, 键 2, 说明)``, 键 1 < 键 2; 索引规则见模块说明."""
    index: dict[str, set[str]] = defaultdict(set)
    for key in set(keys):
        if len(key) >= _MIN_NEAR:
            for variant in _deletions(key):
                index[variant].add(key)
    found: dict[tuple[str, str], str] = {}
    seen: set[tuple[str, str]] = set()
    for members in index.values():
        if len(members) < 2:
            continue
        ordered = sorted(members)
        for position, first in enumerate(ordered):
            for second in ordered[position + 1 :]:
                if (first, second) in seen:
                    continue
                seen.add((first, second))
                if abs(len(first) - len(second)) > 2:
                    continue
                reason = near_difference(first, second)
                if reason is not None:
                    found[(first, second)] = reason
    return [(first, second, reason) for (first, second), reason in sorted(found.items())]


__all__ = [
    "TABLE_FILE",
    "TAIL_PUNCT",
    "distinct_kanji",
    "loose_key",
    "near_difference",
    "near_pairs",
    "same_only_by_phrase",
    "variant_key",
]
