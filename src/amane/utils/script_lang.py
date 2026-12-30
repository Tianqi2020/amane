"""名字 (演员 / 片商 / 系列 / 标签 / 导演等) 的文字与语言判断, 附判断依据.

词级文本没有句子可依, 规则只看字符证据, 再用来源站的语言做平局裁决; 判不了就标「汉字」, 不乱标:

1. 含假名 (平 / 片假名) → 日文; 混着拉丁字母时, 汉字假名不少于字母仍标日文, 字母占绝大多数标英文 / 罗马字, 其余标「混合」.
2. 纯拉丁字母 → 英文 / 罗马字.
3. 纯汉字 (中日都可能), 先看字形:
   - 日文独有的字: 日本新字体 (沢、桜、気 …, 中文没有这些写法)、和制汉字 (畑、峠、辻 …), 以及 Shift_JIS 有而 GB2312 与
     Big5 (含 HKSCS) 都没有的字 → 日文;
   - 简体独有的字: zhconv 认作简体, 且日文字符集 (cp932) 里没有 (泽、乐、张 …) → 简体中文. 穂、凛、国、学 这类
     日文也用的字都在 JIS 里, 不算证据;
   - 繁体独有的字: OpenCC 日本旧字体表里的旧字形 (澤、櫻、條、內 …), 或 zhconv 认作繁体且 JIS 里没有 → 繁体中文.
     愛、張 这类日文也用的繁体字不算证据.
   - 几种证据互相矛盾 → 汉字.
4. 字形没有证据时看来源的语言 (只用精确来源; 快照键的语言后缀优先, 其次站点: javbus / javdb 等中文版站点只对标签算中文,
   演员名等多是日文原样, 不算): 全是日文站 → 日文, 全是中文来源 → 中文 (简繁不明);
   两种都有或都不是 → 汉字. 旧字形只要有日文来源给出同样的写法就按日文处理 (日本人名常用旧字体).; 只有旧字形、又没有中文来源的判为汉字
"""

import re
from collections.abc import Collection
from dataclasses import dataclass
from enum import StrEnum

from . import zhconv
from ._jp_variant_data import TO_STANDARD
from .glyphs import _SHINJITAI_TO_SIMPLIFIED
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


# 和制汉字 (日本自造) 与只有日文用的写法.
_KOKUJI = frozenset("畑峠辻込匂搾躾枠凪鰯鱈鮪鰹榊笹栃樫鯖塀俣腺枡畠麿鴨瀧濱﨑髙")

# 旧字形 (澤、櫻、條 …): 日本新字体对应的旧写法, 取自 OpenCC (见 ``_jp_variant_data``). 日本人名偶尔仍用.
_KYUJITAI = frozenset(TO_STANDARD)

# 站点语言 (快照键 ``site`` 或 ``site:lang``). 只收能确定语言的站; 同一站多语言的 (如 javlibrary) 不收.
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
        "sod_select",
        "sougouwiki",
        "waap",
    ]
)
# 这些站按中文版抓取: 标签是中文, 但演员名、片商、系列等多是日文原样, 所以只对标签算中文站.
_ZH_TAG_SITES = frozenset(["airav", "avsox", "fc2club", "iqqtv", "javbus", "javdb"])
_ZH_ANY_SITES = frozenset(["translation", "llm"])
_ZH_LANGS = frozenset(["zh_cn", "zh_tw"])


def _is_simplified(ch: str) -> bool:
    return zhconv.convert(ch, "zh-tw") != ch


def _in_jis(ch: str) -> bool:
    """日文字符集 (cp932: JIS X 0208 加 NEC / IBM 扩展) 里有这个字: 日文名里可能出现, 不能凭它判成简体 / 繁体.

    开、关、养、圣、宁 这些日文不用的简体字 cp932 编不出, 仍算简体证据.
    """
    try:
        ch.encode("cp932")
    except UnicodeEncodeError:
        return False
    return True


def _japan_only(ch: str) -> bool:
    """日文字符集 (Shift_JIS) 有、国标 (GB2312)、大五码 (Big5) 和港台扩展 (Big5-HKSCS) 都没有的字: 只有日文用."""
    for codec in ("gb2312", "big5", "big5hkscs"):
        try:
            ch.encode(codec)
        except UnicodeEncodeError:
            continue
        return False
    try:
        ch.encode("shift_jis")
    except UnicodeEncodeError:
        return False
    return True


