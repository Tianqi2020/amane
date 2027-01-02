"""还原来源站打码 (和谐) 的字词. 纯函数, 不联网、不碰库.

每一处打码 (连续的 ●○〇◯×* 等) 依次判定, 前一步定了就不往下走:

1. 同一部片其他来源在同一位置的明文, 必须「通配一致」: 等长, 未打码的字逐字相同. 片商改写过的标题
   (凌辱→陥落) 因此不会被拿来填. 来源之间写法不一进审核. 旧 NFO (MDCx) 的完整写法是它按字典补的
   (曾把「強●魔」补成「強制魔」), 不当来源.
2. 词表里只有一个词能填进这个位置. 词表补字只认 r18dev 全库标题里真出现过的打码样式 (「妖●」从没出现过,
   「妖●な人妻」不拿妖精来填); 没出现过的进审核.
3. 几个词都能填时按 (盖住打码两侧紧邻汉字或字母的个数, 露出字数) 取最高: 「輪●された」是輪姦而不是犯され.
   露出的字要不少于打码字.
   × 与 * 多半是分隔符或品牌名, 只认落在词中间的; 两侧都是片假名时不补汉字 (左邻是 ヲ ハ 等假名助词的除外);
   词不跨原值里的空白; 英文缩写 (JK) 紧挨别的字母时不填 (「F●CK」). ● 一类与 × * 紧挨着时分成两段各自判 (「凌●×絶頂」).
   长的片商伏字词、以及全是汉字的长词 (「人●売●」= 人身売買) 可以分在两段打码里; 后者跨段时不自动填.
4. 「強●」两候选按右侧上下文分強姦 / 強制, 其余进审核.
5. 仍有几个候选时, 看同一部片别的字段与各来源的原始文本 (标题、简介、系列、标签的原文) 里有没有同一处上下文的未打码写法
   (打码两侧各取几个字原样对上、中间正好是一个候选), 有就按它填 (``UnmaskMethod.EVIDENCE``, 记来源). 旧 NFO 不当证据.
6. 再定不了的, 由调用方问大模型 (``aggregate/unmask_llm.py``, ``UnmaskMethod.LLM``): 给各候选打分, 按把握度定填哪个或进待审.
   几个整词都能填的处全库同一个判定 (``aggregate/unmask_word.py``): 全库人工判定先套, 再按候选整词问一次大模型.
   只有一个候选、但全库标题里没见过这样打码的也问.

词表里没有能填的词、也没有来源的打码见 ``_unrecognized``: 多数保留, 站点打码 (●) 里判不出是什么的进审核.

「中学生」「JK」「ロリ」等词 (词表 ``minor``) 是片商的营销话术: 日本影片的出演者都是成年人 (用户 12-18), 与别的词一样按依据还原,
不再有任何特殊对待 (设置 ``unmask.minor_words`` 已弃用、恒为开).

取值来自旧 NFO 时, MDCx 补过的位置 (别的来源在那里打码) 先重新打码再走上面的判定, 定不了的沿用 NFO 的字.

(fork) 防填错 (``unmask_guards``): 项目符号、地名、型号、叠字、只露一个假名的, 词表不自动填 (只露一个假名的交大模型判);
来源写明原文与同片证据不受限. 兜底来源只有整条与打码原文逐字对齐时才拿来对照 (``_whole_witnesses``).

人工判定 (第二层 ``unmask_decisions``) 按 (字段, 原文 sha256, 起点, 打码字) 对上这一处时优先于以上各步:
填人工选的字 (``UnmaskMethod.MANUAL``) 或保留打码 (``UnmaskStatus.KEPT``). 原文变了 (哈希对不上) 的判定不套用.

词表 ``data/unmask_lexicon.json`` 按 r18dev 全库标题统计定 (全库几乎没有明文、大量以打码出现的词), 不按某个片库.
"""

from __future__ import annotations

import difflib
import hashlib
import re
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from enum import StrEnum
from functools import lru_cache
from importlib.resources import files

from pydantic import BaseModel, Field

from ..enums import MetadataField, SiteName, UnmaskDecisionAction
from ..utils.language import has_kana, looks_chinese_not_japanese
from ..utils.text import strip_promo_boilerplate
from . import unmask_guards as guards
from .models import AggregatedMetadata
from .reconcile import base_site
from .rescue import is_rescue_snapshot
from .stale import is_identity_marked

MASK_CHARS = frozenset("●○〇◯×*■□◎")
# 多半是分隔符或品牌名的一部分 (「人妻×ギャル」「kawaii*」): 只认落在词中间的.
_SEPARATOR_MASKS = frozenset("×*")
UNMASK_FIELDS: tuple[MetadataField, ...] = (MetadataField.TITLE, MetadataField.SERIES, MetadataField.PLOT)

_WORD_CHAR = re.compile(r"[぀-ヿ一-鿿々A-Za-z]")
_KANJI = re.compile(r"[一-鿿々]")
_HAN = re.compile(r"[一-鿿]")
# 填进去的字全是片假名 / 拉丁字母时, 与相邻汉字之间是文字种类的边界 (「ロ●娘」的 リ 与 娘).
_KANA_OR_LATIN_FILL = re.compile(r"[ァ-ヺーA-Za-z]+")
_KATAKANA = re.compile(r"[ァ-ヺー]")
_LATIN = re.compile(r"[A-Za-z]")
# 夹在片假名之间也可以接汉字的假名助词 (「女ハ男ヲ目デ●ス」= 犯ス).
_KATAKANA_PARTICLES = frozenset("ヲハガニデノトモヘヤ")
# 打码处前后各取几个字给审核页看.
_CONTEXT_CHARS = 8
# 两份文本整体相似度低于此值不对齐 (多半是另一种语言或改写过的文案).
_MIN_ALIGN_RATIO = 0.6
# 一方只是另一方的一段 (片商官网常只给主标题) 时: 较短一方有这么多字对得上也算对齐; 太短的不算.
_MIN_PART_RATIO = 0.8
_MIN_PART_CHARS = 8
# 打码处两侧最近的相同片段之间最多隔几个字; 隔得太远说明中间整段不同, 不算同一位置.
_MAX_ANCHOR_GAP = 12

_STORE_SITES = frozenset({SiteName.DMM, SiteName.R18DEV, SiteName.MGSTAGE})
_MAKER_SITES = frozenset(
    {
        SiteName.OFFICIAL,
        SiteName.PRESTIGE,
        SiteName.FALENO,
        SiteName.DAHLIA,
        SiteName.DEEPS,
        SiteName.GLORYQUEST,
        SiteName.MOUSOUZOKU,
        SiteName.NAGAE,
        SiteName.WAAP,
        SiteName.AURORA,
        SiteName.SOD_SELECT,
        SiteName.GIGA,
    }
)
STORE_SITES = _STORE_SITES  # (fork) 公开, 变性/伪娘标记的官方署名口径共用
MAKER_SITES = _MAKER_SITES  # (fork)
_NOT_A_SOURCE = frozenset({SiteName.LOCAL_NFO})
# 词表补字的打码样式在 r18dev 全库标题里至少出现几部才自动填 (见 ``count_attested``).
MIN_ATTESTED = 3


class LexiconClass(StrEnum):
    SITE = "site"
    """站点审查打码的词 (痴漢、レイプ…)."""
    MAKER = "maker"
    """片商自己的伏字 (チ○ポ、マ○コ), 片商官网同样打码."""


class UnmaskMethod(StrEnum):
    SOURCE = "source"
    """其他来源在同一位置的明文."""
    LEXICON = "lexicon"
    """词表里只有一个词能填."""
    CONTEXT = "context"
    """几个词能填, 按盖住的紧邻汉字与露出字数选出一个."""
    RULE = "rule"
    """「強●」按右侧上下文定."""
    EVIDENCE = "evidence"
    """同一部片别的字段 / 来源的原始文本里有同一处上下文的未打码写法."""
    LLM = "llm"
    """几个候选都能填、也没有证据: 大模型在候选里选的 (记把握度与理由, 审核页可改判)."""
    MANUAL = "manual"
    """人工审定 (第二层 ``unmask_decisions``)."""


REFERENCE_METHODS = frozenset({UnmaskMethod.LEXICON, UnmaskMethod.CONTEXT, UnmaskMethod.RULE, UnmaskMethod.EVIDENCE})
"""词表唯一 / 上下文 / 规则 / 同片证据选出字的依据: 新的判定只作参考交大模型判 (用户 12-30, Q406, 清单 A-32), 库里以前直接填的当「待模型复核」;
来源明文 (``SOURCE``) 照旧直接填."""


class UnmaskStatus(StrEnum):
    APPLIED = "applied"
    REVIEW = "review"
    """候选不止一个, 或按设置留给人定; 原文不动."""
    KEPT = "kept"
    """按设置不还原 (片商伏字); 原文不动."""
    LEGACY = "legacy"
    """旧 NFO 补过的字, 别的来源同一位置打码, 来源与词表都定不了; 沿用旧 NFO 的写法."""


class SourceGrade(StrEnum):
    MAKER = "maker"
    """片商官网."""
    ARCHIVE = "archive"
    """两个以上收录站一致."""
    ARCHIVE_SINGLE = "archive_single"
    """只有一个收录站."""
    STORE = "store"
    """DMM 的另一个版本或 MGS."""


DecisionAction = UnmaskDecisionAction


@dataclass(frozen=True)
class SpanDecision:
    """一处打码 (或一个类别) 的当前人工判定."""

    action: DecisionAction
    fill: str | None = None


SpanKey = tuple[int, str]
"""(起点下标, 打码字) — 同一份原文里定位一处打码."""

FieldDecisions = Mapping[SpanKey, SpanDecision]
"""一个字段的人工判定: 只含针对当前这份原文 (哈希对上) 的."""

Decisions = Mapping[tuple[MetadataField, str], FieldDecisions]
"""(字段, 原文 sha256) → 那份原文上的人工判定."""


