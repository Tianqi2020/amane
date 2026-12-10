"""名字 (演员 / 片商 / 系列 / 标签 / 导演等) 的文字与语言判断, 附判断依据.

词级文本没有句子可依, 规则只看字符证据, 再用来源站的语言做平局裁决; 判不了就标「汉字」, 不乱标:

1. 含假名 (平 / 片假名) → 日文; 混着拉丁字母时, 汉字假名不少于字母仍标日文, 字母占绝大多数标英文 / 罗马字, 其余标「混合」.
2. 纯拉丁字母 → 英文 / 罗马字.
3. 纯汉字 (中日都可能), 先看字形:
   - 日文独有的字: 日本新字体 (沢、桜、気 …, 中文没有这些写法) 与和制汉字 (畑、峠、辻 …) → 日文;
   - 简体独有的字 (泽、乐、张 …, 日文不用) → 简体中文. 条、内、国、学 这类简体与日本新字体同形的字不算证据;
   - 繁体独有的字: 日本已改用新字体的旧字形 (澤、櫻、條、內、國 …) → 繁体中文. 愛、張 这类日文也用的繁体字不算证据.
   - 几种证据互相矛盾 → 汉字.
4. 字形没有证据时看来源站的语言 (只用精确来源): 全是日文站 → 日文, 全是中文站 (含翻译结果、大模型) → 中文 (简繁不明);
   两种都有或都不是 → 汉字. 旧字形遇到只有日文站给出时按日文处理 (日本人名常用旧字体).
"""

import re
from collections.abc import Collection
from dataclasses import dataclass
from enum import StrEnum

from . import zhconv
from .glyphs import _SHINJITAI_TO_SIMPLIFIED, _SHINJITAI_TO_TRADITIONAL
from .language import HAN, KANA

_LATIN = re.compile(r"[A-Za-zÀ-ɏＡ-Ｚａ-ｚ]")
_LETTER = re.compile(r"[^\W\d_]")


class NameScript(StrEnum):
    JA = "ja"
    """日文."""
    ZH_HANS = "zh_hans"
    """简体中文."""
    ZH_HANT = "zh_hant"
    """繁体中文."""
    ZH = "zh"
    """中文, 简繁不明 (来源是中文站, 字形没有简繁证据)."""
    EN = "en"
    """纯拉丁字母: 英文或罗马字."""
    HAN = "han"
    """纯汉字, 中日都可能, 判不了."""
    MIXED = "mixed"
    """几种文字混合, 没有主要的."""
    OTHER = "other"
    """没有文字 (数字、符号) 或其他文字 (西里尔、韩文等)."""


@dataclass(frozen=True)
class ScriptGuess:
    script: NameScript
    basis: str
    """判断依据 (中文说明), 供界面悬停显示."""


# 日本新字体与简体同形的常用字 (如 国、学): 日文名里常见, 不能当简体证据; 它们的繁体 (國、學) 日文已不用, 是繁体证据.
_SHARED_SIMPLIFIED = frozenset("万与乱争予余来体写党当点医区号声台断国学会数条内双灯画称参弥礼欧担虫触辞随恋湾蛮浅残践")

# 和制汉字 (日本自造) 与只有日文用的写法.
_KOKUJI = frozenset("畑峠辻込匂搾躾枠凪鰯鱈鮪鰹榊笹栃樫鯖塀俣腺枡畠麿鴨瀧濱﨑髙")

# 旧字形: 日本新字体对应的繁体 (澤 → 沢). 日本人名偶尔仍用.
_KYUJITAI = frozenset(ch for ch in _SHINJITAI_TO_TRADITIONAL.values() if zhconv.convert(ch, "zh-cn") != ch)

# 站点语言 (快照键 ``site`` 或 ``site:lang`` 里的站点名). 只收能确定语言的站; 同一站多语言的 (如 javlibrary) 不收.
_JA_SITES = frozenset(
    [
        "10musume",
        "1pondo",
        "aurora",
        "avbase",
        "c0930",
        "caribbeancom",
        "dahlia",
        "deeps",
        "dmm",
        "faleno",
        "fc2",
        "getchu",
        "gfriends",
        "giga",
        "gloryquest",
        "h0930",
        "h4610",
        "heyzo",
        "jav321",
        "kin8",
        "local_nfo",
        "mgstage",
        "minnano",
        "mousouzoku",
        "muramura",
        "nagae",
        "official",
        "pacopacomama",
        "prestige",
        "sougouwiki",
        "waap",
    ]
)
_ZH_SITES = frozenset(["airav", "avsox", "fc2club", "iqqtv", "javbus", "javdb", "wikipedia", "translation", "llm"])