def _han_evidence(text: str) -> tuple[str, str, str]:
    """(日文独有字, 简体独有字, 繁体独有字), 各去重保序成字符串.

    - 简体独有: zhconv 认作简体字, **且** 日文字符集 (cp932) 里没有. 日文新字体里与简体同形的字 (国、学、穂、凛 …)
      都在 JIS 里, 不算证据.
    - 繁体独有: 旧字形 (OpenCC 对照表里的旧字体), 或 zhconv 认作繁体字且 JIS 里没有.
    - 日文独有: 新字体 (中文没有这个写法)、和制汉字, 或 Shift_JIS 有而 GB2312 / Big5 (含 HKSCS) 都没有的字.
    """
    ja: dict[str, None] = {}
    hans: dict[str, None] = {}
    hant: dict[str, None] = {}
    for ch in text:
        if not HAN.match(ch):
            continue
        simplified = zhconv.convert(ch, "zh-cn")
        if (
            ch in _KOKUJI
            or (ch in _SHINJITAI_TO_SIMPLIFIED and simplified == ch and not _is_simplified(ch))
            or _japan_only(ch)
        ):
            ja[ch] = None
        elif simplified != ch and (ch in _KYUJITAI or not _in_jis(ch)):
            hant[ch] = None
        elif _is_simplified(ch) and not _in_jis(ch):
            hans[ch] = None
    return "".join(ja), "".join(hans), "".join(hant)


def _site_langs(sites: Collection[str], kind: str | None) -> tuple[bool, bool]:
    """(含日文来源, 含中文来源). 快照键带语言后缀 (``r18dev:jp`` / ``r18dev:zh_cn``) 时只看后缀; 没有后缀按站点和字段种类 (``kind``)."""
    ja = zh = False
    for key in sites:
        site, _, lang = key.partition(":")
        if lang:
            ja = ja or lang == "jp"
            # r18dev:zh_cn 等给的演员名、片商名其实是日文原文, 只有标签的中文后缀才是真翻译.
            zh = zh or (lang in _ZH_LANGS and kind == "tag")
        elif site in _JA_SITES:
            ja = True
        elif site in _ZH_ANY_SITES or (kind == "tag" and site in _ZH_TAG_SITES):
            zh = True
    return ja, zh


def _classify_han(text: str, sites: Collection[str], kind: str | None) -> ScriptGuess:
    ja, hans, hant = _han_evidence(text)
    found = [
        (NameScript.JA, ja, "日文独有字形"),
        (NameScript.ZH_HANS, hans, "简体独有字形"),
        (NameScript.ZH_HANT, hant, "繁体独有字形"),
    ]
    present = [item for item in found if item[1]]
    has_ja_site, has_zh_site = _site_langs(sites, kind)
    if ja and hant and not hans and has_ja_site and all(ch in _KYUJITAI for ch in hant):
        return ScriptGuess(NameScript.JA, f"新字体 {ja} 与旧字形 {hant} 并用, 日文来源给出同样的写法, 按日本人名算")
    if len(present) > 1:
        detail = "、".join(f"{label} {chars}" for _, chars, label in present)
        return ScriptGuess(NameScript.HAN, f"字形证据互相矛盾 ({detail}), 判不了")
    if present:
        script, chars, label = present[0]
        if script is NameScript.ZH_HANT and has_ja_site:
            return ScriptGuess(NameScript.JA, f"含旧字形 {chars}, 但日文来源也给出同样的写法, 按日本人名旧字体算")
        if script is NameScript.ZH_HANT and not has_zh_site and all(ch in _KYUJITAI for ch in chars):
            return ScriptGuess(NameScript.HAN, f"含旧字形 {chars}, 日本人名也用, 来源站没有语言倾向, 判不了")
        return ScriptGuess(script, f"含{label} {chars}")
    if has_ja_site and not has_zh_site:
        return ScriptGuess(NameScript.JA, "字形中日通用, 只来自日文站")
    if has_zh_site and not has_ja_site:
        return ScriptGuess(NameScript.ZH, "字形中日通用, 只来自中文站 (含翻译结果), 简繁不明")
    return ScriptGuess(
        NameScript.HAN, "字形中日通用, 来源站也没有语言倾向" if sites else "字形中日通用, 没有来源可参考"
    )


def guess_name_script(text: str, sites: Collection[str] = (), kind: str | None = None) -> ScriptGuess:
    """判断名字的文字 / 语言; ``sites`` 是给出这个写法的快照键 (精确来源, 可带 ``:lang`` 后缀), ``kind`` 是字段种类 (如 ``tag``), 只在字形判不了时用."""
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
    return _classify_han(name, sites, kind)
