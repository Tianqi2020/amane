"""译文里残留的日文假名: 区分「合法保留的专有名词」与「漏译」.

简介要求全是中文, 但节目名、作品里的自造词、宣传用的假名词没有通行译名, 模型要么留着不译, 要么乱译 (音译成无意义的汉字串).
译不好就保留原样; 整句漏译则不是保留. 判定只看译文与原文的文字形态, 不含任何词表或番号, 口径如下:

- 残留段 = 译文去掉本片人名 (含人名里的假名段) 与汉字名后的假名注音之后, 连续 3 个以上的假名 (只由长音符组成的分隔线不算).
- 漏译 (``failed``): 残留段不是原文里某个完整假名段的原样复制 (模型编造或只译了一半); 含平假名的残留段带谓语 / 助动词词尾
  (「…あります」「…でした」) 或长达 8 字以上 (成句了); 或残留假名占译文的三成以上 (主体没译).
- 合法保留 (``kept``): 其余的残留段 — 片假名造词 (「イラマリオネット」), 短的平假名名号 (「ふあんが」), 带括号的节目名.
  拿不准的倾向保留原文.

纯函数, 不依赖数据库; 重译、记录与持久化由 ``handlers/scrape.py`` 与 ``llm/cache.py`` 承担.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from .term_guard import compiled_term

__all__ = ["KEPT_NOTE_PREFIX", "MIN_KEPT_LEN", "ResidueJudgement", "judge_residue", "kana_residue"]

KEPT_NOTE_PREFIX = "kept_original:"
"""写进字段取值留痕 (``field_notes``) 的前缀: 后接一个合法保留的原文词. 核对工具据此不把它算成漏译."""

MIN_KEPT_LEN = 3
"""残留段的最短长度 (假名数)."""

_KANA_CLASS = "ぁ-ゟァ-ヺー"
_RESIDUE = re.compile(rf"[{_KANA_CLASS}]{{{MIN_KEPT_LEN},}}")
_RUN = re.compile(rf"[{_KANA_CLASS}]+")
_HIRAGANA = re.compile("[ぁ-ゟ]")
_READING = re.compile(r"(?<=[㐀-鿿々])[（(][ぁ-ゟー・ ]{2,16}[）)]")
"""汉字名后括号里的纯平假名读音: 名字的注音, 不是漏译."""

_PREDICATE = re.compile(
    r"ます|ました|ません|です|でした|ください|ている|ていた|たい|ない|ある|いる|する|した|して|される|れる|から|けど|ので|のに|って|という"
)
"""谓语 / 助动词词尾: 含平假名的残留段带这些, 说明是一句话而不是名号."""

_SENTENCE_MIN_LEN = 8
"""含平假名的残留段长到这个字数 (含) 起视为成句."""

_MAX_BODY_RATIO = 0.3
"""残留假名占译文的比例达到这个值, 视为主体没译 (整段保留的都算漏译)."""


@dataclass(frozen=True)
class ResidueJudgement:
    """``judge_residue`` 的结果: ``kept`` 是合法保留的原文词, ``failed`` 是漏译的残留段 (均按译文出现顺序, 去重)."""

    kept: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()


def kana_residue(text: str, names: Iterable[str]) -> list[str]:
    """译文去掉这部片的人名 (``names``, 长名优先) 与汉字名后的假名注音后残留的连续假名段.

    只由长音符「ー」组成的不算 (分隔线「ーーーー」).
    """
    names = sorted({n for n in names if n}, key=len, reverse=True)
    for name in names:
        text = compiled_term(name).sub("", text)
    # 译文里人名的写法与原名不完全一样 (姓用了另一种写法), 假名部分 (「みれい」) 仍是名字, 不是漏译.
    for run in sorted({r for n in names for r in _RUN.findall(n) if len(r) >= MIN_KEPT_LEN}, key=len, reverse=True):
        text = text.replace(run, "")
    text = _READING.sub("", text)
    return [run for run in _RESIDUE.findall(text) if run.strip("ー")]


def _is_sentence(run: str) -> bool:
    """含平假名的残留段是不是一句话: 带谓语词尾, 或长到成句. 纯片假名段不算 (片假名造词可以很长)."""
    if _HIRAGANA.search(run) is None:
        return False
    return len(run) >= _SENTENCE_MIN_LEN or _PREDICATE.search(run) is not None


def _core(run: str) -> str:
    """残留段两端夹着的单个平假名 (「…のカラダ」的「の」) 是助词, 不属于片假名造词本身: 剩下的片假名够长时去掉."""
    core = re.sub(r"^[\u3041-\u309f](?=[\u30a1-\u30fa])|(?<=[\u30a1-\u30fa])[\u3041-\u309f]$", "", run)
    return core if len(core) >= MIN_KEPT_LEN else run


def judge_residue(translated: str, source: str, names: Iterable[str]) -> ResidueJudgement:
    """判定译文里每个残留段是合法保留还是漏译. ``source`` 是翻译前的原文 (含人名, 未做占位符替换)."""
    names = tuple(names)
    runs = kana_residue(translated, names)
    if not runs:
        return ResidueJudgement()
    source_runs = set(_RUN.findall(source))
    swamped = sum(len(r) for r in runs) >= _MAX_BODY_RATIO * max(len(translated), 1)
    kept: dict[str, None] = {}
    failed: dict[str, None] = {}
    for run in runs:
        if swamped or run not in source_runs or _is_sentence(run):
            failed[run] = None
        else:
            kept[_core(run)] = None
    return ResidueJudgement(tuple(kept), tuple(failed))
