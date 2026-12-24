"""译文里残留的日文假名: 区分「合法保留的专有名词」与「漏译」.

简介要求全是中文. 能译好就用译文; 节目名、作品里的自造词这类专有名词没有通行译名, 译不好才保留原样. 判定只看译文与原文的文字形态
和类别表, 不含词表式的特例或番号, 口径如下:

- 残留段 = 译文去掉本片人名 (含人名里的假名段) 与汉字名后的假名注音之后, 连续 4 个以上的假名 (只由长音符组成的分隔线不算).
- 合法保留只认专有名词, 必须同时满足:
  - 原文里这个词恰好被「」或『』括起来 (只认这两种括号; 其余括号与标点之间的词不认), 因此不会是助词、动词活用的碎片
    (「全裸でおねだり」的「でおねだり」、「激しくイク瞬間」的「しくイク」);
  - 原文里这个词作为完整的词 (前后不紧挨别的片假名) 出现至少 ``MIN_SOURCE_MENTIONS`` 次. 这是「原文把它当名号反复用」
    的证据: 只出现一次的括号词多是为了强调 (「ファミリーレストラン」で働く), 常用外来语无穷无尽, 列不全, 只靠词表排除
    挡不住表外的词 (コミュニケーション、ボランティア), 所以改为要原文给出正面证据;
  - 含片假名 (纯平假名多是普通词或语法碎片: おっぱい、いちゃいちゃ);
  - 至少 ``MIN_KEPT_LEN`` 个字 (更短的多是常用外来语: ナース、エステ);
  - 不是叠词拟声拟态 (ドキドキ、ムチムチ、いちゃいちゃ), 也不带谓语词尾 (「…あります」是一句话);
  - 不与类别表 (``data/javlibrary_genres.json``) 里的类别名重合或相含 (マッサージ、ナンパ);
  - 不含常见片假名词根 (``data/katakana_roots.json``): 含任一词根就当常见外来语或其复合词 (ファミリーレストラン、
    ガールズバー、クリスマスパーティー). 这一条只是辅助, 宁可把含常见词根的名号判成漏译交人审, 也不把常见词标成保留.
- 其余残留段都按漏译处理; 残留假名占译文三成以上 (主体没译) 时全部按漏译.
- 一个词只有「重译后仍保留原样」才算保留; 这一步由调用方 (``handlers/scrape.py``) 用两次译文判定, 本模块只判单份译文.

纯函数, 不依赖数据库.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache
from importlib.resources import files

from .term_guard import compiled_term

__all__ = [
    "KEPT_NOTE_PREFIX",
    "MODEL_NOTE_PREFIX",
    "ResidueJudgement",
    "is_common_katakana",
    "is_genre_word",
    "is_proper_noun",
    "judge_residue",
    "kana_residue",
    "stray_kana",
]

KEPT_NOTE_PREFIX = "kept_original:"
"""写进字段取值留痕 (``field_notes``) 的前缀: 后接一个保留原样的词."""

MODEL_NOTE_PREFIX = "kept_model:"
"""留痕里记下判定时所用翻译模型的前缀. 片与任务由留痕所在的来源记录自带 (``number`` / ``task_id``)."""

MIN_RESIDUE_LEN = 4
"""残留段的最短长度 (假名数)."""

MIN_KEPT_LEN = 5
"""合法保留的最短长度: 更短的假名词多是常用外来语, 不够独特."""

MIN_SOURCE_MENTIONS = 2
"""合法保留要求原文里这个词 (作为完整的词) 至少出现的次数."""

_KANA_CLASS = "ぁ-ゟァ-ヺー"
_RESIDUE = re.compile(rf"[{_KANA_CLASS}]{{{MIN_RESIDUE_LEN},}}")
_RUN = re.compile(rf"[{_KANA_CLASS}]+")
_KATAKANA = re.compile("[ァ-ヺ]")
_READING = re.compile(r"(?<=[㐀-鿿々])[（(][ぁ-ゟー・ ]{2,16}[）)]")
"""汉字名后括号里的纯平假名读音: 名字的注音, 不是漏译."""

_PREDICATE = re.compile(
    r"ます|ました|ません|です|でした|ください|ている|ていた|たい|ない|ある|いる|する|した|して|れる|から|けど|ので|のに|って|という"
)
"""谓语 / 助动词词尾: 带这些的假名段是一句话, 不是名号."""

_BODY_RATIO = 0.3
"""残留假名占译文的比例达到这个值, 视为主体没译 (整段保留的都算漏译)."""


@dataclass(frozen=True)
class ResidueJudgement:
    """``judge_residue`` 的结果: ``kept`` 是可保留的专有名词, ``failed`` 是漏译的残留段 (按译文出现顺序, 去重)."""

    kept: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()


@lru_cache(maxsize=1)
def _genre_terms() -> frozenset[str]:
    """类别表里的日文类别名 (含按「・」拆开的各段): 常用词的现成词典, 3 个字以上才收."""
    rows: list[dict[str, str]] = json.loads(files("amane.data").joinpath("javlibrary_genres.json").read_bytes())
    terms: set[str] = set()
    for row in rows:
        ja = row.get("ja", "")
        for part in [ja, *ja.split("・")]:
            if len(part) >= 3:
                terms.add(part)
    return frozenset(terms)


def kana_residue(text: str, names: Iterable[str]) -> list[str]:
    """译文去掉这部片的人名 (``names``, 长名优先) 与汉字名后的假名注音后残留的连续假名段.

    只由长音符「ー」组成的不算 (分隔线「ーーーー」).
    """
    ordered = sorted({n for n in names if n}, key=len, reverse=True)
    for name in ordered:
        text = compiled_term(name).sub("", text)
    # 译文里人名的写法与原名不完全一样 (姓用了另一种写法), 假名部分仍是名字, 不是漏译.
    for run in sorted(
        {r for n in ordered for r in _RUN.findall(n) if len(r) >= MIN_RESIDUE_LEN}, key=len, reverse=True
    ):
        text = text.replace(run, "")
    text = _READING.sub("", text)
    return [run for run in _RESIDUE.findall(text) if run.strip("ー")]


_QUOTED = re.compile("「([^「」]+)」|『([^『』]+)』|“([^“”]+)”|【([^【】]+)】")


def stray_kana(text: str, source: str, names: Iterable[str]) -> int:
    """(fork) 译文里不够 ``MIN_RESIDUE_LEN`` 的假名段共几个假名 (「汗だく」「ちんP」): 去掉人名、注音, 以及原文括号里原样留下的词 (「あや」).

    这么短的多半是专名的一截 (「柏木ハウス」), 分不出是不是漏译, 所以只用来决定要不要再问一次、两份译文取哪份, 不算不合格."""
    quoted = {next(filter(None, m.groups())) for m in _QUOTED.finditer(source)}
    for name in sorted({n for n in names if n}, key=len, reverse=True):
        text = compiled_term(name).sub(" ", text)
    for word in sorted(quoted, key=len, reverse=True):
        text = text.replace(word, " ")
    text = _READING.sub(" ", text)
    return sum(len(run) for run in _RUN.findall(text) if len(run) < MIN_RESIDUE_LEN and run.strip("ー"))


def _quoted_in(run: str, source: str) -> bool:
    """原文里这个假名段恰好被「」或『』括起来."""
    return f"「{run}」" in source or f"『{run}』" in source


def _is_reduplication(run: str) -> bool:
    """叠词 (ドキドキ、いちゃいちゃ、ムチムチ): 拟声拟态, 有通行译法."""
    stem = run.rstrip("ー")
    half = len(stem) // 2
    return len(stem) % 2 == 0 and stem[:half] == stem[half:]


def _is_common(run: str) -> bool:
    """类别表里的类别名与该词重合或相含 (マッサージ、ナンパ): 常用词."""
    return any(t == run or t in run or run in t for t in _genre_terms())


@lru_cache(maxsize=1)
def _common_roots() -> tuple[str, ...]:
    """常见片假名词根 (长的在前), 用来认出常见外来语的复合词."""
    roots: list[str] = json.loads(files("amane.data").joinpath("katakana_roots.json").read_bytes())
    return tuple(sorted(roots, key=len, reverse=True))


def is_common_katakana(word: str) -> bool:
    """(fork) 整个词就是常见外来语 (「アイドル」)."""
    return word in _common_roots()


def is_genre_word(word: str) -> bool:
    """(fork) 整个词就是类别表里的类别名或常见外来语 (「ギャル」「メイド」)."""
    return word in _genre_terms() or is_common_katakana(word)


def _has_common_root(run: str) -> bool:
    """含任一常见片假名词根: 常见外来语本身或其复合词."""
    return any(root in run for root in _common_roots())


def _source_mentions(run: str, source: str) -> int:
    """原文里这个词作为完整的词出现的次数 (前后紧挨片假名的不算, 免得「ヴェルクス」数进「ヴェルクスター」)."""
    return len(re.findall(rf"(?<![ァ-ヺー]){re.escape(run)}(?![ァ-ヺー])", source))


def is_proper_noun(run: str, source: str) -> bool:
    """残留段是不是可保留的专有名词, 条件见模块说明."""
    return (
        len(run) >= MIN_KEPT_LEN
        and _KATAKANA.search(run) is not None
        and not _is_reduplication(run)
        and _PREDICATE.search(run) is None
        and not _is_common(run)
        and not _has_common_root(run)
        and _quoted_in(run, source)
        and _source_mentions(run, source) >= MIN_SOURCE_MENTIONS
    )


def judge_residue(translated: str, source: str, names: Iterable[str]) -> ResidueJudgement:
    """判定译文里每个残留段是可保留的专有名词还是漏译. ``source`` 是翻译前的原文 (含人名, 未做占位符替换)."""
    runs = kana_residue(translated, tuple(names))
    if not runs:
        return ResidueJudgement()
    swamped = sum(len(r) for r in runs) >= _BODY_RATIO * max(len(translated), 1)
    kept: dict[str, None] = {}
    failed: dict[str, None] = {}
    for run in runs:
        if not swamped and is_proper_noun(run, source):
            kept[run] = None
        else:
            failed[run] = None
    return ResidueJudgement(tuple(kept), tuple(failed))