def original_sha256(text: str) -> str:
    """原文的 sha256 (十六进制 64 位), 人工判定据此认定针对的是同一份原文."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class UnmaskOptions(BaseModel):
    lexicon_auto: bool = True
    """没有来源明文时, 词表与规则定下的直接填; 关闭则这些也进审核."""
    maker_masks: bool = True
    """还原片商自己的伏字."""
    minor_words: bool = True
    """(用户 12-18: 日本影片的演员都是成年人, 「JK」「ロリ」等是营销话术, 与别的词同样还原) 设置层 ``unmask.minor_words`` 已恒为开;
    这里只留给单元测试构造「还原不了」的打码."""


class UnmaskSpan(BaseModel):
    """一处打码的判定. ``start`` / ``end`` 是原值里的字符下标 (打码字之间夹着空白时只覆盖打码字本身)."""

    start: int
    end: int
    masked: str
    context: str
    status: UnmaskStatus
    fill: str | None = None
    """填进打码位的字 (只在已还原时有)."""
    method: UnmaskMethod | None = None
    word: str | None = None
    word_class: LexiconClass | None = None
    grade: SourceGrade | None = None
    sources: dict[str, str] = Field(default_factory=dict)
    """来源 → 它在这个位置的写法."""
    options: list[str] = Field(default_factory=list)
    """审核时的候选写法 (只是填进打码位的字)."""
    suggestion: str | None = None
    """未还原时建议的写法 (审核页预选, 或按设置保留的片商伏字)."""
    seen: int | None = None
    """按词表补字时, 这个打码样式在 r18dev 全库标题里出现的部数."""
    confidence: float | None = None
    """大模型裁决时的把握度."""
    scores: dict[str, float] = Field(default_factory=dict)
    """(fork) 大模型给各候选打的把握度 (候选 → 分), 填上或进待审都记; 没打分的候选不在里面. 旧记录为空."""
    reason: str = ""
    words: list[str] = Field(default_factory=list)
    """(fork) 候选写法各自补成的整词 (与 ``options`` 一一对应, 只在词表定不下而待审时有): 全库同一打码的键, 见 ``unmask_word.word_key``."""
    model_reason: str = ""
    """(fork) 大模型打分时说的理由 (``reason`` 是规则的待审理由, 判定要用, 不能被它盖掉)."""
    by_word: bool = False
    """(fork) 这一处按全库同一打码的判定 (人工或大模型) 定的, 不是这部片单独定的."""
    evidence_text: str = Field(default="", exclude_if=lambda value: not value)
    """(fork) 同片证据选出字时, 别处未打码写法所在的原文片段 (给大模型当依据看, 见 ``unmask_llm``); 空 = 不是证据判定或记录早于此字段."""
    asked_context: str = Field(default="", exclude_if=lambda value: not value)
    """(fork) 问大模型时实际发出的这一处的原文 (整句, 打码原样保留; 见 ``unmask_llm._context``). 空 = 没问过或记录早于此字段;
    空时不写进记录, 旧记录与同样的新结果仍能判为相同."""
    model: str = Field(default="", exclude_if=lambda value: not value)
    """(fork) 给这一处打分的大模型型号 (实际作答的; 读不到具体型号时是请求时的型号名). 空 = 没问过或记录早于此字段;
    空时不写进记录."""
    model_unanswered: bool = Field(default=False, exclude_if=lambda value: not value)
    """(fork) 主用模型对这一处没作答, 而它涉及词表 ``minor`` 类: 没交备用型号, 留在审核里待用户定 (用户 12-31, 审核页可单独筛出).
    假时不写进记录."""


def shown_scores(span: UnmaskSpan) -> dict[str, float | None]:
    """(fork) 给人看的各候选分数 (没打分的为 None); 模型没判过这一处时为空. 旧记录只有填上的那个字有分."""
    known = span.scores
    if not known and span.method is UnmaskMethod.LLM and span.fill is not None and span.confidence is not None:
        known = {span.fill: span.confidence}
    return {option: known.get(option) for option in span.options} if known else {}


class FieldUnmask(BaseModel):
    field: MetadataField
    original: str
    restored: str
    spans: list[UnmaskSpan]
    lexicon_version: str = ""
    """判定时用的词表版本 (``Lexicon.version``): 词表改了据此找出要重算的记录."""

    @property
    def pending(self) -> int:
        return sum(1 for span in self.spans if span.status is UnmaskStatus.REVIEW)


@dataclass(frozen=True)
class Lexicon:
    words: tuple[tuple[str, LexiconClass], ...]
    goukan_right: tuple[str, ...]
    """「強●」右侧以这些开头 (或在句末) → 強姦."""
    kyousei_right: tuple[str, ...]
    """「強●」右侧以这些开头 → 強制."""
    suggestions: tuple[str, ...]
    """审核时优先建议的词 (2018 年起片商同样打码、统计上多半是它的写法)."""
    kyousei_left: tuple[str, ...] = ()
    """「強●」左侧以这些结尾、右侧只是标点或句末时不按強姦定 (「アクメ強●!」)."""
    minor: frozenset[str] = frozenset()
    """涉及未成年的词: 不论依据都不自动填 (除非设置放开)."""
    attested: Mapping[str, int] = dataclass_field(default_factory=dict)
    """打码样式 (词里打码的字写成 ●) → r18dev 全库标题里出现的部数. 由 ``scripts/unmask_attest.py`` 生成."""
    censored_genres: tuple[tuple[str, ...], ...] = ()
    """来源站整词删掉的敏感类别 (JavLibrary 类别代码), 每组是同一回事的几个代码: 见 ``aggregate/unmask_tags.py``."""
    version: str = ""
    """词表文件内容的摘要."""
    fallback: Mapping[str, str] = dataclass_field(default_factory=dict)
    """(Q596) 备选词 → 词里被打码的那个字 (只有盖住的正是这个字才给候选, 「調教●」不因「教師」给出「師」): 只给原本没有任何候选、停在待审的处当候选交大模型判 (``_fallback_span``), 不参与别处的判定.
    依据 (来源站都有这些词的明文): 「教師」同片片名「女教師in…」对简介「美人●師」;
    「淫汁」「剛毛」「陰毛」是别的片的官方标题、简介里的明文 (「●汁」「●毛少女」)."""


class _LexiconFile(BaseModel):
    site: list[str]
    maker: list[str]
    kyou_goukan_right: list[str]
    kyou_kyousei_right: list[str]
    kyou_kyousei_left: list[str] = Field(default_factory=list)
    review_suggestions: list[str]
    minor: list[str] = Field(default_factory=list)
    censored_genres: list[list[str]] = Field(default_factory=list)
    attested: dict[str, int] = Field(default_factory=dict)
    fallback: dict[str, str] = Field(default_factory=dict)


LEXICON_FILE = "unmask_lexicon.json"


@lru_cache(maxsize=1)
def load_lexicon() -> Lexicon:
    data = files("amane.data").joinpath(LEXICON_FILE).read_bytes()
    raw = _LexiconFile.model_validate_json(data)
    words = tuple((w, LexiconClass.SITE) for w in raw.site) + tuple((w, LexiconClass.MAKER) for w in raw.maker)
    return Lexicon(
        words=words,
        goukan_right=tuple(raw.kyou_goukan_right),
        kyousei_right=tuple(raw.kyou_kyousei_right),
        kyousei_left=tuple(raw.kyou_kyousei_left),
        suggestions=tuple(raw.review_suggestions),
        minor=frozenset(raw.minor),
        attested=dict(raw.attested),
        censored_genres=tuple(tuple(group) for group in raw.censored_genres),
        fallback=dict(raw.fallback),
        version=hashlib.sha256(data).hexdigest()[:12],
    )


def masked_form(word: str, start: int, end: int) -> str:
    """词里 ``[start, end)`` 打了码的样式, 打码字统一写成 ●."""
    return word[:start] + "●" * (end - start) + word[end:]


def lexicon_forms(lexicon: Lexicon) -> dict[str, set[str]]:
    """词表里每个词可能的打码样式 (词内连续一段打码、露出的字不少于打码字, 与候选条件一致) → 词."""
    forms: dict[str, set[str]] = {}
    for word, _ in lexicon.words:
        n = len(word)
        for i in range(n):
            for j in range(i + 1, n + 1):
                if n - (j - i) >= j - i:
                    forms.setdefault(masked_form(word, i, j), set()).add(word)
    return forms


def count_attested(titles: Iterable[str], lexicon: Lexicon) -> dict[str, int]:
    """数词表各打码样式在这些标题里出现的部数 (一部只数一次). 维护词表时用 r18dev 全库标题跑."""
    forms = lexicon_forms(lexicon)
    longest = max((len(word) for word, _ in lexicon.words), default=0)
    counts: dict[str, int] = {}
    for title in titles:
        compact = _compact(title)
        runs = mask_runs(compact.text)
        if not runs:
            continue
        norm = "".join("●" if ch in MASK_CHARS else ch for ch in compact.text)
        hit: set[str] = set()
        for s, e in runs:
            for a in range(max(0, e - longest), s + 1):
                for b in range(e, min(len(norm), a + longest) + 1):
                    piece = norm[a:b]
                    if piece in forms and piece.count("●") == e - s and not any(a < k < b for k in compact.breaks):
                        hit.add(piece)
        for piece in hit:
            counts[piece] = counts.get(piece, 0) + 1
    return dict(sorted(counts.items()))


@dataclass(frozen=True)
class _Compact:
    """去掉空白、逐字 NFKC 后的文本, 以及每个字在原值里的下标."""

    text: str
    index: tuple[int, ...]
    breaks: frozenset[int]
    """原值在这些字之前有空白: 词不能跨过 (「女学園 ○年」不是「園児」)."""


_SOUND_MARKS = frozenset("\u3099\u309a")
"""半角片假名的浊点、半浊点归一后是组合符号, 要并进前一个字."""


def _compact(value: str) -> _Compact:
    chars: list[str] = []
    index: list[int] = []
    breaks: set[int] = set()
    for i, ch in enumerate(value):
        norm = unicodedata.normalize("NFKC", ch)
        if len(norm) != 1:
            norm = ch
        if norm.isspace():
            if chars:
                breaks.add(len(chars))
            continue
        if norm in _SOUND_MARKS and chars and index[-1] == i - 1:
            composed = unicodedata.normalize("NFC", chars[-1] + norm)
            if len(composed) == 1:
                chars[-1] = composed
                continue
        if norm in "〜～":
            norm = "~"
        chars.append(norm)
        index.append(i)
    return _Compact("".join(chars), tuple(index), frozenset(breaks))


def _is_word_char(ch: str) -> bool:
    return bool(ch) and _WORD_CHAR.match(ch) is not None


def _is_arithmetic(left: str, right: str, mask: str = "") -> bool:
    """打码紧挨数字: 算式或编号 (「3×4」「本番×3」「3×ギャル」), 不是被盖住的字.

    只由 ×、* 这类分隔用打码组成的一律算; 其余打码 (●○■) 在另一侧是日文字时 (「痴●2022」) 才不算.
    """
    if not (left.isdigit() or right.isdigit()):
        return False
    if mask and set(mask) <= _SEPARATOR_MASKS:
        return True
    other = right if left.isdigit() else left
    return not (_is_word_char(other) and not _LATIN.match(other)) or (left.isdigit() and right.isdigit())


def mask_runs(text: str) -> list[tuple[int, int]]:
    """连续打码段 ``[start, end)``. 算式里的 (「3×4」, 见 ``_is_arithmetic``) 与两侧都不是字的孤立符号不算."""
    runs: list[tuple[int, int]] = []
    i = 0
    while i < len(text):
        if text[i] not in MASK_CHARS:
            i += 1
            continue
        j = i
        while j < len(text) and text[j] in MASK_CHARS:
            j += 1
        left = text[i - 1] if i > 0 else ""
        right = text[j] if j < len(text) else ""
        if guards.letter_before_digit(text, i, j) or (
            (_is_word_char(left) or _is_word_char(right)) and not _is_arithmetic(left, right, text[i:j])
        ):
            runs.extend(_split_separators(text, i, j))
        i = j
    return runs


def _split_separators(text: str, i: int, j: int) -> list[tuple[int, int]]:
    """(fork) ● 一类与 × * 紧挨着时是两处 (「凌●×絶頂」的 × 是分隔符, ● 才是被盖住的字). 算不算打码按整段判, 这里只切开."""
    cuts = [k for k in range(i + 1, j) if (text[k] in _SEPARATOR_MASKS) != (text[k - 1] in _SEPARATOR_MASKS)]
    return list(zip([i, *cuts], [*cuts, j], strict=True))


def _is_split_run(text: str, s: int, e: int) -> bool:
    """这一段是从更长的打码段里切出来的 (见 ``_split_separators``)."""
    return (s > 0 and text[s - 1] in MASK_CHARS) or (e < len(text) and text[e] in MASK_CHARS)


def has_mask(text: str) -> bool:
    return bool(mask_runs(_compact(text).text))


def wildcard_equal(masked: str, full: str) -> bool:
    """等长, 打码位上是任意非空白字, 其余逐字相同. 两边先取同一种比对键 (如 ``match_key``)."""
    return len(masked) == len(full) and all(
        (m in MASK_CHARS and not f.isspace()) or m == f for m, f in zip(masked, full, strict=True)
    )


def wildcard_either(first: str, second: str) -> bool:
    """任一方是另一方的通配写法 (两边先取同一种比对键)."""
    return wildcard_equal(first, second) or wildcard_equal(second, first)


def is_plain_fill(fill: str) -> bool:
    """人工填的字能不能用: 不空、不含打码字与空白."""
    return bool(fill) and not any(ch in MASK_CHARS or ch.isspace() for ch in unicodedata.normalize("NFKC", fill))


def has_word_mask(text: str) -> bool:
    """有盖住字的打码. 只由 × * 组成的段不算: 它们多半是分隔符 (「人妻×ギャル」), 译文里更分不清."""
    compact = _compact(text).text
    return any(any(ch not in _SEPARATOR_MASKS for ch in compact[s:e]) for s, e in mask_runs(compact))


_MIN_SPLIT_WORD = 4
"""(fork) 词至少这么长才允许分在几段打码里."""


@dataclass(frozen=True)
class _Candidate:
    start: int
    word: str
    cls: LexiconClass
    visible: int
    across: bool = False
    """(fork) 站点打码词同时盖住了几段打码 (「人●売●」)."""


_ADDED_WORDS = frozenset({"Manko", "オメコ", "恥辱", "ストーキング", "パワハラ"})
"""(fork) 没按全库重数过打码样式的词: ``Ma●ko`` 的部数是片库里 r18dev 快照标题数出来的
下限 (全库只会更多), 够自动填; 别的按「没见过」走待审 / 问大模型."""


def _spans_runs(word: str, cls: LexiconClass, lexicon: Lexicon) -> bool:
    """(fork) 这个词能不能分在几段打码里: 长的片商伏字词 (「オチ●チ●」)、全是汉字的长词 (「人●売●」)."""
    if len(word) < _MIN_SPLIT_WORD:
        return False
    return cls is LexiconClass.MAKER or all(_KANJI.match(ch) for ch in word)


def _candidates(text: str, s: int, e: int, lexicon: Lexicon, breaks: frozenset[int] = frozenset()) -> list[_Candidate]:
    """词放在某个偏移上覆盖 ``[s, e)`` 的全部打码位, 其余字与原文相同; 除 ``_spans_runs`` 的长词外, 词不能盖住别的打码段."""
    out: list[_Candidate] = []
    for word, cls in lexicon.words:
        n = len(word)
        for start in range(max(0, e - n), min(s, len(text) - n) + 1):
            visible = 0
            ok = True
            across = False
            for k in range(n):
                ch = text[start + k]
                if ch in MASK_CHARS:
                    if not s <= start + k < e:
                        # (fork) 分隔符不算站点打码词盖住的字.
                        if not _spans_runs(word, cls, lexicon) or (cls is LexiconClass.SITE and ch in _SEPARATOR_MASKS):
                            ok = False
                            break
                        across = across or cls is LexiconClass.SITE
                elif ch == word[k]:
                    visible += 1
                else:
                    ok = False
                    break
            # 露出的字不少于打码字: 「おっぱい○○の」只露一个「い」, 不拿来填「いじめ」.
            if ok and visible >= n - visible and not _inside_latin_word(text, start, start + n, word, breaks):
                out.append(_Candidate(start, word, cls, visible, across))
    return out


def _inside_latin_word(text: str, start: int, end: int, word: str, breaks: frozenset[int]) -> bool:
    """英文缩写 (JK) 紧挨着别的字母就是另一个词的一部分: 「F●CK」「T●KT●K」「本○SEX」."""
    if not _LATIN.match(word[0]) and not _LATIN.match(word[-1]):
        return False
    # (fork) 「Ma○ko Device」: 整个英文单词的片商伏字, 空白隔开的是另一个词. 缩写 (JK) 仍按紧挨算.
    apart = breaks if word in _ADDED_WORDS else frozenset()
    before = "" if start in apart else text[start - 1 : start]
    after = "" if end in apart else text[end : end + 1]
    return bool(
        (_LATIN.match(word[0]) and before and _LATIN.match(before))
        or (_LATIN.match(word[-1]) and after and _LATIN.match(after))
    )


def _neighbor_cover(text: str, s: int, e: int, cand: _Candidate) -> int:
    """打码两侧紧邻的汉字或字母有几个被词盖住: 「J●制服」的 JK 与 強制 各盖一个, 打平进审核."""
    return sum(
        1
        for p in (s - 1, e)
        if 0 <= p < len(text)
        and cand.start <= p < cand.start + len(cand.word)
        and (_KANJI.match(text[p]) or _LATIN.match(text[p]))
    )


def _score(text: str, s: int, e: int, cand: _Candidate) -> tuple[int, int]:
    return (_neighbor_cover(text, s, e, cand), cand.visible)


class _Verdict(StrEnum):
    UNIQUE = "unique"
    CONTEXT = "context"
    RULE = "rule"
    AMBIGUOUS = "ambiguous"
    NONE = "none"


@dataclass(frozen=True)
class _Decision:
    verdict: _Verdict
    fill: str | None = None
    word: str | None = None
    cls: LexiconClass | None = None
    options: tuple[str, ...] = ()
    words: tuple[str, ...] = ()
    reason: str = ""
    seen: int | None = None


def _orphaned(text: str, s: int, e: int, cand: _Candidate) -> bool:
    """只露出与打码同样多的字的词, 却盖不住打码紧挨的任何一个汉字: 多半是那个汉字所在的别的词 (「妖●な」不是幼な).

    不算「紧挨的汉字」: 々 (叠字符号, 「次々●す」), 以及填进去的字全是片假名 / 拉丁字母时的汉字 (文字种类的边界,
    「ロ●娘」的 リ 与 娘 本来就不在同一个词里).
    """
    fill = cand.word[s - cand.start : e - cand.start]
    if _KANA_OR_LATIN_FILL.fullmatch(fill):
        return False
    neighbors = [p for p in (s - 1, e) if 0 <= p < len(text) and _HAN.match(text[p])]
    return bool(neighbors) and cand.visible == e - s and _neighbor_cover(text, s, e, cand) == 0


def _seen(lexicon: Lexicon, cand: _Candidate, s: int, e: int) -> int:
    if cand.across:  # (fork) 跨段填的词按没见过算, 不自动填
        return 0
    return lexicon.attested.get(masked_form(cand.word, s - cand.start, e - cand.start), 0)


ORPHAN_REASON = "打码紧挨的汉字不在词里, 可能是别的词"
"""(Q568) 只有一个这样的候选时, 问大模型也给「保留原样」(见 ``unmask_llm.keeps_open``)."""
_ORPHAN_REASON = ORPHAN_REASON
UNSEEN_REASON = "词表里的词在 r18dev 全库标题里没见过这样打码"
"""(fork) 只有一个候选时也问大模型 (见 ``unmask_llm.askable``)."""


def _decide(text: str, s: int, e: int, lexicon: Lexicon, breaks: frozenset[int] = frozenset()) -> _Decision:
    cands = [
        c
        for c in _candidates(text, s, e, lexicon, breaks)
        if not any(c.start < b < c.start + len(c.word) for b in breaks)
    ]
    if any(ch in _SEPARATOR_MASKS for ch in text[s:e]):
        cands = [c for c in cands if c.start < s and c.start + len(c.word) > e]
    left, right = text[s - 1 : s], text[e : e + 1]
    if left and right and _KATAKANA.match(left) and _KATAKANA.match(right) and left not in _KATAKANA_PARTICLES:
        cands = [c for c in cands if not _KANJI.search(c.word[s - c.start : e - c.start])]
    if not cands:
        return _Decision(_Verdict.NONE)
    attested = [c for c in cands if _seen(lexicon, c, s, e) >= MIN_ATTESTED]
    # (fork) 没在全库见过的词盖住的紧邻汉字比见过的都多 (「売●され」里的売買): 见过的那个多半不对, 一并留给下一步定.
    if attested and not all(_orphaned(text, s, e, c) for c in attested):  # 盖不住紧邻汉字的另有下面的提示
        covered = max(_neighbor_cover(text, s, e, c) for c in attested)
        rivals = [c for c in cands if _neighbor_cover(text, s, e, c) > covered]
        fills_seen = {c.word[s - c.start : e - c.start] for c in attested}
        if any(c.word[s - c.start : e - c.start] not in fills_seen for c in rivals):
            options: dict[str, str] = {}
            for c in sorted([*rivals, *attested], key=lambda c: _score(text, s, e, c), reverse=True):
                options.setdefault(c.word[s - c.start : e - c.start], c.word)
            fills = tuple(sorted(options))
            return _Decision(
                _Verdict.AMBIGUOUS,
                options=fills,
                words=tuple(options[f] for f in fills),
                reason="另有盖住紧邻汉字更多的词, 只是全库标题里少见这样打码",
            )
    if not attested:
        unseen: dict[str, str] = {}
        for c in cands:
            unseen.setdefault(c.word[s - c.start : e - c.start], c.word)
        fills = tuple(sorted(unseen))
        return _Decision(
            _Verdict.AMBIGUOUS,
            options=fills,
            words=tuple(unseen[f] for f in fills),
            reason=UNSEEN_REASON,
        )
    cands = attested
    by_fill: dict[str, list[_Candidate]] = {}
    for cand in cands:
        by_fill.setdefault(cand.word[s - cand.start : e - cand.start], []).append(cand)
    best = {fill: max(cs, key=lambda c: _score(text, s, e, c)) for fill, cs in by_fill.items()}
    if len(best) == 1:
        fill, cand = next(iter(best.items()))
        if _orphaned(text, s, e, cand):
            return _Decision(_Verdict.AMBIGUOUS, options=(fill,), words=(cand.word,), reason=_ORPHAN_REASON)
        return _Decision(_Verdict.UNIQUE, fill, cand.word, cand.cls, seen=_seen(lexicon, cand, s, e))
    top = max(_score(text, s, e, c) for c in best.values())
    tops = sorted(f for f, c in best.items() if _score(text, s, e, c) == top)
    if len(tops) == 1:
        cand = best[tops[0]]
        if _orphaned(text, s, e, cand):
            return _Decision(
                _Verdict.AMBIGUOUS,
                options=tuple(sorted(best)),
                words=tuple(best[f].word for f in sorted(best)),
                reason=_ORPHAN_REASON,
            )
        return _Decision(
            _Verdict.CONTEXT, tops[0], cand.word, cand.cls, tuple(sorted(best)), seen=_seen(lexicon, cand, s, e)
        )
    words = tuple(best[f].word for f in tops)
    if set(words) == {"強姦", "強制"} and left == "強" and e - s == 1:
        rest = text[e:]
        seen = lexicon.attested.get("強●")
        if rest.startswith(lexicon.kyousei_right):
            return _Decision(
                _Verdict.RULE, "制", "強制", LexiconClass.SITE, tuple(tops), words, f"右侧「{rest[:4]}」", seen
            )
        # 右侧只是句末或标点, 左边却是「アクメ強●」这类常接強制的词: 两头说法不一, 留给人定.
        weak_right = not rest or not _is_word_char(rest[0])
        if weak_right and text[: s - 1].endswith(lexicon.kyousei_left):
            return _Decision(
                _Verdict.AMBIGUOUS,
                options=tuple(tops),
                words=words,
                reason=f"左侧「{text[max(0, s - 4) : s - 1]}」常接強制",
            )
        if not rest or rest.startswith(lexicon.goukan_right):
            return _Decision(
                _Verdict.RULE, "姦", "強姦", LexiconClass.SITE, tuple(tops), words, f"右侧「{rest[:4]}」", seen
            )
    return _Decision(_Verdict.AMBIGUOUS, options=tuple(tops), words=words)


def _source_grade(sites: Sequence[str]) -> SourceGrade:
    kinds = [site_kind(site) for site in sites]
    if SourceGrade.MAKER in kinds:
        return SourceGrade.MAKER
    archives = kinds.count(SourceGrade.ARCHIVE)
    if archives >= 2:
        return SourceGrade.ARCHIVE
    if archives == 1:
        return SourceGrade.ARCHIVE_SINGLE
    return SourceGrade.STORE


def site_kind(source: str) -> SourceGrade:
    site = base_site(source)
    if site in _MAKER_SITES:
        return SourceGrade.MAKER
    if site in _STORE_SITES:
        return SourceGrade.STORE
    return SourceGrade.ARCHIVE


def _source_fills(
    base: str, runs: Sequence[tuple[int, int]], others: Mapping[str, str]
) -> dict[tuple[int, int], dict[str, str]]:
    """每个打码段在其他来源里通配一致的明文: 两侧最近的相同片段之间等长, 未打码的字逐字相同, 对方这段没有打码."""
    return {
        run: {source: fill for source, (fill, _) in by_source.items()}
        for run, by_source in _aligned_fills(base, runs, others).items()
    }


def _aligned_fills(
    base: str, runs: Sequence[tuple[int, int]], others: Mapping[str, str]
) -> dict[tuple[int, int], dict[str, tuple[str, int]]]:
    """同 ``_source_fills``, 另给出明文在对方文本里的起点."""
    found: dict[tuple[int, int], dict[str, tuple[str, int]]] = {}
    for source, other in others.items():
        matcher = difflib.SequenceMatcher(None, base, other, autojunk=False)
        if not _aligned(matcher, base, other):
            continue
        # 文本首尾当作两边都有的锚点: 打码在开头或结尾时也能对上.
        equal = [
            (0, 0, 0, 0),
            *((a1, a2, b1, b2) for tag, a1, a2, b1, b2 in matcher.get_opcodes() if tag == "equal"),
            (len(base), len(base), len(other), len(other)),
        ]
        for s, e in runs:
            la, lb = next((a2, b2) for a1, a2, b1, b2 in reversed(equal) if a2 <= s)
            ra, rb = next((a1, b1) for a1, a2, b1, b2 in equal if a1 >= e)
            if ra - la > _MAX_ANCHOR_GAP or rb < lb:
                continue
            seg, other_seg = base[la:ra], other[lb:rb]
            if len(seg) != len(other_seg) or any(ch in MASK_CHARS for ch in other_seg):
                continue
            if any(ch not in MASK_CHARS and ch != oc for ch, oc in zip(seg, other_seg, strict=True)):
                continue
            found.setdefault((s, e), {})[source] = (other_seg[s - la : e - la], lb + s - la)
    return found


def _unequal_fills(
    base: str, runs: Sequence[tuple[int, int]], others: Mapping[str, str]
) -> dict[tuple[int, int], dict[str, str]]:
    """(Q524) 打码段在其他来源里字数不同的明文: 打码段两侧紧挨着就是与对方相同的片段 (或文本首尾), 对方夹在两段之间的是字
    (没有打码、不全是符号, 不超过 ``_MAX_ANCHOR_GAP`` 字), 字数与打码不同. 等长的走 ``_source_fills``."""
    found: dict[tuple[int, int], dict[str, str]] = {}
    if not runs:
        return found
    for source, other in others.items():
        matcher = difflib.SequenceMatcher(None, base, other, autojunk=False)
        if not _aligned(matcher, base, other):
            continue
        equal = [
            (0, 0, 0, 0),
            *((a1, a2, b1, b2) for tag, a1, a2, b1, b2 in matcher.get_opcodes() if tag == "equal"),
            (len(base), len(base), len(other), len(other)),
        ]
        for s, e in runs:
            la, lb = next((a2, b2) for a1, a2, b1, b2 in reversed(equal) if a2 <= s)
            ra, rb = next((a1, b1) for a1, a2, b1, b2 in equal if a1 >= e)
            if la != s or ra != e or rb <= lb:
                continue
            seg = other[lb:rb]
            if len(seg) == e - s or len(seg) > _MAX_ANCHOR_GAP or any(ch in MASK_CHARS for ch in seg):
                continue
            if _WORD_CHAR.search(seg):
                found.setdefault((s, e), {})[source] = seg
    return found


def _official_writing(unequal: Mapping[str, str]) -> dict[str, str]:
    """``unequal`` 里官方站给的写法; 官方站之间写法不一时为空 (照旧进审核)."""
    official = {source: text for source, text in unequal.items() if base_site(source) in _OFFICIAL_SERIES_SITES}
    return official if len(set(official.values())) == 1 else {}


def _catalog_writing(text: str, s: int, e: int, name: str, unequal: Mapping[str, str]) -> str:
    """系列目录记的系列名 ``name`` 在这处打码的写法: 打码前后的字要逐字相同; 对不上, 或同片别的来源在这处写的是别的字, 为空."""
    compact = _compact(name).text
    head, tail = text[:s], text[e:]
    if not (len(compact) > len(head) + len(tail) and compact.startswith(head) and compact.endswith(tail)):
        return ""
    fill = compact[len(head) : len(compact) - len(tail)]
    if not is_plain_fill(fill) or any(written != fill for written in unequal.values()):
        return ""
    return fill


def _aligned(matcher: difflib.SequenceMatcher[str], base: str, other: str) -> bool:
    if matcher.ratio() >= _MIN_ALIGN_RATIO:
        return True
    shorter = min(len(base), len(other))
    matched = sum(block.size for block in matcher.get_matching_blocks())
    return shorter >= _MIN_PART_CHARS and matched >= _MIN_PART_RATIO * shorter


def _comparable(value: str, others: Mapping[str, str]) -> dict[str, str]:
    """能拿来对照的来源文本: 原值是日文 (有假名) 时只认同样有假名的, javdb 的中文标题 (奴隸市場) 不算."""
    japanese = has_kana(value)
    # 片商官网的标题常常全是汉字 (没有假名), 也是日文原文, 与 javdb 的中文标题不同: 官网的照认 (Q406 审核补洞)
    return {
        src: text
        for src, text in others.items()
        if text and (not japanese or has_kana(text) or site_kind(src) is SourceGrade.MAKER)
    }


def _suggest(options: Sequence[str], words: Sequence[str], lexicon: Lexicon) -> str | None:
    for preferred in lexicon.suggestions:
        if preferred in words:
            return options[list(words).index(preferred)]
    return None


_MANUAL_FILL_REASON = "人工审定"
_MANUAL_KEEP_REASON = "人工定为保留打码"


def _manual(span: UnmaskSpan, decision: SpanDecision | None, width: int) -> UnmaskSpan:
    """把人工判定套到这一处: 填的字数要等于打码字数且不含打码字, 对不上的判定不套 (原判定照旧)."""
    if decision is None:
        return span
    if decision.action is DecisionAction.KEEP_MASKED:
        return span.model_copy(
            update={
                "status": UnmaskStatus.KEPT,
                "fill": None,
                "method": UnmaskMethod.MANUAL,
                "reason": _MANUAL_KEEP_REASON,
            }
        )
    fill = decision.fill
    if decision.action is not DecisionAction.FILL or fill is None or len(fill) != width or not is_plain_fill(fill):
        return span
    return span.model_copy(
        update={
            "status": UnmaskStatus.APPLIED,
            "fill": fill,
            "method": UnmaskMethod.MANUAL,
            "reason": _MANUAL_FILL_REASON,
        }
    )


def unmask_text(
    value: str,
    others: Mapping[str, str],
    options: UnmaskOptions,
    lexicon: Lexicon | None = None,
    decisions: FieldDecisions | None = None,
    pool: Mapping[str, str] | None = None,
    *,
    official_series: bool = False,
    catalog_name: str = "",
) -> tuple[str, list[UnmaskSpan]]:
    """还原 ``value`` 里的打码, 返回 (还原后的值, 每处判定). ``others`` = 来源 → 同一字段的值 (不含旧 NFO 与本值的来源).
    ``pool`` = 标签 (``站.字段``) → 同一部片别的字段 / 来源的原始文本, 候选不止一个时找同一处上下文的未打码写法 (见模块说明第 5 条).

    词表里没有、也没有来源的打码 (人名品牌伏字、× 分隔符) 也记一条判定 (``_unrecognized``: 保留或判不出待审). 原值里的空白与全角半角原样保留, 只替换打码字.
    ``decisions`` 是这份原文上的人工判定 (见 ``SpanDecision``), 对上的那处按人工的来.
    ``official_series`` (这个值是系列名) 时, 唯一的一处 ● 可以取官方站字数不同的明文 (``OFFICIAL_SERIES_REASON``);
    同片没有官方明文时取 ``catalog_name`` (同一 DMM 系列号的系列目录记的 mgstage 系列名, ``SERIES_CATALOG_REASON``).
    """
    lex = lexicon or load_lexicon()
    base = _compact(value)
    runs = mask_runs(base.text)
    if not runs:
        return value, []
    compact_others = {src: _compact(text).text for src, text in _comparable(value, others).items()}
    fills = _source_fills(base.text, runs, compact_others)
    unequal = _unequal_fills(base.text, [run for run in runs if run not in fills], compact_others)
    compact_pool = {label: _compact(text).text for label, text in (pool or {}).items() if text}
    judged: list[tuple[int, int, UnmaskSpan]] = []
    for s, e in runs:
        start, end = base.index[s], base.index[e - 1] + 1
        where = _Where(start, end, base.text[s:e], value[max(0, start - _CONTEXT_CHARS) : end + _CONTEXT_CHARS])
        official: Mapping[str, str] = {}
        catalog = ""
        if official_series and len(runs) == 1 and end - start == e - s and set(where.masked) == {"●"}:
            official = _official_writing(unequal.get((s, e), {}))
            catalog = _catalog_writing(base.text, s, e, catalog_name, unequal.get((s, e), {}))
        span = _judge(
            base,
            s,
            e,
            where,
            fills.get((s, e), {}),
            options,
            lex,
            compact_pool,
            unequal.get((s, e), {}),
            official,
            catalog,
        )
        if span is not None:
            judged.append((s, e, span))
    chars = list(value)
    spans: list[UnmaskSpan] = []
    # (fork) 先按自动判定收掉分隔符号, 再套人工判定: 人定掉其中几处不影响其余几处的结论.
    dropped = _drop_marks([span for _, _, span in judged])
    for (s, e, _), span in zip(judged, dropped, strict=True):
        if span.status is UnmaskStatus.REVIEW and span.reason == UNRECOGNIZED_PENDING:
            span = _fallback_span(base, s, e, span, lex)
        if decisions:
            span = _manual(span, decisions.get((span.start, span.masked)), e - s)
        if span.status is UnmaskStatus.APPLIED and span.fill is not None:
            if len(span.fill) != e - s and span.reason in SERIES_NAME_REASONS:  # 整段换成官方写法
                chars[base.index[s]] = span.fill
                for k in range(s + 1, e):
                    chars[base.index[k]] = ""
            else:
                for k, ch in zip(range(s, e), span.fill, strict=True):
                    chars[base.index[k]] = ch
        spans.append(span)
    return "".join(chars), spans


def _fallback_span(base: _Compact, s: int, e: int, span: UnmaskSpan, lexicon: Lexicon) -> UnmaskSpan:
    """(Q596) 判不出、没有任何候选的待审处: 备选词里有能盖住它的就给作候选 (只作候选, 不直接填); 没有原样返回."""
    words = tuple((word, LexiconClass.SITE) for word in lexicon.fallback)
    decision = _decide(base.text, s, e, replace(lexicon, words=words, attested={}), base.breaks)
    picked = [
        (fill, word)
        for fill, word in zip(decision.options, decision.words, strict=True)
        if fill == lexicon.fallback[word]
    ]
    if not picked:
        return span
    options, chosen = zip(*picked, strict=True)
    return span.model_copy(update={"options": list(options), "words": list(chosen), "reason": FALLBACK_WORD_REASON})


def _drop_marks(spans: list[UnmaskSpan]) -> list[UnmaskSpan]:
    """(fork) 一份文字里判不出的打码多到像分隔符号时, 都保留, 不进审核."""
    pending = [span for span in spans if span.status is UnmaskStatus.REVIEW and span.reason == UNRECOGNIZED_PENDING]
    if len(pending) < _MARKS_AT_LEAST:
        return spans
    kept = {"status": UnmaskStatus.KEPT, "reason": UNRECOGNIZED_MARKS}
    return [span.model_copy(update=kept) if span in pending else span for span in spans]


@dataclass(frozen=True)
class _Where:
    """打码段在原值里的位置与前后文."""

    start: int
    end: int
    masked: str
    context: str

    def span(self, status: UnmaskStatus, **detail: object) -> UnmaskSpan:
        return UnmaskSpan.model_validate(
            {"start": self.start, "end": self.end, "masked": self.masked, "context": self.context, "status": status}
            | detail
        )


def could_be_minor(text: str, s: int, e: int, fill: str, lexicon: Lexicon) -> bool:
    """(fork) 这处打码 (``text[s:e]``) 换成 ``fill`` 后, 盖着它的地方是不是 (或可能是) 词表 ``minor`` 类里的词: 词里别的打码字当任意字.
    ``fill`` 给打码字本身 = 看它可能还原成什么."""
    restored = text[:s] + fill + text[e:]
    end = s + len(fill)
    return any(
        all(a == b or a in MASK_CHARS for a, b in zip(restored[at : at + len(word)], word, strict=True))
        for word in lexicon.minor
        for at in range(max(0, s - len(word) + 1), min(end, len(restored) - len(word) + 1))
    )


def _minor_word(text: str, s: int, e: int, fill: str, lexicon: Lexicon) -> str | None:
    """填上 ``fill`` 之后, 盖住这处打码的涉及未成年的词."""
    restored = text[:s] + fill + text[e:]
    for word in sorted(lexicon.minor, key=len, reverse=True):
        at = restored.find(word, max(0, s - len(word) + 1))
        while at != -1 and at < e:
            if at + len(word) > s:
                return word
            at = restored.find(word, at + 1)
    return None


_MINOR_REASON = "涉及未成年的词「{}」, 按设置留给人定"


def _minor_blocked(text: str, s: int, e: int, span: UnmaskSpan, options: UnmaskOptions, lexicon: Lexicon) -> bool:
    """关了「涉及未成年的词也还原」时, 证据定下的字若拼出这样的词就不自动填."""
    fill = span.fill or span.suggestion
    return not options.minor_words and fill is not None and _minor_word(text, s, e, fill, lexicon) is not None


_EVIDENCE_SIDE = 4
"""同片证据: 打码两侧各取几个字当上下文."""
_EVIDENCE_MIN_CONTEXT = 3
"""两侧上下文合计至少几个字才算证据 (太短的上下文什么都对得上)."""


def _context_side(text: str, s: int, e: int) -> tuple[str, str]:
    """打码两侧的上下文: 各取至多 ``_EVIDENCE_SIDE`` 个字, 遇到别的打码字就截断."""
    left = text[max(0, s - _EVIDENCE_SIDE) : s]
    right = text[e : e + _EVIDENCE_SIDE]
    for i in range(len(left) - 1, -1, -1):
        if left[i] in MASK_CHARS:
            left = left[i + 1 :]
            break
    for i, ch in enumerate(right):
        if ch in MASK_CHARS:
            right = right[:i]
            break
    return left, right


def _evidence_fills(text: str, s: int, e: int, pool: Mapping[str, str], candidates: Sequence[str]) -> dict[str, str]:
    """同一部片别的文本里这处上下文的未打码写法: 打码两侧的字原样对上, 中间等长且正好是一个候选. 返回 标签 -> 填的字.

    上下文从最长 (两侧各 ``_EVIDENCE_SIDE`` 个字) 起逐步缩短, 合计不少于 ``_EVIDENCE_MIN_CONTEXT`` 个字; 打码两侧都得留下至少
    一个字 (打码在文本开头 / 结尾时那一侧本来就没有). 最长的有结果就用它, 短的上下文不去推翻长的.
    """
    left, right = _context_side(text, s, e)
    wanted = set(candidates)
    sides = [
        (a, b)
        for a in range(len(left) + 1)
        for b in range(len(right) + 1)
        if a + b >= _EVIDENCE_MIN_CONTEXT and (a >= 1 or not left) and (b >= 1 or not right)
    ]
    for a, b in sorted(sides, key=lambda ab: (-(ab[0] + ab[1]), abs(ab[0] - ab[1]))):
        pattern = re.compile(re.escape(left[len(left) - a :]) + f"(.{{{e - s}}})" + re.escape(right[:b]))
        found: dict[str, str] = {}
        for label, other in pool.items():
            for match in pattern.finditer(other):
                if match.group(1) in wanted:
                    found.setdefault(label, match.group(1))
        if found:
            return found
    return {}


_SNIPPET_SIDE = 30
"""给大模型看的同片证据原文片段: 未打码写法两侧各取几个字."""


def _evidence_snippet(text: str, s: int, e: int, pool: Mapping[str, str], found: Mapping[str, str]) -> str:
    """别处未打码写法所在的原文片段 (取排在最前的一个标签): 打码两侧的字原样对上, 取该写法两侧各 ``_SNIPPET_SIDE`` 字."""
    left, right = _context_side(text, s, e)
    for label in sorted(found):
        other = pool.get(label, "")
        for a in range(len(left), -1, -1):
            for b in range(len(right), -1, -1):
                if a + b < _EVIDENCE_MIN_CONTEXT:
                    continue
                pattern = re.escape(left[len(left) - a :]) + re.escape(found[label]) + re.escape(right[:b])
                if (m := re.search(pattern, other)) is not None:
                    return f"{label}: {other[max(0, m.start() - _SNIPPET_SIDE) : m.end() + _SNIPPET_SIDE]}"
    return ""


def _evidence_span(
    where: _Where,
    found: Mapping[str, str],
    decision: _Decision,
    lexicon: Lexicon,
    options: UnmaskOptions,
    evidence_text: str = "",
) -> UnmaskSpan | None:
    """同片证据指向唯一一个候选时的判定 (候选不止一个、证据互相矛盾时返回 None 走原判定)."""
    distinct = sorted(set(found.values()))
    if len(distinct) != 1:
        return None
    fill = distinct[0]
    index = list(decision.options).index(fill) if fill in decision.options else -1
    word = decision.words[index] if 0 <= index < len(decision.words) else None
    sites = sorted({label.split(".", 1)[0] for label in found})
    labels = sorted(found)
    shown = "、".join(labels[:3]) + (f" 等 {len(labels)} 处" if len(labels) > 3 else "")
    reason = f"同片 {shown} 里有同一处上下文的未打码写法"
    # 清单 A-32 (用户 12-30, Q406): 同片证据选出的字也只作参考, 交大模型判, 不直接填; 证据和选出的字留在记录里.
    return where.span(
        UnmaskStatus.REVIEW,
        evidence_text=evidence_text,
        method=UnmaskMethod.EVIDENCE,
        word=word,
        grade=_source_grade(sites),
        sources=dict(found),
        options=list(decision.options),
        suggestion=fill,
        reason=f"{reason}; {guards.ASK_REFERENCE_REASON}",
        words=list(decision.words),
    )


UNRECOGNIZED_SEPARATOR = "分隔符或品牌名里的符号 (×、*), 不是打码, 原样保留"
UNRECOGNIZED_PLACEHOLDER = "片商原样写的泛指占位 (○ 类), 不还原, 原样保留"
UNRECOGNIZED_MARK = "表示强调或分隔的符号 (■ ◎ 类), 不当打码, 原样保留"
UNRECOGNIZED_LATIN = "英文品牌或缩写里的打码, 不是词表里的敏感词, 原样保留"
UNRECOGNIZED_UNKNOWN = "无源可还原, 保留: 站点打码 (●), 词表里没有能填的词、也没有来源给明文"
"""旧记录里的理由 (现在按下面几类细分), 只用来认出旧记录 (``handlers/rule_targets.py``)."""
UNRECOGNIZED_SCHOOL = "涉及学段、年龄或长相的字, 保留打码"
"""旧记录里的理由 (现在这类字与别的词一样按依据还原), 只用来认出旧记录 (``handlers/rule_targets.py``)."""
UNRECOGNIZED_GENERIC = "连着两个以上打码字, 是片商写的泛指占位, 保留打码"
UNRECOGNIZED_PLACE = "地名里的打码, 保留打码"
UNRECOGNIZED_NAME = "两侧都是片假名, 多半是人名、角色名或品牌, 保留打码"
UNRECOGNIZED_COUNT = "后面是量词, 是数字占位, 保留打码"
UNRECOGNIZED_MARKS = "同一份文字里有几处都判不出, 多半是分隔符号, 保留打码"
UNRECOGNIZED_PENDING = "站点打码 (●), 词表里没有能填的词、也没有来源给明文, 判不出"
"""进审核 (没有候选, 人手填或定为保留)."""
FALLBACK_WORD_REASON = "站点打码 (●), 词表主清单里没有能填的词, 按备选词给候选, 请大模型判 (也可能不是审查打码)"
"""(Q596) 只有备选词 (``Lexicon.fallback``) 能填的待审处; 问模型时另给「保留原样」(``unmask_llm.keeps_open``)."""
UNEQUAL_SOURCE_REASON = (
    "同片别的来源在这一处写的是字数不同的明文 (见来源写法), 是站点打码、不是片商的泛指占位; 字数不同不能按位填, 进审核"
)
"""(Q524) 进审核, 没有候选: 来源写法记在 ``sources``."""
OFFICIAL_SERIES_REASON = "系列名被打码, 同片官方站 (prestige、mgstage) 给了字数不同的明文, 直接取官方写法"
SERIES_CATALOG_REASON = "系列名被打码, 同片没有官方明文, 取同一 DMM 系列号的系列目录记的 mgstage 系列名"
SERIES_NAME_REASONS = frozenset({OFFICIAL_SERIES_REASON, SERIES_CATALOG_REASON})
"""整段换成官方系列名的两种理由 (填的字数可以与打码不同)."""
_OFFICIAL_SERIES_SITES = frozenset({SiteName.PRESTIGE, SiteName.MGSTAGE})
"""(Q524, 用户 12-31) 只限系列名、只限这两个官方站、值里只有这一处打码: 填的字数与打码不同 (``end - start != len(fill)``)."""

_COUNTERS = tuple("万円人回発分")
_MARKS_AT_LEAST = 3
"""一份文字里判不出的打码有这么多处, 就是拿 ● 当分隔符写的 (「射精●掃除中に暴発●…」)."""


_UNRECOGNIZED_REASONS = (
    frozenset(
        {
            UNRECOGNIZED_SEPARATOR,
            UNRECOGNIZED_PLACEHOLDER,
            UNRECOGNIZED_MARK,
            UNRECOGNIZED_LATIN,
            UNRECOGNIZED_GENERIC,
            UNRECOGNIZED_PLACE,
            UNRECOGNIZED_NAME,
            UNRECOGNIZED_COUNT,
            UNRECOGNIZED_MARKS,
            UNRECOGNIZED_PENDING,
            FALLBACK_WORD_REASON,
        }
    )
    | guards.REASONS
)


def _unrecognized(where: _Where, text: str, s: int, e: int, breaks: frozenset[int]) -> UnmaskSpan:
    """(fork) 词表里没有能填的词、也没有来源给明文的打码: 也记一条判定 (不再什么都不留), 这样「剩下的每一处打码字都有判定」能一条查询验出.

    - ``× *`` : 分隔符 / 品牌名 (「人妻×ギャル」「kawaii*」), 不是打码: 保留 (``KEPT``).
    - ``○ 〇 ◯``: 片商自己写的泛指占位 (「○○を、飼いならす」「毎回○発」), 用户 12-10: 通配一致、只有多种意思才人工审, 不还原: 保留.
    - ``■ ◎ □``: 强调 / 分隔符号: 保留.
    - ``●``: 紧挨拉丁字母的 (「Y●uTuber」「F●CK」「T●KT●K」) 是英文品牌 / 缩写里的打码, 不是词表里的敏感词: 保留.
      其余按顺序看, 能认出是哪一类的保留: 连着两个以上 (泛指占位); 地名; 两侧都是片假名
      (人名、角色名、品牌); 后面是量词 (数字占位). 都不是的 (「取れ●い」) 判不出, 进审核 (``REVIEW``, 没有候选与建议).
    """
    masked = where.masked
    if all(ch in _SEPARATOR_MASKS for ch in masked):
        return where.span(UnmaskStatus.KEPT, reason=UNRECOGNIZED_SEPARATOR)
    if all(ch in "○〇◯" for ch in masked):
        return where.span(UnmaskStatus.KEPT, reason=UNRECOGNIZED_PLACEHOLDER)
    if all(ch in "■□◎" for ch in masked):
        return where.span(UnmaskStatus.KEPT, reason=UNRECOGNIZED_MARK)
    left, right = text[s - 1 : s], text[e : e + 1]
    if _LATIN.search(left + right):
        return where.span(UnmaskStatus.KEPT, reason=UNRECOGNIZED_LATIN)
    if e - s >= 2:
        return where.span(UnmaskStatus.KEPT, reason=UNRECOGNIZED_GENERIC)
    if guards.in_place_name(text, breaks, s, e):
        return where.span(UnmaskStatus.KEPT, reason=UNRECOGNIZED_PLACE)
    if _KATAKANA.match(left) and _KATAKANA.match(right):
        return where.span(UnmaskStatus.KEPT, reason=UNRECOGNIZED_NAME)
    if right.startswith(_COUNTERS) and not text.startswith("人妻", e):
        return where.span(UnmaskStatus.KEPT, reason=UNRECOGNIZED_COUNT)
    return where.span(UnmaskStatus.REVIEW, reason=UNRECOGNIZED_PENDING)


def _aligned_words(decision: _Decision, candidates: Sequence[str]) -> list[str]:
    """候选整词 (与候选写法一一对应); 只有一个候选时取选出的那个词, 对不齐为空."""
    words = list(decision.words) or ([decision.word] if decision.word and len(candidates) == 1 else [])
    return words if len(words) == len(candidates) else []


def _judge(
    base: _Compact,
    s: int,
    e: int,
    where: _Where,
    fills: Mapping[str, str],
    options: UnmaskOptions,
    lexicon: Lexicon,
    pool: Mapping[str, str] | None = None,
    unequal: Mapping[str, str] | None = None,
    official: Mapping[str, str] | None = None,
    catalog: str = "",
) -> UnmaskSpan | None:
    # (fork) 项目符号: 先看来源明文 (段首打码两处以上也像项目符号). 来源在这处写的是别的符号而不是字的, 仍按项目符号.
    bullet = guards.is_bullet(base.text, base.breaks, s, e)
    if bullet and not official and not (fills and all(fill.isalpha() for fill in fills.values())):
        symbol = where.masked[0] in "■□◎"
        return where.span(UnmaskStatus.KEPT, reason=UNRECOGNIZED_MARK if symbol else guards.BULLET_REASON)
    if fills:
        distinct = sorted(set(fills.values()))
        minor = (
            None if options.minor_words or len(distinct) != 1 else _minor_word(base.text, s, e, distinct[0], lexicon)
        )
        if minor is not None:
            return where.span(
                UnmaskStatus.REVIEW,
                method=UnmaskMethod.SOURCE,
                word=minor,
                grade=_source_grade(sorted(fills)),
                sources=dict(fills),
                options=distinct,
                suggestion=distinct[0],
                reason=_MINOR_REASON.format(minor),
            )
        if len(distinct) == 1:
            return where.span(
                UnmaskStatus.APPLIED,
                fill=distinct[0],
                method=UnmaskMethod.SOURCE,
                grade=_source_grade(sorted(fills)),
                sources=dict(fills),
            )
        return where.span(UnmaskStatus.REVIEW, sources=dict(fills), options=distinct, reason="来源之间写法不一")
    if official:  # (Q524, 用户 12-31) 系列名: 官方站字数不同的明文直接取
        return where.span(
            UnmaskStatus.APPLIED,
            fill=next(iter(official.values())),
            method=UnmaskMethod.SOURCE,
            grade=_source_grade(sorted(official)),
            sources=dict(official),
            reason=OFFICIAL_SERIES_REASON,
        )
    if catalog:
        return where.span(
            UnmaskStatus.APPLIED,
            fill=catalog,
            method=UnmaskMethod.SOURCE,
            grade=_source_grade(["mgstage"]),
            sources={"mgstage": catalog},
            reason=SERIES_CATALOG_REASON,
        )
    if guards.in_symbol_name(base.text, s):
        return where.span(UnmaskStatus.KEPT, reason=guards.NAME_REASON)
    decision = _decide(base.text, s, e, lexicon, base.breaks)
    if decision.verdict is _Verdict.NONE:
        if unequal and set(where.masked) == {"●"}:
            # (Q524, 清单 A-32) 同片别的来源在这处写了字数不同的明文: 是站点打码, 不是片商的泛指占位; 不能按位填, 进审核并列出来源写法
            return where.span(
                UnmaskStatus.REVIEW,
                grade=_source_grade(sorted(unequal)),
                sources=dict(unequal),
                reason=UNEQUAL_SOURCE_REASON,
            )
        return _unrecognized(where, base.text, s, e, base.breaks)
    if decision.verdict is _Verdict.AMBIGUOUS:
        if pool and decision.options and not any(ch in _SEPARATOR_MASKS for ch in base.text[s:e]):
            found = _evidence_fills(base.text, s, e, pool, decision.options)
            evidence = (
                _evidence_span(
                    where, found, decision, lexicon, options, _evidence_snippet(base.text, s, e, pool, found)
                )
                if found
                else None
            )
            if evidence is not None and not _minor_blocked(base.text, s, e, evidence, options, lexicon):
                return evidence
        if guards.letter_before_digit(base.text, s, e):
            return where.span(UnmaskStatus.KEPT, reason=guards.LETTER_DIGIT_REASON)
        return where.span(
            UnmaskStatus.REVIEW,
            options=list(decision.options),
            suggestion=_suggest(decision.options, decision.words, lexicon),
            reason=decision.reason or "词表里不止一个词能填",
            words=list(decision.words),  # (fork) 全库同一打码只定一次
        )
    method = {
        _Verdict.UNIQUE: UnmaskMethod.LEXICON,
        _Verdict.CONTEXT: UnmaskMethod.CONTEXT,
        _Verdict.RULE: UnmaskMethod.RULE,
    }[decision.verdict]
    assert decision.fill is not None
    assert decision.word is not None
    reason = guards.option_reason(base.text, base.breaks, s, e, decision.fill, decision.word)
    # (fork) 「只露一个假名」这一道不管未成年相关的词 (「幼…」与 ``minor``): 它们的判定保持原样.
    if reason == guards.WEAK_KANA_REASON and (
        decision.word.startswith("幼") or _minor_word(base.text, s, e, decision.fill, lexicon) is not None
    ):
        reason = None
    if reason is not None:
        if guards.letter_before_digit(base.text, s, e):
            reason = guards.LETTER_DIGIT_REASON
        found = _evidence_fills(base.text, s, e, pool, [decision.fill]) if pool else {}
        stated = _Decision(_Verdict.AMBIGUOUS, options=(decision.fill,), words=(decision.word,))
        evidence = (
            _evidence_span(
                where, found, stated, lexicon, options, _evidence_snippet(base.text, s, e, pool or {}, found)
            )
            if found
            else None
        )
        if evidence is not None and not _minor_blocked(base.text, s, e, evidence, options, lexicon):
            return evidence
        if decision.cls is LexiconClass.MAKER and not options.maker_masks:
            return where.span(UnmaskStatus.KEPT, reason=reason)
        if reason != guards.WEAK_KANA_REASON:
            return where.span(UnmaskStatus.KEPT, reason=reason)
        return where.span(
            UnmaskStatus.REVIEW,
            options=[decision.fill],
            words=[decision.word],
            suggestion=decision.fill,
            reason=guards.ASK_MODEL_REASON,
        )
    minor = None if options.minor_words else _minor_word(base.text, s, e, decision.fill, lexicon)
    reason = decision.reason
    candidates = list(decision.options)
    if decision.cls is LexiconClass.MAKER and not options.maker_masks:
        status = UnmaskStatus.KEPT
    elif minor is not None:
        status = UnmaskStatus.REVIEW
        reason = "; ".join(r for r in (reason, _MINOR_REASON.format(minor)) if r)
    else:
        status = UnmaskStatus.REVIEW
        if options.lexicon_auto:
            # 清单 A-32 (用户 12-30, Q406): 词表唯一 / 上下文 / 规则选出的字只作参考, 交大模型判, 不直接填.
            reason = "; ".join(r for r in (reason, guards.ASK_REFERENCE_REASON) if r)
        else:  # (Q406) 不带推荐, 照样交大模型判
            reason = "; ".join(r for r in (reason, guards.ASK_CANDIDATE_REASON) if r)
        candidates = list(decision.options) or [decision.fill]
    return where.span(
        status,
        fill=None,
        method=method,
        word=decision.word,
        word_class=decision.cls,
        options=candidates,
        suggestion=decision.fill,
        seen=decision.seen,
        reason=reason,
        words=_aligned_words(decision, candidates),
    )


def new_rules_touch(value: str, lexicon: Lexicon) -> bool:
    """(fork) 切开打码段、新增的词、跨段填词这三样会不会改这段文字的判定 (挑受影响的片用, 见 ``handlers/rule_targets.py``)."""
    base = _compact(value)
    text = base.text
    return any(
        _is_split_run(text, s, e)
        or any(c.across or c.word in _ADDED_WORDS for c in _candidates(text, s, e, lexicon, base.breaks))
        for s, e in mask_runs(text)
    )


def _field_value(meta: AggregatedMetadata, field: MetadataField) -> str | None:
    if field is MetadataField.TITLE:
        return meta.title
    if field is MetadataField.SERIES:
        return meta.series
    if field is MetadataField.PLOT:
        return meta.plot
    raise ValueError(f"字段 {field} 不做打码还原")


def set_field_value(meta: AggregatedMetadata, field: MetadataField, value: str) -> None:
    if field is MetadataField.TITLE:
        meta.title = value
    elif field is MetadataField.SERIES:
        meta.series = value
    elif field is MetadataField.PLOT:
        meta.plot = value
    else:
        raise ValueError(f"字段 {field} 不做打码还原")


def field_sources_text(
    raw: Mapping[str, Mapping[str, object]], field: MetadataField, own: str | None
) -> dict[str, str]:
    """``raw`` 快照里可以拿来对照的同字段文本: 去掉旧 NFO、本值自己的来源与兜底来源 (第三段的结果不当打码对照的证据)."""
    out: dict[str, str] = {}
    for key, snapshot in raw.items():
        if (
            key == own
            or base_site(key) in _NOT_A_SOURCE
            or is_rescue_snapshot(key, snapshot)
            or is_identity_marked(snapshot)  # 被排除 / 身份未定的站可能是另一部片, 不当打码对照的证据
        ):
            continue
        value = snapshot.get(str(field))
        if isinstance(value, str) and value:
            out[key] = value
    return out


def field_pool(raw: Mapping[str, Mapping[str, object]], field: MetadataField, own: str | None) -> dict[str, str]:
    """同一部片各来源快照里全部文本 (标题、简介、系列、标签等字段, 列表的每项各算一条): ``站.字段`` -> 文本, 当同片证据用.

    与 ``field_sources_text`` 同样去掉旧 NFO、兜底来源与身份未定的站; 本值自己那一份不算.
    """
    out: dict[str, str] = {}
    for key, snapshot in raw.items():
        if base_site(key) in _NOT_A_SOURCE or is_rescue_snapshot(key, snapshot) or is_identity_marked(snapshot):
            continue
        for name, value in snapshot.items():
            if key == own and name == str(field):
                continue
            if isinstance(value, str) and value:
                out[f"{key}.{name}"] = value
            elif isinstance(value, list):
                for i, item in enumerate(value):
                    if isinstance(item, str) and item:
                        out[f"{key}.{name}[{i}]"] = item
    return out


def _whole_witnesses(
    value: str, raw: Mapping[str, Mapping[str, object]], field: MetadataField, own: str | None
) -> dict[str, str]:
    """(fork) 兜底来源整条与打码原文逐字对齐 (只在打码位不同) 的同字段文本: 同一段文字写明了原文, 可以对照.

    兜底来源没被采用的字段平时不当证据 (可能是另一部片); 整条对得上就不存在这个问题.
    """
    if not has_mask(value) or len([ch for ch in _compact(value).text if ch not in MASK_CHARS]) < _MIN_PART_CHARS:
        return {}
    out: dict[str, str] = {}
    for key, snapshot in raw.items():
        if key == own or base_site(key) in _NOT_A_SOURCE or is_identity_marked(snapshot):
            continue
        text = snapshot.get(str(field))
        if not is_rescue_snapshot(key, snapshot) or not isinstance(text, str) or has_mask(text):
            continue
        if aligns_with_masked(value, text):
            out[key] = text
    return out


def _legacy_guesses(value: str, others: Mapping[str, str]) -> dict[int, str]:
    """旧 NFO 的值里哪些字是 MDCx 自己补的: 别的来源在同一位置打码、通配一致. 返回 原值下标 -> 来源的打码字."""
    nfo = _compact(value)
    guessed: dict[int, str] = {}
    for text in _comparable(value, others).values():
        other = _compact(text).text
        runs = mask_runs(other)
        if not runs:
            continue
        for (s, e), by_source in _aligned_fills(other, runs, {"nfo": nfo.text}).items():
            for _, start in by_source.values():
                for k in range(e - s):
                    guessed.setdefault(nfo.index[start + k], other[s + k])
    return guessed


def _unmask_legacy(
    value: str,
    others: Mapping[str, str],
    options: UnmaskOptions,
    lexicon: Lexicon,
    decisions: FieldDecisions | None = None,
    pool: Mapping[str, str] | None = None,
) -> tuple[str, list[UnmaskSpan]]:
    """取值来自旧 NFO 时, 把 MDCx 补过的位置按别的来源重新打码再判定: 能定的换成判定的字 (「強制魔」实为強姦魔),
    定不了的沿用旧 NFO 的写法并记下 (待审或没有依据)."""
    guessed = _legacy_guesses(value, others)
    remasked = "".join(guessed.get(i, ch) for i, ch in enumerate(value))
    restored, spans = unmask_text(remasked, others, options, lexicon, decisions, pool)
    chars = list(restored)
    covered: set[int] = set()
    out: list[UnmaskSpan] = []
    for span in spans:
        positions = [i for i in range(span.start, span.end) if i in guessed]
        if positions and span.method is None and span.reason in _UNRECOGNIZED_REASONS:
            continue  # (fork) 词表里没有、也没有来源: 旧 NFO 补的字沿用并记为 LEGACY (下面按「没覆盖」处理)
        covered.update(range(span.start, span.end))
        if not positions or span.method is UnmaskMethod.MANUAL:
            out.append(span)
            continue
        nfo_fill = value[span.start : span.end]
        if span.status is UnmaskStatus.APPLIED:
            note = "" if span.fill == nfo_fill else f"旧 NFO 补的是「{nfo_fill}」"
            out.append(span.model_copy(update={"reason": "; ".join(r for r in (span.reason, note) if r)}))
            continue
        asking = span.status is UnmaskStatus.REVIEW and guards.asks_reference(span.reason)
        update: dict[str, object] = {"reason": f"沿用旧 NFO 补的「{nfo_fill}」"}
        if asking and span.suggestion and span.suggestion != nfo_fill:
            # 旧 NFO 补的字与参考字不同 (「強制魔」实为強姦魔): 等模型判的这段时间值里放回打码, 不显示旧 NFO 的字 (Q406 审核 6.6)
            out.append(span.model_copy(update={"reason": f"{span.reason}; 旧 NFO 补的是「{nfo_fill}」"}))
            continue
        for i in range(span.start, span.end):
            chars[i] = value[i]
        if asking:
            # 规则选出的字作参考交大模型判 (用户 12-30, Q406); 旧 NFO 补的字不是依据, 只先沿用在值里, 建议字仍是规则选的
            update["reason"] = f"{span.reason}; {update['reason']}"
        elif span.status is UnmaskStatus.REVIEW and nfo_fill in span.options:
            update["suggestion"] = nfo_fill
        out.append(span.model_copy(update=update))
    for i in sorted(set(guessed) - covered):
        chars[i] = value[i]
    for start, end in _ranges(sorted(set(guessed) - covered)):
        context = value[max(0, start - _CONTEXT_CHARS) : end + _CONTEXT_CHARS]
        span = UnmaskSpan(
            start=start,
            end=end,
            masked="".join(guessed[i] for i in range(start, end)),
            context=context,
            status=UnmaskStatus.LEGACY,
            suggestion=value[start:end],
            reason="旧 NFO 补的字, 别的来源同一位置打码, 词表里也没有",
        )
        if decisions:
            span = _manual(span, decisions.get((start, span.masked)), end - start)
            if span.method is UnmaskMethod.MANUAL:
                kept = span.status is UnmaskStatus.KEPT
                for k, i in enumerate(range(start, end)):
                    chars[i] = span.masked[k] if kept else (span.fill or "")[k]
        out.append(span)
    out.sort(key=lambda span: span.start)
    return "".join(chars), out


def _ranges(positions: Sequence[int]) -> list[tuple[int, int]]:
    ranges: list[tuple[int, int]] = []
    for i in positions:
        if ranges and ranges[-1][1] == i:
            ranges[-1] = (ranges[-1][0], i + 1)
        else:
            ranges.append((i, i + 1))
    return ranges


def unresolved_masks(
    meta: AggregatedMetadata, raw: Mapping[str, Mapping[str, object]], field: MetadataField, options: UnmaskOptions
) -> int | None:
    """``meta`` 这个字段还原后仍定不下 (进审核) 的打码处数; 值为空或已是中文译文时为 None. 不改 ``meta``."""
    value = _field_value(meta, field)
    if not value or looks_chinese_not_japanese(value):
        return None
    own = meta.field_sources.get(field)
    others = field_sources_text(raw, field, own) | _whole_witnesses(value, raw, field, own)
    _, spans = unmask_text(value, others, options, pool=field_pool(raw, field, own))
    # 选出了字、作参考交大模型判的 (用户 12-30, Q406) 不算定不下 (只有测试与文档说明用; 换来源的判据在 ``_needs_swap``)
    return sum(1 for span in spans if span.status is UnmaskStatus.REVIEW and not guards.asks_reference(span.reason))


def unmask_value(
    value: str,
    raw: Mapping[str, Mapping[str, object]],
    field: MetadataField,
    own: str | None,
    options: UnmaskOptions,
    decisions: FieldDecisions | None = None,
    lexicon: Lexicon | None = None,
    catalog_name: str = "",
) -> tuple[str, list[UnmaskSpan]]:
    """按 ``raw`` 里各来源的文本还原一个字段的值 (``own`` 是这个值的来源键): 取值来自旧 NFO 的走旧 NFO 的规矩.
    刮削与离线重审共用这一条路径. ``decisions`` 是这份原文上的人工判定. ``catalog_name`` 是这部的系列目录记的 mgstage 系列名
    (``dmm_series_id_of`` 找目录), 只用于系列字段."""
    lex = lexicon or load_lexicon()
    others = field_sources_text(raw, field, own)
    pool = field_pool(raw, field, own)
    if own is not None and base_site(own) in _NOT_A_SOURCE:
        return _unmask_legacy(value, others, options, lex, decisions, pool)
    others |= _whole_witnesses(value, raw, field, own)
    series = field is MetadataField.SERIES
    return unmask_text(
        value,
        others,
        options,
        lex,
        decisions,
        pool,
        official_series=series,
        catalog_name=catalog_name if series else "",
    )


def dmm_series_id_of(raw: Mapping[str, Mapping[str, object]]) -> str:
    """这部片的 DMM 系列号 (dmm / r18dev 快照的 ``series_id``); 没有、或几份快照不一致时为空."""
    found = {
        str(snapshot["series_id"])
        for key, snapshot in raw.items()
        if base_site(key) in ("dmm", "r18dev") and snapshot.get("series_id") and not is_identity_marked(snapshot)
    }
    return found.pop() if len(found) == 1 else ""


def reference_picks(restored: str, spans: Sequence[UnmaskSpan]) -> tuple[str, bool]:
    """(Q406) 把「作参考」的建议字当成选定的字填进 ``restored``, 只用来算匹配键 (分类查重按词表还原的写法对名字), 不改任何取值.
    返回 (填后的文字, 所有处是否都已定: 已填或选出了参考字)."""
    chars = list(restored)
    settled = bool(spans)
    for span in spans:
        if span.status is UnmaskStatus.REVIEW and guards.asks_reference(span.reason) and span.suggestion:
            chars[span.start : span.end] = list(span.suggestion)
        elif span.status is not UnmaskStatus.APPLIED:
            settled = False
    return "".join(chars), settled


def unmask_metadata(
    meta: AggregatedMetadata,
    raw: Mapping[str, Mapping[str, object]],
    options: UnmaskOptions,
    fields: Sequence[MetadataField] = UNMASK_FIELDS,
    decisions: Decisions | None = None,
    catalog_name: str = "",
) -> list[FieldUnmask]:
    """就地还原 ``meta`` 的标题、系列、简介 (或 ``fields`` 限定的几个), 返回有判定的字段.
    只处理日文原文: 已是中文的值 (旧 NFO 的译文) 不动. ``decisions`` 是这部的人工判定 (按原文哈希对上才套)."""
    lexicon = load_lexicon()
    results: list[FieldUnmask] = []
    for field in fields:
        value = _field_value(meta, field)
        if not value or looks_chinese_not_japanese(value):
            continue
        own = meta.field_sources.get(field)
        mine = decisions.get((field, original_sha256(value))) if decisions else None
        restored, spans = unmask_value(value, raw, field, own, options, mine, lexicon, catalog_name)
        if not spans:
            continue
        set_field_value(meta, field, restored)
        results.append(
            FieldUnmask(field=field, original=value, restored=restored, spans=spans, lexicon_version=lexicon.version)
        )
    return results


SWAP_FIELDS: tuple[MetadataField, ...] = (MetadataField.TITLE, MetadataField.PLOT)
"""打码还原不了时可以换来源的字段. 系列经治理规则收敛, 取值不能绕过规则, 不在其中."""


@dataclass(frozen=True)
class SourceSwap:
    """一个字段因打码还原不了而换了来源."""

    field: MetadataField
    original: str
    replacement: str
    """快照键 (``field_sources`` 的取值)."""
    value: str = ""
    """换来的值."""


def aligns_with_masked(value: str, candidate: str) -> bool:
    """``candidate`` 能与带打码的 ``value`` 逐字对齐: 去掉空白、全半角归一后, 只在打码位置不同, 每个打码对应候选里的一个字.

    有的来源不打码而是直接删 (官网把带打码的整段删掉, mgstage 把打码字删掉): 它们没有打码, 却不是完整的值, 这里对不上.
    ``value`` 里没有打码时无从对齐, 视为通过.
    """
    base = _compact(value).text
    if not any(ch in MASK_CHARS for ch in base):
        return True
    pattern = "".join("." if ch in MASK_CHARS else re.escape(ch) for ch in base)
    return re.fullmatch(pattern, _compact(candidate).text, re.DOTALL) is not None


_MIN_TRANSLATION_RATIO = 0.6
"""中文候选的长度下限: 压缩空白后的字数至少是原值去掉打码后字数的这个比例 (译文只有一句半句的是残缺版)."""


def _is_translation(value: str, candidate: str) -> bool:
    return looks_chinese_not_japanese(candidate) and not looks_chinese_not_japanese(value)


def _translation_long_enough(value: str, candidate: str) -> bool:
    visible = sum(1 for ch in _compact(value).text if ch not in MASK_CHARS)
    return len(_compact(candidate).text) >= _MIN_TRANSLATION_RATIO * visible


def _needs_swap(value: str, record: FieldUnmask | None) -> bool:
    """还有没还原的打码要换来源: 还原判定里有待审处, 或值里仍有打码. 词表 / 上下文 / 规则 / 同片证据选出字、等大模型判的处
    (``asks_reference``) 不算, 先问模型再说 (Q406 审核): 判定里的待审与值里的打码都把它们扣掉."""
    if record is None:
        return has_mask(value)
    asking = [s for s in record.spans if s.status is UnmaskStatus.REVIEW and guards.asks_reference(s.reason)]
    if sum(1 for s in record.spans if s.status is UnmaskStatus.REVIEW) > len(asking):
        return True
    chars = list(value)
    for span in asking:
        chars[span.start : span.end] = ["字"] * (span.end - span.start)
    return has_mask("".join(chars))


def swap_masked_sources(
    meta: AggregatedMetadata,
    raw: Mapping[str, Mapping[str, object]],
    unmasked: Sequence[FieldUnmask],
    candidates: Mapping[MetadataField, Sequence[str]],
    accept: Callable[[MetadataField, str], bool],
    *,
    fields: Sequence[MetadataField] = SWAP_FIELDS,
    clean_title: Callable[[str], str] = str,
) -> tuple[list[FieldUnmask], list[SourceSwap]]:
    """标题或简介仍有未还原的打码 (还原判定里有待审的位置, 或值里仍有打码) 时, 换成 ``candidates`` 里第一个干净的来源.

    ``candidates`` 是各字段的快照键, 已按字段链顺序排好并剔除了被身份核对排除的站. 干净 = 快照里该字段非空、
    没有打码、能与原值逐字对齐 (``aligns_with_masked``: 只在打码位置不同, 删掉整段的不算) 且通过 ``accept`` (乱码与目标语言判据). 候选里的旧 NFO 不当来源.
    (fork, 2026-12-19) 旧 NFO 不是可信来源: 候选都不合格时也不再改用旧 NFO 的无码值 (``nfo_fallback`` 已删), 值来自旧 NFO (兜底取的) 的字段也不再受保护,
    网上有干净写法就换; 还原不了就保留打码原文 (进打码待审).
    ``fields`` 限定可换的字段. 换来源后该字段原来的还原判定指向旧文本, 从返回的判定列表里去掉; ``clean_title`` 对候选标题先做一遍与取值时相同的清洗 (标题清洗词表), 再比对与采用; 找不到干净来源的字段原样保留. 先找同语言的候选 (整条链), 找不到才轮到中文译文候选 (无从逐字比对, 字数不得少于原值去掉打码后的 0.6 倍).
    """
    remaining = list(unmasked)
    swaps: list[SourceSwap] = []
    for field in fields:
        value = _field_value(meta, field)
        if not value:
            continue
        own = meta.field_sources.get(field)
        record = next((item for item in remaining if item.field is field), None)
        if not _needs_swap(value, record):
            continue
        keys = [key for key in candidates.get(field, ()) if base_site(key) not in _NOT_A_SOURCE]
        # 两轮: 先在整条链上找与原值同语言、逐字对齐的候选; 都没有才看中文译文 (无从逐字比对, 只要求不明显短于原值).
        for translated in (False, True):
            picked: tuple[str, str] | None = None
            for key in keys:
                snapshot = raw.get(key)
                text = snapshot.get(str(field)) if snapshot is not None else None
                if field is MetadataField.PLOT and isinstance(text, str):
                    text = strip_promo_boilerplate(text)  # (fork) 快照里是原文, 与取值同口径
                if key == own or not isinstance(text, str) or not text.strip():
                    continue
                if field is MetadataField.TITLE:
                    text = clean_title(text)
                if has_mask(text):
                    continue
                if _is_translation(value, text) is not translated:
                    continue
                if translated:
                    if not _translation_long_enough(value, text):
                        continue
                elif not aligns_with_masked(value, text):
                    continue
                if accept(field, text):
                    picked = (key, text)
                    break
            if picked is not None:
                key, text = picked
                set_field_value(meta, field, text)
                meta.field_sources[str(field)] = key
                remaining = [item for item in remaining if item.field is not field]
                swaps.append(SourceSwap(field=field, original=own or "", replacement=key, value=text))
                break
    return remaining, swaps