def _is_simplified(ch: str) -> bool:
    return zhconv.convert(ch, "zh-tw") != ch


def _han_evidence(text: str) -> tuple[str, str, str]:
    """(日文独有字, 简体独有字, 繁体独有字), 各去重保序成字符串."""
    ja: dict[str, None] = {}
    hans: dict[str, None] = {}
    hant: dict[str, None] = {}
    for ch in text:
        if not HAN.match(ch):
            continue
        simplified = zhconv.convert(ch, "zh-cn")
        if ch in _KOKUJI or (ch in _SHINJITAI_TO_SIMPLIFIED and simplified == ch and not _is_simplified(ch)):
            ja[ch] = None
        elif _is_simplified(ch) and ch not in _SHARED_SIMPLIFIED:
            hans[ch] = None
        elif simplified != ch and (ch in _KYUJITAI or simplified in _SHARED_SIMPLIFIED):
            hant[ch] = None
    return "".join(ja), "".join(hans), "".join(hant)


def _site_langs(sites: Collection[str]) -> tuple[bool, bool]:
    """(含日文站, 含中文站)."""
    names = {site.split(":", 1)[0] for site in sites}
    return bool(names & _JA_SITES), bool(names & _ZH_SITES)


def _classify_han(text: str, sites: Collection[str]) -> ScriptGuess:
    ja, hans, hant = _han_evidence(text)
    found = [
        (NameScript.JA, ja, "日文独有字形"),
        (NameScript.ZH_HANS, hans, "简体独有字形"),
        (NameScript.ZH_HANT, hant, "繁体独有字形"),
    ]
    present = [item for item in found if item[1]]
    if len(present) > 1:
        detail = "、".join(f"{label} {chars}" for _, chars, label in present)
        return ScriptGuess(NameScript.HAN, f"字形证据互相矛盾 ({detail}), 判不了")
    has_ja_site, has_zh_site = _site_langs(sites)
    if present:
        script, chars, label = present[0]
        if script is NameScript.ZH_HANT and has_ja_site and not has_zh_site:
            return ScriptGuess(NameScript.JA, f"含旧字形 {chars}, 但只来自日文站, 按日本人名旧字体算")
        return ScriptGuess(script, f"含{label} {chars}")
    if has_ja_site and not has_zh_site:
        return ScriptGuess(NameScript.JA, "字形中日通用, 只来自日文站")
    if has_zh_site and not has_ja_site:
        return ScriptGuess(NameScript.ZH, "字形中日通用, 只来自中文站 (含翻译结果), 简繁不明")
    return ScriptGuess(
        NameScript.HAN, "字形中日通用, 来源站也没有语言倾向" if sites else "字形中日通用, 没有来源可参考"
    )


def guess_name_script(text: str, sites: Collection[str] = ()) -> ScriptGuess:
    """判断名字的文字 / 语言; ``sites`` 是给出这个写法的站点 (精确来源), 只在字形判不了时用."""
    name = text.strip()
    kana = len(KANA.findall(name))
    han = len(HAN.findall(name))
    latin = len(_LATIN.findall(name))
    if kana + han + latin == 0:
        other = bool(_LETTER.search(name))
        return ScriptGuess(NameScript.OTHER, "不是汉字、假名或拉丁字母的文字" if other else "没有文字 (数字或符号)")
    cjk = kana + han
    if cjk == 0:
        return ScriptGuess(NameScript.EN, "纯拉丁字母 (英文或罗马字)")
    if latin and not (kana and cjk >= latin) and cjk <= 2 * latin:
        if latin > 2 * cjk:
            return ScriptGuess(NameScript.EN, "以拉丁字母为主")
        return ScriptGuess(NameScript.MIXED, f"汉字假名 {cjk} 个与拉丁字母 {latin} 个混合")
    if kana:
        return ScriptGuess(NameScript.JA, "含假名")
    return _classify_han(name, sites)
