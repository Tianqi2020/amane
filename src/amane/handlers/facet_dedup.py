"""分类重名查重: 比对键相同的自动合并 (``facet_dedup.auto_merge`` 关闭时进审核页), 其余按规则候选与大模型分组, 把握高的自动合并, 其余进审核.

大模型只做「哪些名字是同一个」的判断, 不改名字; 没有配置大模型时只做确定性合并, 规则候选全部进审核.
大模型分出的组一律进审核页 (旧设置 ``facet_dedup.llm_auto_merge_kinds`` 已停用).
开了标签翻译且目标是中文时, 标签组的标准名取已是目标字形的写法, 都不是就取转换后的写法; VR 固定写法优先于它.
每合并一组就提交 NFO 同步任务, 不在这里直接动文件; 导演的名字不在 NFO 同步范围内 (``NFO_SYNC_KINDS``), 合并导演只改库, NFO 里的旧名等下次重写 NFO 时更新.
写法变体 (平假名 / 片假名 / 罗马字 / 外部读音对得上, 见 ``utils/name_variants.py``) 成组的候选一律进审核, 不自动合并, 演员也一样.
打码写法 (来源站把敏感字打成 ●○ 等, 见 ``aggregate/unmask.py``) 与库里完整写法通配一致的 (等长、没打码的字逐字相同):
词表能把打码唯一还原成库里那个唯一的完整写法时自动合并, 标准名取完整写法; 能对上几个完整写法、词表还原的不是它、或词表定不了但打码夹在字中间的进审核;
打码在开头结尾或挨着空白的 (多是「24人の○○」这类占位) 与只有 × * 的 (多是分隔符) 不提. 演员不做这一步; 关闭 ``unmask.enabled`` 时也不做.
自动查重 (批量刮削之后排的, ``auto_only_key``) 只自动合并比对键相同的: 不调大模型, 打码还原与规则候选一律进审核, 待审只追加不替换.
(fork) 批量刮削之后系列 / 制作商 / 发行商 / 标签另排「只做确定性合并」(``deterministic_only``): 不调大模型, 上面这些不靠大模型的自动合并
(比对键、DMM 系列编号、期号、复合片商、写法变体、打码还原) 照常做; 相近写法 (要大模型) 与差一两个字的候选不找, 留给手动查重; 待审只追加不替换.
比对键之外还有两把键 (``utils/name_variant_key.py``): 日文新字体折成旧字体 (``気/氣/气``)、落单括号当撇号 (``K」S``) 之后相同的,
确定是同一个名字, 自动合并 (演员进审核); 有歧义的新字体 (``芸/藝``) 才相同的进审核. 系列另看 DMM 系列编号 (快照里的 ``series_id``):
同一个编号下的不同写法自动合并 (标准名取 DMM 快照当前给的写法); 编号不同的两个系列不在这些步骤里合并, 也不提相近.
新旧字形相同、但两个系列的片商集合不相交的 (片商不同), 与演员、导演一样进审核; 标签不做新旧字形合并 (标签多是中文译名).
系列名本身有问题的 (片名 / 番号当系列、过短) 只出单名待审作提示, 不挡落盘, 处理动作以后由界面补. 系列、导演、片商、发行商最后再找只差一两个字的写法
(长音、小假名、浊点、一个汉字、末尾数字等), 写明差在哪里, 一律进审核.
系列名开头的「(自定义)」标记 (旧库文件夹 / 旧 NFO 手加) 统一去掉: 没有同名系列的直接改名, 有的并入 (可在审核页撤销); 末尾的句末标点 (。！？) 不算差异.
括号注记写法 (``A（B）`` 与 ``A``) 一定进审核 (大模型没分组也不丢), 只与 ``A`` 成对, 括号里的上级厂牌不拉进来; 系列另有「高相似名字对」候选 (``similar_pairs``).
通配 (○○) 对上几个不同的完整写法且词表定不了的 (多种意思), 逐个完整写法各提一条待审并且不给建议名.
只对上一个完整写法时: 和谐打码 (● × * 等, 没打码的字逐字相同) 直接自动合并; 占位符 (○〇◯) 或遮的是数字的, 要同 DMM 系列编号 (DMM 写法与系列名逐字一致) 且片名都含对应的字才自动合并;
系列的 DMM 编号或片商有冲突的一律不自动 (``mask_auto_verdict``, 依据写进待审 / 合并记录的理由).
演员另有一步: 逐个到 sougouwiki 核对艺名 (``facet_dedup.actor_name_check``), 改成最新艺名并处理重复的演员, 规则见 ``actor_stage_name.py``.
"""

import asyncio
import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from difflib import SequenceMatcher
from itertools import combinations

import structlog

from ..aggregate.actor_dup import profile_evidence
from ..aggregate.maker_composite import NormalizedMakers, parse_composite
from ..aggregate.maker_composite import _key as _composite_key
from ..aggregate.series_gate import SeriesCensus, not_a_series_reason
from ..aggregate.unmask import (
    MAKER_SITES,
    MASK_CHARS,
    STORE_SITES,
    Lexicon,
    UnmaskOptions,
    load_lexicon,
    mask_runs,
    reference_picks,
    unmask_text,
    wildcard_either,
    wildcard_equal,
)
from ..config import HotSettings
from ..crawlers.actor import ActorFetcher, ActorMetadata
from ..crawlers.priority_lock import fetch_as_actor
from ..db.models import FacetDedupSource, FacetDedupStatus, FacetKind
from ..db.repo_types import FacetChange, FacetDedupEntity, FacetGroupDraft, FacetProfile
from ..db.repos.declined_split import split_declined  # (fork)
from ..db.repos.director_align import write_key
from ..db.repository import Repository
from ..enums import Language, MetadataField, SiteName
from ..llm.facet_dedup import DedupItem, FacetGroup, FacetGrouper
from ..net.errors import FailureReason, SourceError
from ..observability import current
from ..parsing import is_vr_tag
from ..parsing.genre_canon import Outcome
from ..utils.glyphs import is_target_glyph, to_target_glyphs
from ..utils.name_key import has_han_or_kana, match_key, strip_custom_marker
from ..utils.name_variant_key import TAIL_PUNCT, decor_key, distinct_kanji, loose_key, near_pairs, variant_key
from ..utils.name_variants import (
    Reading,
    ReadingSource,
    VariantEvidence,
    evidence_reason,
    find_variant_groups,
    has_han,
    has_kana,
    variant_matches,
)
from ..utils.series_name_check import SeriesFilm, series_name_problem
from .actor_scrape import ActorCrawlerFactoryLike
from .actor_stage_name import StageNameUpdater, body_of
from .facet_official_ids import settle_pending  # (fork)
from .genre_canon import GenreCanonService, tag_target
from .models import FacetDedupPayload, FacetDedupResult
from .nfo_follow import follow_nfo
from .protocol import TaskHandler, TaskResult
from .series_mask_naming import decide_name
from .series_official_names import official_name_matches  # (fork)
from .series_overlap import overlapping_series  # (fork)

logger = structlog.get_logger()

__all__ = [
    "FacetDedupHandler",
    "MaskMatch",
    "MaskVerdict",
    "mask_auto_verdict",
    "mask_candidates",
    "paren_note_pairs",
    "rule_candidates",
    "similar_pairs",
]

_BATCH = 300
_NAME_OVERHEAD = 25
"""补送批里每个名字的固定开销 (字数估算, 见 ``_name_cost``)."""
_BATCH_CHARS = 12000
"""补送那一轮每批名字 (含附带片名) 的总字数上限, 与主批 (300 个名字) 的体量相当."""
_LLM_DISTINCT = "大模型判定不同"
_MIN_AFFIX = 3
_MAX_CANDIDATE = 8
"""规则候选一组最多这么多个名字; 更多的前后缀撞车太含糊, 留给大模型从整份名单里判断."""
_YEAR_KINDS = frozenset({FacetKind.STUDIO, FacetKind.PUBLISHER, FacetKind.SERIES, FacetKind.TAG})
_YEAR_SUFFIX = re.compile(r"^(?P<base>.+?)(?:[\s\u3000\-－‐‑–—_・/:：]+|(?<=\D))(?P<year>\d{4})年?$")
_YEAR_MIDDLE = re.compile(r"^(?P<head>.*?\S)[\s\u3000]+(?P<year>\d{4})年?[\s\u3000]+(?P<tail>\S.*)$")
_SERIAL_TAIL = re.compile(r"^(?P<base>.*[A-Za-z]{3,})(?P<serial>0\d{1,2})$")
"""标签末尾的期号: 英文部分至少 3 个字母, 序号带前导 0 (``StaffPicks03``). 不带前导 0 的数字 (``Over30`` / ``Over40`` 的年龄) 多半是不同的含义, 不并."""
_SERIAL_PLAIN = re.compile(r"^(?P<base>.*[A-Za-z]{3,})(?P<serial>[1-9]\d)$")
"""同宽度、不带前导 0 的两位期号 (``StaffPicks12``): 单独出现时不认, 只有同一前缀下已有带前导 0 的期号 (``StaffPicks03``) 时才算同一组."""
_COUNT_TAIL = re.compile(r"\d+[^\d\s]{1,3}$")
_YEAR_RANGE_TAIL = re.compile(r"\d{4}\s*[\-－‐‑–—~～]\s*\d{4}年?$")
_MIN_YEAR_BASE = 2
_FIRST_YEAR = 1980


def split_year_suffix(name: str, *, now_year: int | None = None) -> tuple[str, int] | None:
    """名字末尾的年份: ``AV OPEN 2014`` -> (``AV OPEN``, 2014). 年份是 4 位数字, 1980 到当年 +1, 前面可有空格 / 全角空格 / ``-`` 等分隔符
    (也可直接跟在非数字字符后), 后面可带一个「年」; 去掉年份后剩下的太短 (少于 2 个字符) 或末尾是别的数字 (``vol.2``、``20連発``) 的不算."""
    match = _YEAR_SUFFIX.match(name.strip())
    if match is None:
        return None
    year, base = int(match["year"]), match["base"].strip()
    if not _FIRST_YEAR <= year <= (now_year or datetime.now(UTC).year) + 1 or len(base) < _MIN_YEAR_BASE:
        return None
    if base[-1].isdigit() or _COUNT_TAIL.search(base) or _YEAR_RANGE_TAIL.search(name.strip()):
        return None  # ``Best 2015-2018`` / ``2015-2018`` 是区间, ``vol.2 2014`` 末尾是别的数字, ``20連発2014`` 是数量词
    return base, year


def split_serial_tag(name: str, exclude: Collection[str] = (), *, plain: bool = False) -> tuple[str, int] | None:
    """标签末尾带前导 0 的期号: ``StaffPicks03`` -> (``StaffPicks``, 3). 前缀 (比对时忽略大小写) 在 ``exclude`` 里的不拆.

    ``plain=True`` 时改认同宽度、不带前导 0 的两位期号 (``StaffPicks12`` -> (``StaffPicks``, 12)); 调用方只在同一前缀下已有带前导 0 的期号时才采用."""
    match = (_SERIAL_PLAIN if plain else _SERIAL_TAIL).match(name.strip())
    if match is None:
        return None
    base = match["base"]
    if base.casefold() in {e.casefold() for e in exclude}:
        return None
    return base, int(match["serial"])


def split_event_token(
    name: str, *, kind: FacetKind, now_year: int | None = None, serial_exclude: Collection[str] = ()
) -> tuple[str, int] | None:
    """活动 / 评奖类名字里的期号: 去掉它剩下的是同一个名字 (``AV OPEN 2014 中级`` / ``AV OPEN 2016 中级`` 同为 ``AV OPEN 中级``).

    ① 末尾年份 (``split_year_suffix``); ② 夹在中间、两侧都有空白的 4 位年份 (``AV OPEN 2015 企画部门``); ③ 只有标签才认: 紧跟在英文字母后的
    带前导 0 的末尾序号 (``StaffPicks03`` / ``StaffPicks06`` 同为 ``StaffPicks``, 英文部分至少 3 个字母; ``Over30`` / ``Over40`` 不带前导 0, 不并;
    同前缀已有带前导 0 的期号时, ``StaffPicks12`` 这类不带 0 的两位期号由 ``_merge_year_suffix`` 并进同一组;
    前缀在 ``serial_exclude`` 里的也不并, 见 ``split_serial_tag``). 返回 (去掉期号后的名字, 期号)."""
    year_now = (now_year or datetime.now(UTC).year) + 1
    text = name.strip()
    suffix = split_year_suffix(text, now_year=now_year)
    if suffix is not None:
        return suffix
    middle = _YEAR_MIDDLE.match(text)
    if middle is not None:
        year = int(middle["year"])
        head, tail = middle["head"].strip(), middle["tail"].strip()
        if _FIRST_YEAR <= year <= year_now and len(head) >= _MIN_YEAR_BASE and not head[-1].isdigit():
            return f"{head} {tail}", year
    if kind == FacetKind.TAG:
        return split_serial_tag(text, serial_exclude)
    return None


_DECOR_KINDS = frozenset({FacetKind.DIRECTOR, FacetKind.STUDIO, FacetKind.PUBLISHER})
"""只差装饰符号 (☆ ★ ♪ 等) 的写法直接合并的分类; 演员与标签不做 (演员同名可能是不同的人, 标签的符号有时是类别名的一部分),
系列也不做 (带 ★ 的常是另一个系列, 归 DMM 编号 / 相近写法步骤判)."""
_KANA_NOTE = re.compile(r"^[ぁ-ゖァ-ヺーヽヾ]+$")
"""括号里只有假名: 读音注释 (「X（エックス）」), 不是上级厂牌."""
_MAX_VARIANT_GROUP = 8

_NEAR_KINDS = frozenset({FacetKind.SERIES, FacetKind.DIRECTOR, FacetKind.STUDIO, FacetKind.PUBLISHER})
"""最后再找只差一两个字的写法的分类; 演员与标签不做 (演员有读音与艺名核对, 标签有类别表)."""
_PAREN = re.compile(r"^(.+)\((.+)\)$")
_NAME_CHECK_SITE = SiteName.SOUGOUWIKI
_NAME_CHECK_TTL = timedelta(days=30)
"""sougouwiki 快照超过这么久才再核对."""
_NAME_CHECK_MAX_FAILURES = 5
"""连续这么多个演员请求失败就停止核对 (站点不可达时不逐个等超时)."""
_LOOKUP_MISS_REASONS = frozenset({FailureReason.NOT_FOUND, FailureReason.NO_USABLE_METADATA})


def _is_target_glyph(name: str, target: Language | None) -> bool:
    return target is None or is_target_glyph(name, target)


def _maker_key(text: str) -> str:
    return _composite_key(text)


def _ranked(
    entities: Sequence[FacetDedupEntity],
    hint: str | None = None,
    *,
    kind: FacetKind | None = None,
    glyph_target: Language | None = None,
) -> list[FacetDedupEntity]:
    """影片数多的在前, 打平先看 ``hint`` (大模型建议的标准名), 再看 id.

    标签的 VR 例外: 组内有 ``VR_TAGS`` 里的写法时它排最前 (VR 判定要求标签整体等于该词表).
    其次 ``glyph_target`` 非空 (标签翻译目标是中文) 时, 已是目标字形的写法排在不是的前面.
    """
    is_tag = kind == FacetKind.TAG
    return sorted(
        entities,
        key=lambda e: (
            is_tag and not is_vr_tag(e.name),
            is_tag and not _is_target_glyph(e.name, glyph_target),
            any(c in e.name for c in MASK_CHARS),  # 打码 / 通配写法排后: 标准名不取它
            -e.count,
            e.name != hint,
            e.id,
        ),
    )


def paren_note_pairs(entities: Sequence[FacetDedupEntity]) -> list[frozenset[str]]:
    """``A(B)`` 写法与同名的 ``A`` (括号前的部分) 成对: 括号里多是上级厂牌 / 发行渠道 / 读音注记 (「ゴールドバグ（バミューダ/妄想族）」与「ゴールドバグ」).

    只取 ``{A(B), A}``, 不带 ``B``: ``B`` 常是另一个独立的上级厂牌, 并进来会把两家并成一家 (规则候选 ``rule_candidates`` 里的三名组留给大模型判断)."""
    by_key: dict[str, list[FacetDedupEntity]] = {}
    for entity in entities:
        if entity.match_key:
            by_key.setdefault(entity.match_key, []).append(entity)
    found: set[frozenset[str]] = set()
    for entity in entities:
        parsed = _PAREN.match(entity.match_key)
        if parsed is None:
            continue
        base = [other.name for other in by_key.get(parsed.group(1), []) if other.id != entity.id]
        if base:
            found.add(frozenset({entity.name, *base}))
    return sorted(found, key=sorted)


_SIM_GRAM = 3
_SIM_MAX_BUCKET = 25
"""出现在这么多个键以上的 3 字片段 (「中出し」「痴漢」) 太常见, 不拿来找相似对."""
_SIM_MIN_LEN = 8
"""短于这个长度的键不做相似对 (两三个词的短名字差一个词就是另一个系列)."""


def similar_pairs(entities: Sequence[FacetDedupEntity], studios: Mapping[str, set[str]]) -> list[frozenset[str]]:
    """高相似的名字对 (系列用): 前缀 / 后缀规则抓不到的「中间多了几个字」「中间少了一段」.

    比对键上用最长公共块与匹配字数判: ① 短的那个整体是长的那个的子序列 (「乳首こねくり性交」⊂「乳首をず〜っとこねくりっ放し性交」),
    且短键至少 8 个字、最长公共块至少 8 个字或两个系列有共同片商 (两边都有片商且不相交的对一律不提); ② 匹配字数占短键 70% 以上、最长公共块至少 6 个字, 且有共同片商.
    要求两个系列在库里有共同片商是为了挡掉不同厂家的同类标题; 片商为空的系列只走 ① 的前一半."""
    by_key: dict[str, list[FacetDedupEntity]] = {}
    for entity in entities:
        if len(entity.match_key) >= _SIM_MIN_LEN:
            by_key.setdefault(entity.match_key, []).append(entity)
    index: dict[str, set[str]] = defaultdict(set)
    for key in by_key:
        for start in range(len(key) - _SIM_GRAM + 1):
            index[key[start : start + _SIM_GRAM]].add(key)
    shared: set[tuple[str, str]] = set()
    for keys in index.values():
        if len(keys) > _SIM_MAX_BUCKET:
            continue
        ordered = sorted(keys)
        shared.update((a, b) for i, a in enumerate(ordered) for b in ordered[i + 1 :])
    pairs: list[frozenset[str]] = []
    for first, second in sorted(shared):
        short = min(len(first), len(second))
        matcher = SequenceMatcher(None, first, second, autojunk=False)
        blocks = matcher.get_matching_blocks()
        matched = sum(b.size for b in blocks)
        longest = max(b.size for b in blocks)
        names_a = {e.name for e in by_key[first]}
        names_b = {e.name for e in by_key[second]}
        studios_a = set().union(*(studios.get(x, set()) for x in names_a))
        studios_b = set().union(*(studios.get(y, set()) for y in names_b))
        if studios_a and studios_b and not (studios_a & studios_b):
            continue  # 两边都有片商且完全不同 (Attackers 的「奴隷オークション」与 MOODYZ 的「最高級奴隷オークション」): 是两家的系列
        common = bool(studios_a & studios_b)
        if any(op == "replace" and i2 - i1 >= 2 and j2 - j1 >= 2 for op, i1, i2, j1, j2 in matcher.get_opcodes()):
            continue  # 两边各换了一段 (復讐 / 脅迫スイートルーム): 是并列的不同系列, 不是同一个名字的长短写法
        if wildcard_either(first, second):
            continue  # 通配与具体名 (○○ / 町内) 归打码通配那一步
        subsequence = matched == short
        if (subsequence and (longest >= _SIM_MIN_LEN or common)) or (
            common and matched >= 0.7 * short and longest >= 6
        ):
            pairs.append(frozenset(names_a | names_b))
    return pairs


def rule_candidates(
    entities: Sequence[FacetDedupEntity], studios: Mapping[str, set[str]] | None = None
) -> list[frozenset[str]]:
    """规则候选: ``A(B)`` 拆开后与别的实体键相等的, 以及短键是长键前缀或后缀的 (短键至少 3 个字符);
    给了 ``studios`` (系列名 → 片商集合, 系列查重才有) 时再加高相似的名字对 (``similar_pairs``)."""
    by_key: dict[str, list[FacetDedupEntity]] = {}
    for entity in entities:
        if entity.match_key:
            by_key.setdefault(entity.match_key, []).append(entity)
    found: set[frozenset[str]] = set()
    for entity in entities:
        parsed = _PAREN.match(entity.match_key)
        if parsed is None:
            continue
        group = {entity.name}
        for part in parsed.groups():
            group.update(other.name for other in by_key.get(part, []) if other.id != entity.id)
        if len(group) >= 2:
            found.add(frozenset(group))
    keys = sorted(by_key, key=len)
    for index, short in enumerate(keys):
        if len(short) < _MIN_AFFIX:
            continue
        group = {entity.name for entity in by_key[short]}
        for long in keys[index + 1 :]:
            if len(long) > len(short) and (long.startswith(short) or long.endswith(short)):
                group.update(entity.name for entity in by_key[long])
        if 2 <= len(group) <= _MAX_CANDIDATE:
            found.add(frozenset(group))
    if studios is not None:
        found.update(group for group in similar_pairs(entities, studios) if len(group) <= _MAX_CANDIDATE)
    return sorted(found, key=sorted)


_SEPARATOR_MASKS = frozenset("×*")
"""只由这两个字组成的打码段多半是分隔符或品牌写法 (「美脚×競泳水着」), 词表认不出时不当打码提."""


def _used_by_another_film(census: SeriesCensus, name: str, films: Sequence[SeriesFilm]) -> bool:
    """(fork, Q331) 系列闸 (清单 A-21) 认它是系列: 库外另有作品 (来源站系列页列出的) 用这个系列名, 且过得了系列闸."""
    own = {film.number.upper() for film in films}
    listed = any(n.upper() not in own for n in census.films.get(match_key(name), {}))
    return listed and all(
        not_a_series_reason(name, titles=[film.title], tags=[], census=census, number=film.number) is None
        for film in films
    )


@dataclass(frozen=True)
class MaskMatch:
    """一个打码写法与库里通配一致的完整写法. ``auto`` 为真: 词表唯一还原成的就是那唯一的完整写法, 可以自动合并."""

    masked: frozenset[str]
    """比对键相同的打码写法 (实体名)."""
    full: frozenset[str]
    """通配一致的完整写法 (实体名, 可能来自几个比对键)."""
    auto: bool
    reason: str
    ambiguous: bool = False
    """打码 / 通配写法能对上几个不同的完整写法且词表定不了: 不给建议名, 一个完整写法一条."""
    quiet: bool = False
    """打码在开头 / 结尾或挨着空白 (「○○キャンプNTR」「デカ尻○○」多是占位写法): 只有满足自动合并条件 (同 DMM 系列编号或共同片商且无冲突) 才提, 否则不提 (不增加待审)."""
    conditional: bool = False
    """只对上一个完整写法, 但打码是占位符 (○〇◯, 代表可变部分) 或遮的是数字 (「●本番」对「3本番」), 不能只凭写法定: 要同 DMM 系列编号
    (DMM 写法与系列名逐字一致) 且片名都含对应的字、没有编号 / 片商冲突时才自动合并 (``mask_auto_verdict``), 否则待审."""


PLACEHOLDER_CHARS = frozenset("○〇◯")
"""占位符: 旧文件夹或 DMM 用它代表系列名里可变的部分 (「○○キャンプNTR」「デカ尻○○」); 其余 MASK_CHARS 是和谐打码 (女子●生 = 校)."""


def _masked_positions(key: str) -> list[int]:
    return [i for i, ch in enumerate(key) if ch in MASK_CHARS]


def _inner_masks(name: str) -> bool:
    """每段打码两侧都紧挨着字 (不在开头结尾、不挨空白或标点), 且不只是 × * 分隔符."""
    runs = mask_runs(name)
    return bool(runs) and all(
        s > 0
        and e < len(name)
        and name[s - 1].isalnum()
        and name[e].isalnum()
        and not set(name[s:e]) <= _SEPARATOR_MASKS
        for s, e in runs
    )


def mask_candidates(
    entities: Sequence[FacetDedupEntity], options: UnmaskOptions, lexicon: Lexicon | None = None
) -> list[MaskMatch]:
    """打码写法与库里完整写法通配一致的组. 规则见模块说明; r18dev 全库系列名实测 (12-11) 见 ``docs/dev/task-system.md``."""
    lex = lexicon or load_lexicon()
    by_key: dict[str, list[FacetDedupEntity]] = {}
    for entity in entities:
        if entity.match_key:
            by_key.setdefault(entity.match_key, []).append(entity)
    full_by_len: dict[int, list[str]] = {}
    for key in by_key:
        if not any(ch in MASK_CHARS for ch in key):
            full_by_len.setdefault(len(key), []).append(key)
    found: list[MaskMatch] = []
    for key in sorted(by_key):
        if not any(ch in MASK_CHARS for ch in key):
            continue
        fulls = sorted(f for f in full_by_len.get(len(key), []) if wildcard_equal(key, f))
        if not fulls:
            continue
        name = max(by_key[key], key=lambda e: (e.count, -e.id)).name
        restored, spans = unmask_text(name, {}, options, lex)
        # 分类名只拿词表选出的字当匹配键 (不是填值), 作参考的选字也算 (Q406)
        restored, settled = reference_picks(restored, spans)
        lexicon_key = match_key(restored) if settled else None
        masked = frozenset(e.name for e in by_key[key])
        if lexicon_key is not None and fulls == [lexicon_key]:
            full = frozenset(e.name for e in by_key[lexicon_key])
            found.append(MaskMatch(masked, full, True, f"打码写法按词表还原为「{restored}」, 与已有写法一致"))
            continue
        if lexicon_key in fulls:
            reason = f"打码处按词表是「{restored}」, 但能对上的完整写法不止一个, 需要人工确认"
        elif _inner_masks(name):
            reason = (
                f"打码处按词表是「{restored}」, 与已有的完整写法不同, 需要人工确认"
                if lexicon_key is not None
                else "打码写法与已有的完整写法对得上 (没打码的字都相同), 需要人工确认"
            )
            if len(fulls) > 1:
                # 通配 (○○ 多是旧文件夹的占位写法) 对上几个不同的完整写法 (CA / 人妻 是两个子系列), 词表也定不了: 多种意思.
                # 逐个完整写法各提一条, 不给建议名 (整组批准会把几个子系列并成一个); 要不要并、并进哪个由人定.
                for single in fulls:
                    pair = frozenset(e.name for e in by_key[single])
                    if len(masked) + len(pair) <= _MAX_CANDIDATE:
                        found.append(
                            MaskMatch(
                                masked,
                                pair,
                                False,
                                f"{reason}; 这个写法能对上 {len(fulls)} 个不同的完整写法 (多种意思), 不给建议, 并进哪个要人工定",
                                ambiguous=True,
                            )
                        )
                continue
            if len(fulls) == 1 and lexicon_key is None:
                # 词表对打码处没有结论, 但库里只有一个完整写法对得上 (没打码的字逐字相同): 和谐打码 (● × * 等) 视为同一个名字, 自动合并;
                # 占位符 (○〇◯) 或遮的是数字的 (「●本番」可能是 3 也可能是 5) 要有同系列 / 同片商佐证 (``mask_auto_ok``).
                full_key = fulls[0]
                positions = _masked_positions(key)
                placeholder = any(key[i] in PLACEHOLDER_CHARS for i in positions)
                digits = all(full_key[i].isdigit() for i in positions)
                full = frozenset(e.name for e in by_key[full_key])
                if len(masked) + len(full) <= _MAX_CANDIDATE:
                    if placeholder or digits:
                        kind_note = "占位符 (○ 代表可变部分)" if placeholder else "遮的是数字"
                        found.append(
                            MaskMatch(
                                masked,
                                full,
                                False,
                                f"打码写法只对上一个完整写法, 但{kind_note}, 要同 DMM 系列编号 (DMM 写法与系列名逐字一致) 且片名都含对应的字才自动合并, 现在没有这样的佐证, 需要人工确认",
                                conditional=True,
                            )
                        )
                    else:
                        found.append(
                            MaskMatch(
                                masked,
                                full,
                                True,
                                "和谐打码只对上一个完整写法, 没打码的字逐字相同, 按词表之外的规则判为同一个名字",
                            )
                        )
                continue
        elif len(fulls) == 1 and lexicon_key is None:
            # 打码在开头 / 结尾或挨着空白: 只对上一个完整写法时, 有同系列 / 同片商佐证才提 (``quiet``), 对上多个的不提.
            positions = _masked_positions(key)
            if all(key[i] in _SEPARATOR_MASKS for i in positions):
                continue
            full = frozenset(e.name for e in by_key[fulls[0]])
            if len(masked) + len(full) <= _MAX_CANDIDATE:
                found.append(
                    MaskMatch(
                        masked,
                        full,
                        False,
                        "打码写法只对上一个完整写法, 占位符在开头 / 结尾, 要同 DMM 系列编号 (DMM 写法与系列名逐字一致) 且片名都含对应的字才自动合并",
                        quiet=True,
                        conditional=True,
                    )
                )
            continue
        else:
            continue
        full = frozenset(e.name for f in fulls for e in by_key[f])
        if len(masked) + len(full) <= _MAX_CANDIDATE:
            found.append(MaskMatch(masked, full, False, reason))
    return found


OFFICIAL_SERIES_SITES: frozenset[str] = frozenset(
    str(site)
    for site in (*STORE_SITES, *MAKER_SITES, SiteName.WAYBACK_DMM, SiteName.WAYBACK_OFFICIAL, SiteName.WAYBACK_MGSTAGE)
)
"""官方来源 (DMM / r18dev 是 DMM 镜像 / MGS / 片商官网, 含网页存档): 它们给出的系列名按真系列算; javdb / javbus 等第三方站推断的不算."""


async def load_series_ids(
    repo: Repository,
) -> tuple[dict[str, set[str]], dict[str, set[str]], dict[str, set[str]]]:
    """系列名 → DMM 系列编号 / DMM 编号 → DMM 当前写法 / 只靠通配得到的编号. 快照里的系列名与库里的系列名 ``variant_key`` 相同时, 才把它的编号算给库里这个系列."""
    series_ids: dict[str, set[str]] = {}
    dmm_names: dict[str, set[str]] = {}
    wildcard_ids: dict[str, set[str]] = {}
    exact: set[tuple[str, str]] = set()
    wildcard: set[tuple[str, str]] = set()
    for series, site, site_name, site_id in await repo.list_series_site_ids():
        if variant_key(site_name) == variant_key(series):
            exact.add((series, site_id))
        elif wildcard_either(match_key(site_name), match_key(series)):
            # 通配也算: DMM 自己把系列名打码 (「○○キャンプNTR」), 库里按文件夹写成具体名 (「町内キャンプNTR」), 编号仍是同一个;
            # 但这只说明它们同属 DMM 的一个系列名 (○○ 可以是 CA 也可以是 人妻), 单靠它不是同一个系列的铁证, 记在 ``wildcard_ids``.
            wildcard.add((series, site_id))
        else:
            continue
        series_ids.setdefault(series, set()).add(site_id)
        if site == "dmm":
            dmm_names.setdefault(site_id, set()).add(site_name)
    for series, site_id in wildcard - exact:
        wildcard_ids.setdefault(series, set()).add(site_id)
    return series_ids, dmm_names, wildcard_ids


_LINK_RANK = {"exact": 0, "mask": 1, "contain": 2}
_LINK_TEXT = {"exact": "与 DMM 写法一致", "mask": "DMM 写法是它的打码写法", "contain": "DMM 写法是它的一部分"}


def series_id_link(series: str, site_name: str) -> str | None:
    """库里的系列名与 DMM 快照里的系列名是什么关系 (拿 DMM 编号算给这个系列的依据); 毫无关系为 ``None``.

    - ``exact``: ``variant_key`` 相同 (DMM 写法与系列名逐字一致).
    - ``mask``: 一方是另一方的通配写法 (DMM 把系列名打码成「○○キャンプNTR」, 库里按文件夹写成「町内キャンプNTR」).
    - ``contain``: 一方是另一方的前缀 / 后缀 (DMM 写「BDSM」, 库里写「BDSM 緊縛×拘束具×人体固定」), 短的至少 ``_MIN_AFFIX`` 个字符.
    名字差得很远的 (只凭少数联动片的编号) 三种都不是, 不算同一个 DMM 系列."""
    if variant_key(site_name) == variant_key(series):
        return "exact"
    site_key, series_key = match_key(site_name), match_key(series)
    if wildcard_either(site_key, series_key):
        return "mask"
    short, long = sorted((site_key, series_key), key=len)
    if len(short) >= _MIN_AFFIX and len(long) > len(short) and (long.startswith(short) or long.endswith(short)):
        return "contain"
    return None


async def load_series_id_links(repo: Repository) -> dict[str, dict[str, str]]:
    """系列名 → {DMM 系列编号: 名字关系 (``series_id_link``, 同一个编号取最强的)}, 编号取自这个系列自己的影片快照."""
    links: dict[str, dict[str, str]] = {}
    for series, _site, site_name, site_id in await repo.list_series_site_ids():
        link = series_id_link(series, site_name)
        if link is None:
            continue
        have = links.setdefault(series, {}).get(site_id)
        if have is None or _LINK_RANK[link] < _LINK_RANK[have]:
            links[series][site_id] = link
    return links


@dataclass(frozen=True)
class MaskVerdict:
    """一组打码写法能不能自动合并: ``auto``; ``conflict`` 是挡住自动合并的原因 (编号 / 片商冲突), ``evidence`` 是条件型靠什么放行."""

    auto: bool
    conflict: str = ""
    evidence: str = ""


@dataclass(frozen=True)
class SeriesEvidence:
    """系列打码合并的判定依据 (只有系列查重才有; 别的分类全空)."""

    ids: Mapping[str, set[str]] = field(default_factory=dict)
    """系列名 → DMM 系列编号 (含只靠通配得到的)."""
    wildcard_ids: Mapping[str, set[str]] = field(default_factory=dict)
    """系列名 → 其中只靠「DMM 写法是它的通配写法」得到的编号 (不是 DMM 写法与它逐字一致): 循环证据, 不当放行依据."""
    studios: Mapping[str, set[str]] = field(default_factory=dict)
    titles: Mapping[str, Sequence[str]] = field(default_factory=dict)
    """系列名 → 它下面每部影片的片名."""


async def load_series_evidence(repo: Repository) -> tuple[SeriesEvidence, dict[str, set[str]]]:
    """系列的编号 / 片商 / 片名; 第二项是 DMM 编号 → DMM 当前写法 (查重自己用)."""
    series_ids, dmm_names, wildcard_ids = await load_series_ids(repo)
    films = await repo.list_series_title_films()
    return (
        SeriesEvidence(
            series_ids,
            wildcard_ids,
            await repo.list_series_studios(),
            {name: [title for _n, title, _a in rows] for name, rows in films.items()},
        ),
        dmm_names,
    )


def _mask_segments(masked_key: str, full_key: str) -> list[str]:
    """打码处在完整写法里对应的各段 (``彼女の○○さん`` 对 ``彼女の同僚さん`` 得到 ``同僚``)."""
    out: list[str] = []
    begin: int | None = None
    for index, ch in enumerate([*masked_key, ""]):
        if ch in MASK_CHARS:
            begin = index if begin is None else begin
        elif begin is not None:
            out.append(full_key[begin:index])
            begin = None
    return out


def _titles_carry_segments(match: MaskMatch, titles: Mapping[str, Sequence[str]]) -> bool:
    """打码写法下每部片的片名都含「把打码换成完整写法的那一段」: 占位符 / 遮数字能放行的核对 (名字差一段的片名里应该真有这一段)."""
    full_keys = [match_key(n) for n in match.full]
    seen = False
    for masked in match.masked:
        masked_key = match_key(masked)
        fulls = [k for k in full_keys if len(k) == len(masked_key)]
        if not fulls:
            return False
        segments = _mask_segments(masked_key, fulls[0])
        for title in titles.get(masked, ()):
            seen = True
            key = match_key(title)
            if not all(seg and seg in key for seg in segments):
                return False
    return seen


def mask_auto_verdict(match: MaskMatch, names: Sequence[str], evidence: SeriesEvidence | None = None) -> MaskVerdict:
    """``MaskMatch`` 加上系列的 DMM 编号、片商与片名后, 能不能自动合并 (系列查重才有这些; 别的分类 ``evidence`` 为空).

    - 有编号冲突 (两个名字各有 DMM 系列编号且没有相同的) 或片商冲突 (片商集合不相交): 不自动合并, 说明写进理由 (与 ``_id_conflict`` / ``_studio_conflict`` 同口径).
    - ``match.auto`` (词表唯一还原 / 和谐打码只对上一个完整写法): 没有冲突就自动合并.
    - ``match.conditional`` (占位符 ○ / 遮数字) 要同时满足: 两边有同一个 DMM 系列编号, 且这个编号是 DMM 写法与系列名逐字一致得来的
      (排除 ``wildcard_ids``: 靠通配得到的编号只是 ○○ 与具体名对上, 是循环证据); 打码写法下每部片的片名都含打码处对应的那一段 (``_titles_carry_segments``).
      共同片商不能单独放行.
    - 对上几个完整写法的 (``ambiguous``) 一律不自动."""
    if match.ambiguous:
        return MaskVerdict(False)
    ev = evidence or SeriesEvidence()
    ids = [ev.ids[n] for n in names if ev.ids.get(n)]
    studios = [ev.studios[n] for n in names if ev.studios.get(n)]
    if any(not (a & b) for i, a in enumerate(ids) for b in ids[i + 1 :]):
        return MaskVerdict(False, conflict="两个写法的 DMM 系列编号不同")
    if any(not (a & b) for i, a in enumerate(studios) for b in studios[i + 1 :]):
        return MaskVerdict(False, conflict="两个写法下的片商没有交集")
    if match.auto:
        return MaskVerdict(True)
    if not match.conditional:
        return MaskVerdict(False)

    def exact(group: frozenset[str]) -> set[str]:
        return set().union(*(ev.ids.get(n, set()) - ev.wildcard_ids.get(n, set()) for n in group))

    shared = exact(match.masked) & exact(match.full)
    if not shared:
        return MaskVerdict(False)
    if not _titles_carry_segments(match, ev.titles):
        return MaskVerdict(False, conflict="打码写法下有影片的片名里没有打码处对应的那一段")
    return MaskVerdict(
        True,
        evidence=f"同一个 DMM 系列编号 {'、'.join(sorted(shared))} (DMM 写法与系列名逐字一致), 且每部片的片名都含打码处对应的字",
    )


_STATE_NOT_SENT = "not_sent"
_STATE_FAILED = "failed"
_STATE_SILENT = "silent"
_STATE_TWICE = "twice"
_STATE_AUTO_OFF = "auto_off"
_STATE_LOWCONF = "lowconf"
_STATE_SHARED = "shared"
_STATE_UNSURE = "unsure"
_STATE_REASON = {
    _STATE_UNSURE: "名字相近, 大模型表示拿不准 (模型理由: {}), 需要人工确认",
    _STATE_NOT_SENT: "名字相近, 没有送大模型 (没配大模型或这次是自动查重), 需要人工确认",
    _STATE_FAILED: "名字相近, 送大模型但这一批请求失败 / 答复无法解析, 需要人工确认",
    _STATE_SILENT: "名字相近, 大模型没给结论 (没成组也没判不同), 需要人工确认",
    _STATE_TWICE: "名字相近, 大模型两次都没给结论 (主批一次、补送一次), 需要人工确认",
    _STATE_AUTO_OFF: "名字相近, 大模型判不同, 但自动合并 / 判定已关闭, 需要人工确认 (模型理由: {})",
    _STATE_LOWCONF: "名字相近, 大模型判不同但把握不足 ({}), 需要人工确认 (模型理由: {})",
    _STATE_SHARED: "名字相近, 大模型判不同, 但两边有相同的 DMM 系列编号 ({}), 需要人工确认 (模型理由: {})",
}
MODEL_FAILED_REASON = _STATE_REASON[_STATE_FAILED]
"""(12-21 审计 P7) 待审理由: 送了大模型但请求失败 / 答复无法解析. ``scheduler/auto_dedup_retry.py`` 据此在模型可用时自动重判."""
_UNDECIDED_STATES = frozenset({_STATE_SILENT, _STATE_TWICE, _STATE_LOWCONF, _STATE_UNSURE})
"""问过大模型却没有结论的状态: 进审核页 (来源 ``llm_undecided``), 但不挡落盘."""


def _names_empty(names: Sequence[str], counts: Mapping[str, int]) -> bool:
    """(fork) 待审里有名字记着 0 部影片 (没记数的不算)."""
    return any(counts.get(name) == 0 for name in names)


def _answered(group: frozenset[str], answer: Sequence[FacetGroup]) -> bool:
    """大模型对这组候选有回答: 判成同一个 (答复里有一组与它重叠两个以上名字) 或明确判不同 (``different`` 项正是这一组)."""
    return any(
        (g.different and frozenset(g.names) == group)
        or (not g.different and len(group & set(g.names)) >= 2)  # 成组或明确拿不准 (undecided) 都算回答
        for g in answer
    )


def _different_last(answer: Sequence[FacetGroup]) -> list[FacetGroup]:
    """先处理成组的、后处理判不同的 (同一份答复里不会既判同一个又判不同)."""
    return [g for g in answer if not g.different] + [g for g in answer if g.different]


class _Run:
    """一次查重的累计: 结果计数、待审草稿与要同步 NFO 的改名."""

    def __init__(
        self,
        kind: FacetKind,
        *,
        auto_only_key: bool = False,
        deterministic_only: bool = False,
        sync_nfo: bool = False,
    ) -> None:
        self.kind = kind
        self.sync_nfo = sync_nfo
        """(fork) 用户发起的才同步媒体库的 NFO (``nfo_follow.py``)."""
        self.auto_only_key = (
            auto_only_key  # (fork) 批量刮削后的自动查重: 只自动合并比对键相同的, 其余一律进待审, 不调大模型
        )
        self.deterministic_only = deterministic_only
        """(fork) 批量刮削后系列 / 制作商 / 发行商 / 标签的自动查重: 不靠大模型的自动合并照做, 不调大模型、不找相近写法."""
        self.result = FacetDedupResult(kind=kind)
        self.pending: list[tuple[FacetGroupDraft, dict[str, int]]] = []
        self.variants: dict[frozenset[str], list[VariantEvidence]] = {}
        """写法变体候选组 → 依据: 这类组一律进人工审核."""
        self.readings: Mapping[str, Sequence[Reading]] = {}
        """汉字名字的外部读音 (复用给大模型组的自动合并前核对)."""
        self.readings_failed = False
        """(fork) 读音没取到 (r18 镜像读不出): 凭读音提过的待审这次看不到, 不能整体替换掉."""
        self.merged: set[str] = set()
        """本次已自动合并掉的名字."""
        self.distinct_groups: set[frozenset[str]] = set()
        """(fork) 本轮判为「不同」的候选组 (编号 / 大模型), 差一两个字的步骤不再提它们."""
        self.group_state: dict[frozenset[str], str] = {}
        self.llm_reasons: dict[frozenset[str], str] = {}
        self.profiles: dict[str, FacetProfile] = {}
        """名字 → 手头证据 (片商 / 厂牌分布、DMM 系列编号、年份), 随名单送大模型."""
        self.group_note: dict[frozenset[str], tuple[str, tuple[str, ...]]] = {}
        """(fork) 大模型判不同却没能记下来的候选组 → (状态, 理由里要填的内容)."""
        self.llm_keep: set[frozenset[str]] = set()
        """(fork) 自动合并 / 判定关闭时, 大模型判不同的候选组 → 模型理由 (进待审时附上)."""
        self.paren_pairs: set[frozenset[str]] = set()
        self.llm_distinct: dict[frozenset[str], str] = {}
        """(fork) 大模型明确判「不是同一个」的候选组 → 记录的依据 (本轮新判的; 依据见 ``_take_llm_distinct``)."""
        self.composite_info: dict[str, tuple[str, str]] = {}
        """(fork) 复合名 → (状态, 内容): conflict = 原值对不上 (内容是原值); ok = 按原值拆完应为 (内容); declined = 用户驳回过."""
        self.settled: set[str] = set()
        """(fork) 取值层口径能确认拆开的复合名 (片商 / 发行商): 不再进大模型 / 相近写法 / 复合名待审, 由 ``_merge_composite_makers`` 处理."""
        self.series_ids: dict[str, set[str]] = {}
        """系列名 → 快照里核对过名字的 DMM 系列编号 (只有系列查重才有)."""
        self.dmm_names: dict[str, set[str]] = {}
        """DMM 系列编号 → DMM 快照当前给的系列写法 (核对过是库里的某个系列)."""
        self.wildcard_ids: dict[str, set[str]] = {}
        """系列名 → 其中只靠「DMM 快照名是库里名字的通配写法」才得到的编号 (不是名字相同): 只能说明同属一个 DMM 系列名, 不是同一个系列的铁证."""
        self.id_links: dict[str, dict[str, str]] = {}
        """系列名 → {DMM 系列编号: 名字与 DMM 写法的关系 (exact / mask / contain)}: 同一个 DMM 系列编号下几种写法自动合并的依据."""
        self.film_titles: dict[str, list[tuple[str, str | None, list[str]]]] = {}
        """(fork) 系列名 → 每部影片 (番号, 发售日, 网上来源的片名): 打码合并取名 (``series_mask_naming``) 的依据."""
        self.evidence = SeriesEvidence()
        self.series_studios: dict[str, set[str]] = {}
        """系列名 → 它下面影片的片商集合 (只有系列查重才有)."""

    @property
    def unattended(self) -> bool:
        """(fork) 批量刮削后自动排的两种查重: 不调大模型, 待审只追加不替换 (手动查重里大模型分出的待审组不能被冲掉)."""
        return self.auto_only_key or self.deterministic_only


class FacetDedupHandler(TaskHandler[FacetDedupPayload, FacetDedupResult]):
    def __init__(
        self,
        repo: Repository,
        hot: HotSettings,
        *,
        grouper: FacetGrouper | None = None,
        actor_factory: ActorCrawlerFactoryLike | None = None,
        reading_source: ReadingSource | None = None,
    ) -> None:
        super().__init__(payload_t=FacetDedupPayload, result_t=FacetDedupResult)
        self._repo = repo
        self._config = hot.facet_dedup
        self._glyph_target = hot.tag_glyph_target()
        self._grouper = grouper
        self._hot = hot
        self._genre_codes: dict[str, str] = {}
        """标签名 → 它映射到的 JavLibrary 类别 (只在标签查重一次运行内有效)."""

        self._actor_factory = actor_factory
        self._reading_source = reading_source
        self._stage_names = StageNameUpdater(repo, hot)

    async def handle(self, payload: FacetDedupPayload) -> TaskResult[FacetDedupResult]:
        run = _Run(
            payload.kind,
            auto_only_key=payload.auto_only_key,
            deterministic_only=payload.deterministic_only,
            sync_nfo=payload.sync_nfo,
        )
        await self._repo.refresh_facet_match_keys(payload.kind)  # (fork, Q534) 归一规则改过后存量键要跟上
        declined = await self._repo.list_facet_dedup_declined(payload.kind)
        entities = await self._repo.list_facet_dedup_entities(payload.kind)
        if payload.kind == FacetKind.SERIES and await self._strip_custom_markers(run, entities, declined):
            entities = await self._repo.list_facet_dedup_entities(payload.kind)
        await self.report_progress(0, 3, "按比对键合并")
        await self._merge_same_key(run, entities, declined)
        if payload.kind == FacetKind.SERIES:
            await self._load_series_ids(run)
            run.series_studios = await self._repo.list_series_studios()
            run.evidence = (await load_series_evidence(self._repo))[0]
            await self._merge_dmm_series(run, await self._live(run), declined)
            await self._merge_series_id(run, await self._live(run), declined)
            await self._merge_official_names(run, await self._live(run), declined)  # (fork)
            await self._propose_overlaps(run, await self._live(run), declined)  # (fork)
        if payload.kind in (FacetKind.STUDIO, FacetKind.PUBLISHER):
            await self._merge_composite_makers(run, await self._live(run), declined)
        if payload.kind in _YEAR_KINDS:
            await self._merge_year_suffix(run, await self._live(run), declined)
        if payload.kind != FacetKind.TAG:
            await self._merge_variant_key(run, await self._live(run), declined)
        if payload.kind in _DECOR_KINDS:
            await self._merge_decor_key(run, await self._live(run), declined)
        if payload.kind == FacetKind.DIRECTOR:
            await self._merge_reading_note(run, await self._live(run), declined)
        if payload.kind in self._config.variant_auto_merge_kinds:
            await self._merge_variants_auto(run, await self._live(run), declined)
        if payload.kind == FacetKind.ACTOR:
            # 艺名核对耗时长且随时可能被取消: 第一步的待审结果先落库.
            await self._save_pending(run)
            run.result.pending = len(run.pending)
            if payload.name_check:  # (fork)
                await self._check_names(run)
            await self._add_variant_drafts(run)
        else:
            await self.report_progress(1, 3, "查找相近的写法")
            held = {name for draft, _counts in run.pending for name in draft.names} | run.settled
            remaining = [e for e in await self._repo.list_facet_dedup_entities(payload.kind) if e.name not in held]
            self._genre_codes = await self._load_genre_codes(payload.kind, remaining)
            if self._hot.unmask.enabled:
                await self._merge_masked(run, remaining, declined)
                held = {name for draft, _counts in run.pending for name in draft.names} | run.settled
                remaining = [e for e in await self._repo.list_facet_dedup_entities(payload.kind) if e.name not in held]
            # (fork) 相近写法要大模型判, 差一两个字的要排除大模型判过不同的: 确定性查重都不做, 留给手动查重
            if not run.deterministic_only:
                await self._merge_similar(run, remaining, declined)
                if payload.kind in _NEAR_KINDS:
                    await self._add_near_drafts(run, declined)
            if payload.kind == FacetKind.SERIES:
                await self._flag_series_names(run, declined)
            if payload.kind in (FacetKind.STUDIO, FacetKind.PUBLISHER):
                await self._flag_composite_makers(run, declined)
            await self._save_pending(run)
            run.result.pending = len(run.pending)
        await self.report_progress(3, 3, "完成")
        return TaskResult(success=True, result=run.result)

    async def _strip_custom_markers(
        self, run: _Run, entities: Sequence[FacetDedupEntity], declined: Sequence[frozenset[str]]
    ) -> bool:
        """系列名开头的「(自定义)」标记统一去掉 (用户 2026-12-16 定): 去掉后没有同名系列的直接改名 (可在审核页撤销);
        有同名 (``variant_key`` 相同) 的留给后面的写法合并步骤 (自动合并, 编号 / 片商冲突时进待审). 返回是否改过名.

        与别的自动合并同口径: ``facet_dedup.auto_merge`` 关闭或自动查重 (``auto_only_key``) 时不改名 (单名改名没有待审形式); 用户撤销过这次改名的
        (``declined`` 里有这个单名) 不再改回去."""
        if not self._config.auto_merge or run.auto_only_key:
            return False
        keys = defaultdict(list)
        for entity in entities:
            keys[variant_key(entity.name)].append(entity)
        changed = False
        for entity in entities:
            stripped = strip_custom_marker(entity.name)
            if stripped == entity.name or len(keys[variant_key(entity.name)]) > 1:
                continue
            if frozenset([entity.name]) in declined:
                run.result.skipped += 1
                continue
            draft = FacetGroupDraft(
                kind=run.kind,
                names=[entity.name],
                suggested_canonical=stripped,
                reason="系列名带「(自定义)」标记 (旧库文件夹 / 旧 NFO 手加), 统一去掉; 没有同名系列, 直接改名",
                source=FacetDedupSource.KEY,
            )
            merged = await self._repo.merge_facet_group(
                run.kind, [entity.name], stripped, review=(draft, FacetDedupStatus.AUTO_MERGED), rename_single=True
            )
            if merged is None:
                run.result.skipped += 1
                continue
            run.result.auto_merged += 1
            changed = True
            await self._follow_nfo(run, merged.change)
        return changed

    async def _save_pending(self, run: _Run) -> None:
        """待审结果落库. 自动查重 (``auto_only_key`` / ``deterministic_only``) 只追加, 不整体替换: 手动查重里大模型分出的待审组不能被没调大模型的这次冲掉.

        (fork) 涉及 0 部影片的名字的待审不出 (演员除外: 没有影片的演员可能有资料): 空条目没有可合并、可判的, 由空条目清理删掉
        (``db/repos/orphans.py``); 出了卡反倒让它一直留着."""
        declined = await self._repo.list_facet_dedup_declined(run.kind)  # (fork) 驳回过的一对不能又凑在一组里
        run.pending = [
            (part, {name: counts[name] for name in part.names if name in counts})
            for draft, counts in run.pending
            for part in split_declined(draft, declined)
        ]
        if run.kind is not FacetKind.ACTOR:
            run.pending = [(draft, counts) for draft, counts in run.pending if not _names_empty(draft.names, counts)]
        if run.unattended or run.readings_failed:  # (fork)
            for draft, _counts in run.pending:
                await self._repo.add_pending_facet_dedup(draft)
            await self._repo.withdraw_stale_pending_facet_dedup(
                run.kind
            )  # (fork) 只追加不替换: 名字已不存在的旧待审在这里清掉
        else:
            await self._repo.replace_pending_facet_dedup(run.kind, run.pending)
        await settle_pending(self._repo, self._hot, run.kind)  # (fork) 导演 / 厂牌按官方编号定

    async def _readings(self, kind: FacetKind, entities: Sequence[FacetDedupEntity]) -> Mapping[str, Sequence[Reading]]:
        """含汉字的名字的外部读音 (只有人名分类有); 来源缺失或查不到返回空表. 导演先查导演表, 演员先查演员表."""
        if self._reading_source is None or kind not in (FacetKind.ACTOR, FacetKind.DIRECTOR):
            return {}
        names = [e.name for e in entities if has_han(e.name)]
        return await self._reading_source.readings(names, kind=str(kind)) if names else {}

    async def _variant_groups(
        self, run: _Run, entities: Sequence[FacetDedupEntity], declined: Sequence[frozenset[str]]
    ) -> list[frozenset[str]]:
        """算出写法变体候选 (记进 ``run.variants``), 返回没被用户判过「不是同一个」的组."""
        try:
            run.readings = await self._readings(run.kind, entities)
        except Exception:  # (fork) 读音没取到: 这次少一类依据, 待审只追加不整体替换 (``_save_pending``)
            logger.warning("facet dedup readings unavailable", kind=str(run.kind), exc_info=True)
            run.readings, run.readings_failed = {}, True
        groups = []
        for found in find_variant_groups(
            [e.name for e in entities], run.readings, weights={e.name: e.count for e in entities}
        ):
            names = sorted(found.names)
            if self._declined(names, declined) or self._distinct_genres(names):
                continue
            run.variants[found.names] = list(found.evidence)
            groups.append(found.names)
        return groups

    async def _add_variant_drafts(self, run: _Run) -> None:
        """演员没有大模型分组这一步: 写法变体候选直接作为待审组追加 (比对键相同的待审组里的名字除外)."""
        declined = await self._repo.list_facet_dedup_declined(run.kind)
        held = {name for draft, _counts in run.pending for name in draft.names}
        entities = [e for e in await self._repo.list_facet_dedup_entities(run.kind) if e.name not in held]
        by_name = {entity.name: entity for entity in entities}
        for group in await self._variant_groups(run, entities, declined):
            if run.kind is FacetKind.ACTOR and await self._stage_names.settled_names(sorted(group)) is not None:
                continue  # (fork) 只是单独一个名的读音对得上, 或资料站已把两人分开
            if not any(group <= set(draft.names) for draft, _counts in run.pending):
                run.pending.append(self._variant_draft(run, group, by_name))
        await self._save_pending(run)
        run.result.pending = len(run.pending)

    def _variant_draft(
        self,
        run: _Run,
        group: frozenset[str],
        by_name: dict[str, FacetDedupEntity],
        names: frozenset[str] | None = None,
    ) -> tuple[FacetGroupDraft, dict[str, int]]:
        members = self._ranked(run.kind, [by_name[name] for name in (names or group)])
        found = run.variants[group]
        reasons = "、".join(dict.fromkeys(evidence_reason(item) for item in found))
        draft = FacetGroupDraft(
            kind=run.kind,
            names=[e.name for e in members],
            suggested_canonical=self._canonical(run.kind, members),
            confidence=min(item.confidence for item in found),
            reason=f"{reasons}, 需要人工确认",
            source=FacetDedupSource.RULE,
        )
        return draft, {e.name: e.count for e in members}

    async def _load_genre_codes(self, kind: FacetKind, entities: Sequence[FacetDedupEntity]) -> dict[str, str]:
        if kind != FacetKind.TAG:
            return {}
        service = GenreCanonService(self._repo, tag_target(self._hot), [], record_unknown=False)
        decided = await service.decisions([e.name for e in entities])
        return {name: d.code for name, d in decided.items() if d.outcome is Outcome.MAPPED and d.code is not None}

    def _distinct_genres(self, names: Sequence[str]) -> bool:
        """组里的名字分属不同的 JavLibrary 类别 (如「美少女」与「美少女电影」): 类别表已经把它们分开, 不当重名提出."""
        return len({self._genre_codes[n] for n in names if n in self._genre_codes}) >= 2

    async def _check_names(self, run: _Run) -> None:
        """逐个向 sougouwiki 核对演员的艺名; 受站点限速, 演员多时较久. 请求失败的演员留到下次."""
        if self._actor_factory is None or not self._config.actor_name_check:
            return
        crawler = (await self._actor_factory.get_actor_crawlers([_NAME_CHECK_SITE])).get(_NAME_CHECK_SITE)
        if crawler is None:
            run.result.name_check_unavailable = True
            return
        stale_before = datetime.now(UTC) - _NAME_CHECK_TTL
        actor_ids = await self._repo.list_actors_for_name_check(stale_before=stale_before, site=str(_NAME_CHECK_SITE))
        failures = 0
        for done, actor_id in enumerate(actor_ids):
            await self.report_progress(done, len(actor_ids), f"核对艺名 {done}/{len(actor_ids)}")
            names = await self._repo.get_actor_lookup_names(actor_id)
            if not names:
                continue
            try:
                meta = await self._lookup_name(crawler, names)
            except SourceError as exc:
                failures += 1
                run.result.name_failed += 1
                logger.warning("actor name check failed", actor_id=actor_id, reason=str(exc.reason), error=str(exc))
                if failures >= _NAME_CHECK_MAX_FAILURES:
                    run.result.name_check_stopped = True
                    break
                continue
            failures = 0
            run.result.name_checked += 1
            await self._store_snapshot(actor_id, meta)
            if meta is None or not await self._stage_names.films_match(actor_id, meta):
                run.result.name_not_found += 1
                continue
            try:
                outcome = await self._stage_names.apply(actor_id, meta, sync_nfo=run.sync_nfo)
            except ValueError as exc:
                logger.warning("actor stage name skipped", actor_id=actor_id, error=str(exc))
                continue
            run.result.name_renamed += outcome.renamed
            run.result.name_merged += outcome.merged
            run.result.name_pending += outcome.pending

    @staticmethod
    async def _lookup_name(crawler: ActorFetcher, names: Sequence[str]) -> ActorMetadata | None:
        """按查找名逐个试, 命中即止; 站点答复「没有这个名字」换下一个名字, 其它失败向上抛."""
        for name in names:
            try:
                meta = await fetch_as_actor(crawler, name)  # (fork) 主机门里演员请求优先
            except SourceError as exc:
                if exc.reason not in _LOOKUP_MISS_REASONS:
                    raise
                continue
            if meta is not None:
                return meta
        return None

    async def _store_snapshot(self, actor_id: int, meta: ActorMetadata | None) -> None:
        """核对结果 (含没找到) 记进 ``raw``, 30 天内不再核对这个演员; 演员刮削读到它也不再重复请求."""
        stamp = datetime.now(UTC).isoformat(timespec="seconds")
        snapshot = (meta or ActorMetadata()).model_copy(update={"fetched_at": (meta and meta.fetched_at) or stamp})
        actor = await self._repo.get_actor(actor_id)
        if actor is None:
            return
        raw = {**(actor.raw or {}), str(_NAME_CHECK_SITE): snapshot.model_dump(exclude_none=False)}
        await self._repo.update_actor(actor_id, raw=raw)

    @staticmethod
    def _declined(names: Sequence[str], declined: Sequence[frozenset[str]]) -> bool:
        """这一组完全落在某次判过的集合里: 不再提出."""
        return any(frozenset(names) <= known for known in declined)

    @staticmethod
    def _overlaps_declined(names: Sequence[str], declined: Sequence[frozenset[str]]) -> bool:
        """组里至少两个名字同属某次判过「不是同一个」的集合: 不自动合并, 整组交人工."""
        wanted = frozenset(names)
        return any(len(wanted & known) >= 2 for known in declined)

    async def _merge_same_key(
        self, run: _Run, entities: Sequence[FacetDedupEntity], declined: Sequence[frozenset[str]]
    ) -> None:
        by_key: dict[str, list[FacetDedupEntity]] = {}
        for entity in entities:
            if entity.match_key:
                by_key.setdefault(entity.match_key, []).append(entity)
        for key in sorted(by_key):
            group = self._ranked(run.kind, by_key[key])
            if len(group) < 2:
                continue
            names = [entity.name for entity in group]
            canonical = self._canonical(run.kind, group)
            if self._declined(names, declined):
                run.result.skipped += 1
                continue
            draft = FacetGroupDraft(
                kind=run.kind,
                names=names,
                suggested_canonical=canonical,
                reason="写法只差空格、全半角、大小写或标点",
                source=FacetDedupSource.KEY,
            )
            # 纯拉丁字母的演员名 (AIKA / Aika) 写法差异可能是不同的人, 不自动合并; (fork) 只差全角 / 半角 (ＡＳＵＫＡ / ASUKA) 是同一个写法, 照常合并.
            latin_actors = (
                run.kind == FacetKind.ACTOR
                and not any(has_han_or_kana(name) for name in names)
                and len({unicodedata.normalize("NFKC", name) for name in names}) > 1
            )
            # (fork) 自动查重: 人名的比对键带繁简转换 (葉山/叶山、乾/幹 在日文里可能是不同的人), 字形不同的交人工.
            glyph_variant = (
                run.auto_only_key
                and run.kind in (FacetKind.DIRECTOR, FacetKind.ACTOR)
                and len({write_key(name) for name in names}) > 1
            )
            content_far: list[str] = []
            if run.kind == FacetKind.ACTOR:
                # (fork, 用户 12-20) 查重在名字之外比对内容: 两条实体的生日 / 身高三围一致写进依据, 差别很大 (生日不兼容、身高三围相差很大) 转人工
                same, content_far = await self._content_evidence(names)
                if same:
                    draft.reason += "; 资料字段一致: " + "、".join(same)
            if (
                latin_actors
                or glyph_variant
                or content_far
                or not self._config.auto_merge
                or self._overlaps_declined(names, declined)
            ):
                if content_far:
                    draft.reason += "; 资料字段差别很大, 可能是同名分人, 需要人工确认: " + "、".join(content_far)
                if latin_actors:
                    draft.reason = "名字只含拉丁字母, 可能是不同的人, 需要人工确认"
                elif glyph_variant:
                    draft.reason = "写法含繁简或异体字形差异, 可能是不同的人, 需要人工确认"
                run.pending.append((draft, {e.name: e.count for e in group}))
                continue
            await self._auto_merge(run, draft, canonical)

    async def _content_evidence(self, names: Sequence[str]) -> tuple[list[str], list[str]]:
        """同一个比对键下的几个演员实体: 取资料字段两两比 (``profile_evidence``), 返回 (一致的字段, 差别很大的字段), 各去重保序."""
        actors = await self._repo.get_actors_by_names(list(names))
        same: list[str] = []
        far: list[str] = []
        for index, first in enumerate(actors):
            for second in actors[index + 1 :]:
                found_same, found_far = profile_evidence(
                    first.birthday, body_of(first), second.birthday, body_of(second)
                )
                same.extend(item for item in found_same if item not in same)
                far.extend(item for item in found_far if item not in far)
        return same, far

    async def _live(self, run: _Run) -> list[FacetDedupEntity]:
        """当前库里的实体, 去掉已进待审草稿的名字."""
        held = {name for draft, _counts in run.pending for name in draft.names} | run.settled
        return [e for e in await self._repo.list_facet_dedup_entities(run.kind) if e.name not in held]

    async def _load_series_ids(self, run: _Run) -> None:
        """快照里的系列名与库里的系列名 ``variant_key`` 相同时, 才把它的 DMM 系列编号算给库里这个系列."""
        run.series_ids, run.dmm_names, run.wildcard_ids = await load_series_ids(self._repo)
        run.id_links = await load_series_id_links(self._repo)
        run.film_titles = await self._repo.list_series_film_titles()

    @staticmethod
    def _studio_conflict(run: _Run, names: Sequence[str]) -> bool:
        """组里有两个系列各有片商且片商集合不相交: 多半是两家的同名系列."""
        known = [run.series_studios[name] for name in names if run.series_studios.get(name)]
        return any(not (first & second) for index, first in enumerate(known) for second in known[index + 1 :])

    @staticmethod
    def _id_conflict(run: _Run, names: Sequence[str]) -> bool:
        """组里有两个名字各有 DMM 系列编号且没有一个相同: 是两个系列."""
        known = [run.series_ids[name] for name in names if run.series_ids.get(name)]
        return any(not (first & second) for index, first in enumerate(known) for second in known[index + 1 :])

    @classmethod
    def _two_makers(cls, run: _Run, names: Collection[str]) -> bool:
        """(fork) 两两之间 DMM 系列编号不同、片商也不同: 是不同片商的同名系列 (``db/repos/series_namesakes.py``), 不用问人."""
        return all(cls._id_conflict(run, pair) and cls._studio_conflict(run, pair) for pair in combinations(names, 2))

    @classmethod
    def _paren_pairs(cls, run: _Run, entities: Sequence[FacetDedupEntity]) -> list[frozenset[str]]:
        """``paren_note_pairs`` 去掉按片商分开存的同名系列."""
        return [pair for pair in paren_note_pairs(entities) if not cls._two_makers(run, pair)]

    async def _record_group(
        self,
        run: _Run,
        members: Sequence[FacetDedupEntity],
        declined: Sequence[frozenset[str]],
        *,
        reason: str,
        source: FacetDedupSource,
        auto: bool,
        prefer: str | None = None,
    ) -> None:
        """一组同名候选: 用户判过不是同一个的跳过; ``auto`` 且查重允许自动合并时合并, 否则进待审. ``prefer`` 在组里时排最前 (标准名)."""
        ranked = self._ranked(run.kind, members)
        if prefer is not None:
            ranked.sort(key=lambda e: e.name != prefer)  # 稳定排序: 只把它提到最前
        names = [e.name for e in ranked]
        if self._declined(names, declined):
            run.result.skipped += 1
            return
        canonical = self._canonical(run.kind, ranked)
        draft = FacetGroupDraft(kind=run.kind, names=names, suggested_canonical=canonical, reason=reason, source=source)
        if auto and not run.auto_only_key and self._config.auto_merge and not self._overlaps_declined(names, declined):
            await self._auto_merge(run, draft, canonical)
        else:
            run.pending.append((draft, {e.name: e.count for e in ranked}))

    async def _merge_dmm_series(
        self, run: _Run, entities: Sequence[FacetDedupEntity], declined: Sequence[frozenset[str]]
    ) -> None:
        """(fork) 同一个 DMM 系列编号下的几种写法 (打码 / 通配 / 前后缀) 自动合并成一个名字, 不再转人工.

        依据 (与「编号判不同」同一套口径, 对称): 每个名字自己的影片快照里取到的 DMM 系列编号都只有这一个, 且名字与 DMM 给的写法有关系
        (``series_id_link``: 逐字一致 / 通配 / 前后缀; 毫无关系的名字拿不到编号, 所以只凭几部联动片的编号不会把两个不相干的系列并起来);
        组里至少有一个名字与 DMM 写法逐字一致 (锚), 光靠通配得到编号的名字不能自己组成一组 (循环证据); DMM 写法只有一种;
        片商不冲突; 用户没驳回过. 名字: DMM 写法是打码写法时, 组里恰有一个完整写法就用它 (女子○生 → 女子校生), 有几个完整写法 (○○ 对 CA / 人妻
        多种意思) 用 DMM 的「○○」写法; DMM 写法没打码时用它 (要在组里). 条件不满足的组原样留给后面的步骤 (待审). 来源记 ``KEY``, 同「同编号」那条路径."""
        if not self._config.auto_merge or run.auto_only_key:
            return
        by_name = {entity.name: entity for entity in entities}
        by_id: dict[str, list[FacetDedupEntity]] = defaultdict(list)
        for name, links in run.id_links.items():
            if name in by_name and len(links) == 1:
                by_id[next(iter(links))].append(by_name[name])
        for series_id, members in sorted(by_id.items()):
            if len(members) < 2:
                continue
            spellings = run.dmm_names.get(series_id, set())
            if len(spellings) != 1:
                continue
            dmm_name = next(iter(spellings))
            links = {e.name: run.id_links[e.name][series_id] for e in members}
            names = sorted(links)
            masked_dmm = any(c in dmm_name for c in MASK_CHARS)
            has_mask = any(c in n for n in names for c in MASK_CHARS)
            if not has_mask and set(links.values()) == {"exact"}:
                continue  # 全是逐字一致的写法: 原来的同编号路径管
            if "exact" not in links.values() or (masked_dmm and "contain" in links.values()):
                continue
            if (
                self._declined(names, declined)
                or self._overlaps_declined(names, declined)
                or self._studio_conflict(run, names)
            ):
                continue
            fulls = [e for e in members if not any(c in e.name for c in MASK_CHARS)]
            verdict = None
            if masked_dmm:
                if len(fulls) == 1:
                    block = self._restore_block(fulls[0].name, [e.name for e in members if e.name != fulls[0].name])
                    verdict = decide_name(
                        [e.name for e in members if e.name != fulls[0].name],
                        fulls[0].name,
                        dmm_name,
                        run.film_titles,
                        restore_block=block,
                    )
                    canonical = verdict.canonical
                else:
                    canonical = dmm_name
            elif dmm_name in links:
                canonical = dmm_name
            else:
                continue
            ranked = self._ranked(run.kind, members, canonical)
            listed = "、".join(f"{e.name} ({e.count} 部, {_LINK_TEXT[links[e.name]]})" for e in ranked)
            if verdict is not None:
                how = f"{'老的完整写法' if verdict.rule == 'b' else 'DMM 写法'}「{canonical}」(规则 {verdict.rule}: {verdict.reason})"
            else:
                how = f"DMM 写法「{dmm_name}」" + ("(含多种完整写法, 不挑一种)" if masked_dmm else "")
            draft = FacetGroupDraft(
                kind=run.kind,
                names=[e.name for e in ranked],
                suggested_canonical=canonical,
                reason=f"同一个 DMM 系列编号 {series_id} 下的几种写法, 合并成{how}: {listed}",
                source=FacetDedupSource.KEY,
            )
            await self._auto_merge(run, draft, canonical)

    def _restore_block(self, full: str, masked: Sequence[str]) -> str:
        """(fork) 还原成完整写法前的开关检查 (与打码查重同一套): 返回挡住的原因, 空串是可以.

        - 「还原打码」总开关 (``unmask.enabled``) 关着不还原;
        - 打码处还原出涉及未成年的词 (``Lexicon.minor``, 全名里有而打码写法里没有) 且 ``unmask.minor_words`` 关着不还原."""
        if not self._hot.unmask.enabled:
            return "还原打码的开关关着"
        if not self._hot.unmask.minor_words:
            minor = [w for w in load_lexicon().minor if w in full and not all(w in m for m in masked)]
            if minor:
                return f"还原出涉及未成年的词「{minor[0]}」, 设置里关了这类词的自动还原"
        return ""

    async def _merge_series_id(
        self, run: _Run, entities: Sequence[FacetDedupEntity], declined: Sequence[frozenset[str]]
    ) -> None:
        """同一个 DMM 系列编号下的不同写法: 铁证, 自动合并. 一个名字对上几个编号的不算 (说不清是哪个)."""
        by_name = {entity.name: entity for entity in entities}
        by_id: dict[str, list[FacetDedupEntity]] = defaultdict(list)
        for name, ids in run.series_ids.items():
            if name in by_name and len(ids) == 1:
                by_id[next(iter(ids))].append(by_name[name])
        for series_id, members in sorted(by_id.items()):
            if len(members) < 2:
                continue
            listed = "、".join(f"{e.name} ({e.count} 部)" for e in members)
            current = sorted(e.name for e in members if e.name in run.dmm_names.get(series_id, set()))
            masked = any(c in e.name for e in members for c in MASK_CHARS)  # 打码写法归打码还原那一步 / 人工, 不自动并
            fulls = [e for e in members if not any(c in e.name for c in MASK_CHARS)]
            by_wildcard = [e for e in members if series_id in run.wildcard_ids.get(e.name, set())]
            if len(by_wildcard) >= 2 or (masked and len(fulls) >= 2):
                # 同一个 DMM 系列名带通配 (○○), 库里按子系列分成了几个具体名 (CA / 人妻; 库里可以没有 ○○ 实体): 多种意思, 这一步不提待审;
                # 打码写法 + DMM 写法的合并由 ``_merge_dmm_series`` 先做过 (几种完整写法时合并成 DMM 的「○○」写法), 其余留给打码 / 相近写法步骤.
                logger.info("series id group with wildcard and several full names, skipped", series_id=series_id)
                continue
            if masked and len(fulls) == 1:
                # 与打码查重同一套判定 (``mask_auto_verdict``): 同一组名字两条路径结论一致; 对不上打码规则 (如长度不同) 的也自动合并 (见下).
                options = UnmaskOptions(
                    lexicon_auto=self._hot.unmask.lexicon_auto,
                    maker_masks=self._hot.unmask.maker_masks,
                    minor_words=self._hot.unmask.minor_words,
                )
                names_here = {e.name for e in members}
                matches = [m for m in mask_candidates(list(members), options) if (m.masked | m.full) >= names_here]
                if matches and self._hot.unmask.enabled:
                    verdict = mask_auto_verdict(matches[0], sorted(names_here), run.evidence)
                    if verdict.auto or verdict.conflict:
                        await self._record_mask_match(run, matches[0], by_name, declined, same_series_id=True)
                        continue
                # (fork) 对不上打码规则 (长度不同 / 形状像但不是同一个字 / 还原开关关着): 同一个 DMM 编号下一律自动合并,
                # 成员里有 DMM 写法用它, 没有就用打码写法; 片商冲突与用户驳回过的照旧不自动 (_record_group / _studio_conflict).
                names_all = sorted(names_here)
                masked_names = [e.name for e in members if e.name != fulls[0].name]
                dmm_masked = next((n for n in current if n in masked_names), masked_names[0])
                naming = decide_name(
                    masked_names,
                    fulls[0].name,
                    dmm_masked,
                    run.film_titles,
                    restore_block=self._restore_block(fulls[0].name, masked_names),
                )
                keep = naming.canonical
                await self._record_group(
                    run,
                    members,
                    declined,
                    reason=f"DMM 系列编号 {series_id} 相同, 打码 / 通配写法与完整写法「{fulls[0].name}」对不上打码规则, 取「{keep}」(规则 {naming.rule}: {naming.reason}): {listed}",
                    source=FacetDedupSource.UNMASK,
                    auto=not self._studio_conflict(run, names_all),
                    prefer=keep,
                )
                continue
            await self._record_group(
                run,
                members,
                declined,
                reason=f"DMM 系列编号 {series_id} 相同: {listed}"
                + (
                    "; 含打码写法, 需要人工确认"
                    if masked
                    else "; 其中有靠通配写法得到编号的, 需要人工确认"
                    if by_wildcard
                    else ""
                ),
                source=FacetDedupSource.KEY,
                auto=not masked and not by_wildcard,
                prefer=current[0] if current else None,
            )

    async def _merge_official_names(
        self, run: _Run, entities: Sequence[FacetDedupEntity], declined: Sequence[frozenset[str]]
    ) -> None:
        """(fork) 只有片商官网叫法的系列并进 DMM 叫法的那个: 依据是库里别的片两边都有 (``series_official_names``); 依据够的自动合并, 不够的进待审."""
        by_name = {entity.name: entity for entity in entities}
        films = await self._repo.list_film_series_names()
        for match in official_name_matches(films, {name for name, ids in run.series_ids.items() if ids}):
            members = [by_name[name] for name in (match.target, match.name) if name in by_name]
            if len(members) < 2:
                continue
            conflict = self._studio_conflict(run, [e.name for e in members])
            auto = match.sure and not conflict
            reason = (
                match.reason
                if auto
                else f"{match.reason}; {'片商不同' if conflict else '对照的影片太少'}, 需要人工确认"
            )
            await self._record_group(
                run, members, declined, reason=reason, source=FacetDedupSource.KEY, auto=auto, prefer=match.target
            )

    async def _propose_overlaps(
        self, run: _Run, entities: Sequence[FacetDedupEntity], declined: Sequence[frozenset[str]]
    ) -> None:
        """(fork) 作品清单大半相同的两个系列进待审 (``series_overlap``); 已在待审组里的不重复提."""
        by_name = {entity.name: entity for entity in entities}
        works = await self._repo.list_series_work_numbers()
        for overlap in overlapping_series({name: numbers for name, numbers in works.items() if name in by_name}):
            if any(set(overlap.names) <= set(draft.names) for draft, _counts in run.pending):
                continue
            members = [by_name[name] for name in overlap.names]
            await self._record_group(
                run, members, declined, reason=overlap.reason, source=FacetDedupSource.RULE, auto=False
            )

    async def _merge_year_suffix(
        self, run: _Run, entities: Sequence[FacetDedupEntity], declined: Sequence[frozenset[str]]
    ) -> None:
        """(fork) 去掉期号 (年份在末尾或中间, 标签另有末尾序号, 见 ``split_event_token``) 后完全一致的名字
        (``AV OPEN 2014`` ... ``AV OPEN 2018``、``StaffPicks03`` / ``StaffPicks06``) 是同一个: 合并成不带期号的名字 (用户 2026-12-17 定).

        组里至少 2 个不同的期号; 合并后的名字可以不在库里, 库里已有不带年份的同名实体时并进同一组; 用户驳回过的、系列片商冲突的不自动."""
        if not self._config.auto_merge or run.auto_only_key:
            return
        groups: dict[str, list[tuple[FacetDedupEntity, int]]] = defaultdict(list)
        serial_bases: set[str] = set()
        exclude = self._config.serial_tag_exclude
        for entity in entities:
            split = split_event_token(entity.name, kind=run.kind, serial_exclude=exclude)
            if split is not None:
                groups[split[0]].append((entity, split[1]))
                if run.kind == FacetKind.TAG and split == split_serial_tag(entity.name, exclude):
                    serial_bases.add(split[0])
        if (
            run.kind == FacetKind.TAG and serial_bases
        ):  # 同前缀已有带前导 0 的期号时, 同宽度不带 0 的期号 (10~99) 也并进同一组
            for entity in entities:
                if split_event_token(entity.name, kind=run.kind, serial_exclude=exclude) is not None:
                    continue
                plain = split_serial_tag(entity.name, exclude, plain=True)
                if plain is not None and plain[0] in serial_bases:
                    groups[plain[0]].append((entity, plain[1]))
        by_name = {entity.name: entity for entity in entities}
        for base, members in sorted(groups.items()):
            needed = max(2, self._config.serial_tag_min_variants) if base in serial_bases else 2
            if len({year for _e, year in members}) < needed:
                continue
            group = [e for e, _y in members] + ([by_name[base]] if base in by_name else [])
            names = [e.name for e in group]
            if (
                self._declined(names, declined)
                or self._overlaps_declined(names, declined)
                or (run.kind == FacetKind.SERIES and self._studio_conflict(run, names))
            ):
                continue
            ranked = self._ranked(run.kind, group, base)
            listed = "、".join(f"{e.name} ({e.count} 部)" for e in ranked)
            draft = FacetGroupDraft(
                kind=run.kind,
                names=[e.name for e in ranked],
                suggested_canonical=base,
                reason=f"去掉年份 / 序号后完全一致, 合并成「{base}」: {listed}",
                source=FacetDedupSource.RULE,
            )
            await self._auto_merge(run, draft, base)

    async def _merge_decor_key(
        self, run: _Run, entities: Sequence[FacetDedupEntity], declined: Sequence[frozenset[str]]
    ) -> None:
        """(fork) 只差装饰符号 (☆ ★ ♪ ♡ ※ 等, 见 ``decor_key``) 的写法直接合并 (用户 2026-12-18 定: 「サマンサ☆田畑」与「サマンサ★田畑」直接合并).

        导演、片商、发行商做; 短名字也照并 (清单 C-02 / Q584: 没有这条例外)."""
        groups: dict[str, list[FacetDedupEntity]] = defaultdict(list)
        for entity in entities:
            if not any(c in entity.name for c in MASK_CHARS):
                groups[decor_key(entity.name)].append(entity)
        for key in sorted(groups):
            members = groups[key]
            if len({e.name for e in members}) < 2:
                continue
            reason = "写法只差装饰符号 (☆ ★ ♪ 等), 是同一个名字"
            await self._record_group(run, members, declined, reason=reason, source=FacetDedupSource.KEY, auto=True)

    async def _merge_reading_note(
        self, run: _Run, entities: Sequence[FacetDedupEntity], declined: Sequence[frozenset[str]]
    ) -> None:
        """(fork) 导演名后面括号里只有假名的读音注释 (``X（エックス）`` 与 ``X``) 并进括号前的名字 (用户 2026-12-18 定: 读音注释按规则直接合并).

        只做导演: 片商 / 发行商括号里多是上级厂牌 (``ゴールドバグ（バミューダ）``), 不是读音. 括号前的名字要在库里 (影片数不限)."""
        by_key: dict[str, list[FacetDedupEntity]] = defaultdict(list)
        for entity in entities:
            by_key[entity.match_key].append(entity)
        for entity in entities:
            parsed = _PAREN.match(entity.match_key)
            if parsed is None or not _KANA_NOTE.match(parsed.group(2)):
                continue
            bases = [other for other in by_key.get(parsed.group(1), []) if other.id != entity.id]
            if not bases or entity.name in run.merged:
                continue
            members = [*bases, entity]
            await self._record_group(
                run,
                members,
                declined,
                reason=f"括号里只有假名的读音注释 (「{entity.name}」), 与「{bases[0].name}」是同一个名字",
                source=FacetDedupSource.RULE,
                auto=True,
                prefer=self._ranked(run.kind, bases)[0].name,
            )

    async def _merge_variants_auto(
        self, run: _Run, entities: Sequence[FacetDedupEntity], declined: Sequence[frozenset[str]]
    ) -> None:
        """(fork) 写法变体 (平假名 / 片假名、罗马字与假名互转、长音差异; 规则见 ``utils/name_variants.py``) 在 ``variant_auto_merge_kinds`` 里的分类自动合并
        (用户 2026-12-18 定: 罗马字转写按规则直接合并). 只用不联网的依据: 每条依据的把握度都要不低于 ``variant_auto_min_confidence``
        (假名互转 0.9、罗马字 0.8; 前后颠倒与外部读音配对 0.7 不够). 标准名取含汉字 / 假名的写法 (罗马字写法排后), 同类里影片多的在前.
        自动查重 (``auto_only_key``)、关了自动合并、用户驳回过的不自动, 仍照旧进待审."""
        if not self._config.auto_merge or run.auto_only_key:
            return
        by_name = {e.name: e for e in entities}
        found = find_variant_groups([e.name for e in entities], {}, weights={e.name: e.count for e in entities})
        for variant in found:
            names = sorted(variant.names & by_name.keys())
            if len(names) < 2 or len(names) > _MAX_VARIANT_GROUP or self._declined(names, declined):
                continue
            if self._overlaps_declined(names, declined) or self._distinct_genres(names):
                continue
            if any(
                item.confidence < self._config.variant_auto_min_confidence or item.kind.startswith("READING")
                for item in variant.evidence
            ):
                continue
            members = self._ranked(run.kind, [by_name[n] for n in names])
            members.sort(key=lambda e: not (has_han(e.name) or has_kana(e.name)))  # 稳定排序: 含汉字 / 假名的写法在前
            reasons = "、".join(dict.fromkeys(evidence_reason(item) for item in variant.evidence))
            draft = FacetGroupDraft(
                kind=run.kind,
                names=[e.name for e in members],
                suggested_canonical=members[0].name,
                confidence=min(item.confidence for item in variant.evidence),
                reason=f"{reasons} (把握度不低于 {self._config.variant_auto_min_confidence:.2f}, 自动合并)",
                source=FacetDedupSource.RULE,
            )
            await self._auto_merge(run, draft, members[0].name)

    async def _merge_variant_key(
        self, run: _Run, entities: Sequence[FacetDedupEntity], declined: Sequence[frozenset[str]]
    ) -> None:
        """``variant_key`` 相同 (比对键不同) 的自动合并, 只有 ``loose_key`` 相同的进待审; 演员与编号冲突的系列一律进待审."""
        strict: dict[str, list[FacetDedupEntity]] = defaultdict(list)
        for entity in entities:
            strict[variant_key(entity.name)].append(entity)
        loose: dict[str, list[FacetDedupEntity]] = defaultdict(list)
        for key in sorted(strict):
            members = strict[key]
            if len({e.match_key for e in members}) < 2:
                loose[loose_key(members[0].name)].extend(members)
                continue
            if run.kind == FacetKind.SERIES and self._two_makers(run, [e.name for e in members]):
                continue  # (fork)
            reason = "日文新字体与旧字体、繁简字形或撇号写法不同, 是同一个名字"
            if run.kind == FacetKind.SERIES and any(strip_custom_marker(e.name) != e.name for e in members):
                reason = "系列名带「(自定义)」标记, 去掉标记后与另一个写法相同"
            elif {e.name.rstrip(TAIL_PUNCT) for e in members if e.name.rstrip(TAIL_PUNCT)} < {e.name for e in members}:
                reason = "写法只差句末标点"
            auto = True
            if run.kind in (FacetKind.ACTOR, FacetKind.DIRECTOR):
                reason, auto = f"{reason}; 人名需要人工确认", False
            elif (
                run.kind in (FacetKind.STUDIO, FacetKind.PUBLISHER)
                and min(len(variant_key(e.name)) for e in members) <= 3
            ):
                reason, auto = f"{reason}; 但名字很短 (3 个字以内), 需要人工确认", False
            elif self._id_conflict(run, [e.name for e in members]):
                reason, auto = f"{reason}; 但 DMM 系列编号不同, 需要人工确认", False
            elif self._studio_conflict(run, [e.name for e in members]):
                reason, auto = f"{reason}; 但片商不同, 需要人工确认", False
            await self._record_group(run, members, declined, reason=reason, source=FacetDedupSource.KEY, auto=auto)
        for key in sorted(loose):
            members = loose[key]
            if len({variant_key(e.name) for e in members}) < 2 or self._id_conflict(run, [e.name for e in members]):
                continue
            await self._record_group(
                run,
                members,
                declined,
                source=FacetDedupSource.RULE,
                auto=False,
                reason="有个汉字的日文写法在中文里另有其字 (如 芸 / 藝、弁 / 辯), 需要人工确认",
            )

    async def _add_near_drafts(self, run: _Run, declined: Sequence[frozenset[str]]) -> None:
        """只差一两个字的写法 (规则见 ``utils/name_variant_key.py``) 进待审, 写明差在哪里; 已在待审组里的不重复提."""
        entities = [
            e for e in await self._live(run) if e.name not in run.merged and not any(c in e.name for c in MASK_CHARS)
        ]  # 打码写法归打码还原那一步管
        by_key: dict[str, list[FacetDedupEntity]] = defaultdict(list)
        for entity in entities:
            by_key[variant_key(entity.name)].append(entity)
        parent: dict[str, str] = {}

        def root(key: str) -> str:
            while parent.get(key, key) != key:
                key = parent[key]
            return key

        def declined_pair(first: str, second: str) -> bool:
            """两端各有一个名字同属某个用户判过「不是同一个」的集合: 这一对不用来连组."""
            return any(
                any(a.name in known for a in by_key[first]) and any(b.name in known for b in by_key[second])
                for known in declined
            )

        reasons: dict[str, list[str]] = defaultdict(list)
        pairs = await asyncio.to_thread(near_pairs, list(by_key))
        for first, second, reason in pairs:
            if declined_pair(first, second):
                continue
            parent[root(second)] = root(first)
            reasons[f"{first}\0{second}"].append(reason)
        groups: dict[str, set[str]] = defaultdict(set)
        for first, second in (pair.split("\0") for pair in reasons):
            groups[root(first)].update((first, second))
        for keys in groups.values():
            members = [e for key in sorted(keys) for e in by_key[key]]
            names = [e.name for e in members]
            if len(members) > _MAX_CANDIDATE:
                run.result.near_oversized += 1  # 组太大 (多半是前缀撞车), 不提, 但记下来
                continue
            if self._distinct_genres(names) or self._id_conflict(run, names):
                continue
            if any(set(names) <= known for known in run.distinct_groups):
                continue  # 已判过不同 (DMM 编号互不相同 / 大模型明确判不同), 不再当「差一两个字」提
            if any(set(names) <= set(draft.names) for draft, _counts in run.pending):
                continue
            found = [r for pair, rs in reasons.items() if set(pair.split("\0")) <= keys for r in rs]
            await self._record_group(
                run,
                members,
                declined,
                source=FacetDedupSource.RULE,
                auto=False,
                reason="、".join(dict.fromkeys(found)) + ", 需要人工确认",
            )

    async def _flag_series_names(self, run: _Run, declined: Sequence[frozenset[str]]) -> None:
        """系列名本身有问题的 (片名 / 番号被当成系列、过短, 规则见 ``utils/series_name_check.py``) 进待审, 一条一个名字.

        这类待审不能合并 (合并要至少两个写法), 只能「不是同一个」驳回 = 确认这个系列名没问题, 以后不再提."""
        films = await self._repo.list_series_title_films()
        census = await self._repo.series_census()  # (fork, Q331) 来源站系列页列出的作品
        for entity in await self._live(run):
            if entity.name in run.merged or frozenset([entity.name]) in declined:
                continue  # 单名只认完全相同的驳回 (驳回 {A, B} 不代表 A 单独没问题)
            series_films = [SeriesFilm(n, t, a) for n, t, a in films.get(entity.name, [])]
            known = bool(run.series_ids.get(entity.name)) or _used_by_another_film(census, entity.name, series_films)
            problem = series_name_problem(entity.name, series_films, is_known_series=known)
            if problem is None:
                continue
            # 官方来源 (按各站快照里逐字给出这个系列名判) 给了它就是真系列, 不提「片名当系列 / 过短」.
            sites = await self._repo.facet_name_sites(FacetKind.SERIES, entity.name)
            official = any(site.split(":", 1)[0] in OFFICIAL_SERIES_SITES for site in sites)
            if (
                official
                and series_name_problem(entity.name, series_films, is_known_series=known, is_official=True) is None
            ):
                continue
            if len(series_films) == 1 and not official:
                verdict = await self._official_supplement(run, entity.name)
                if verdict is True:
                    continue
                if isinstance(verdict, str):
                    problem = f"{verdict}; {problem}"
            draft = FacetGroupDraft(
                kind=run.kind,
                names=[entity.name],
                reason=f"{problem}; 需要人工确认, 不自动改动",
                source=FacetDedupSource.RULE,
            )
            run.pending.append((draft, {entity.name: entity.count}))

    async def _official_supplement(self, run: _Run, name: str) -> bool | str:
        """官方来源漏收、别的来源补上的系列名: 官方这部片没给系列, 且同一片商 / 发行商下官方已有写法一致 (``variant_key`` 相同) 的系列 -> ``True``
        (按真系列算, 记依据); 官方给了别的系列名 -> 冲突, 返回说明文字 (照旧提待审并带上冲突); 都不是 -> ``False``."""
        studio, publisher, given = await self._repo.series_film_evidence(name)
        official_given = {v for key, v in given.items() if key.split(":", 1)[0] in OFFICIAL_SERIES_SITES}
        if official_given and variant_key(name) not in {variant_key(v) for v in official_given}:
            return "与官方来源冲突 (官方给的系列: " + "、".join(sorted(official_given)) + ")"
        if official_given:
            return True  # 官方给的写法与它只差字形: 同一个系列
        key = variant_key(name)
        for other in await self._repo.list_facet_dedup_entities(run.kind):
            if other.name == name or variant_key(other.name) != key:
                continue
            other_sites = await self._repo.facet_name_sites(FacetKind.SERIES, other.name)
            if not any(site.split(":", 1)[0] in OFFICIAL_SERIES_SITES for site in other_sites):
                continue
            if any(
                (studio is not None and studio == s) or (publisher is not None and publisher == p)
                for s, p in await self._repo.series_makers(other.name)
            ):
                current().info(
                    "series taken from a non-official source: official lists the same series under the same maker",
                    series=name,
                    official_series=other.name,
                    studio=studio,
                    publisher=publisher,
                )
                return True
        return False

    async def _merge_composite_makers(
        self, run: _Run, entities: Sequence[FacetDedupEntity], declined: Sequence[frozenset[str]]
    ) -> None:
        """(fork) 复合名 (品牌/上级) 按取值层口径拆开 (发行商取品牌段, 片商取上级并按 ``MakerLexicon.canonical`` 统一; 与 ``aggregate/maker_composite``
        同一套判据和词表) 正好等于库里另一个实体时, 复合名并进拆好的名字 (自动合并, 可撤销, 理由写口径).

        能确认拆开但库里没有拆好的名字的: 影片数为 0 的不提 (没有可改的片); 有影片的留给复合名待审. 拆完不等于另一边的组不并
        (如 Bermuda 与 Bermuda/Mousouzoku: 片商取上级 Mousouzoku, 不能并进 Bermuda). 拿不准的 (取值层没能确认后段是一家片商) 不动."""
        field_name = MetadataField.STUDIO if run.kind == FacetKind.STUDIO else MetadataField.PUBLISHER
        lexicon = await self._repo.maker_lexicon(fresh=True)
        splitter = NormalizedMakers(views={}, siblings=frozenset(), lexicon=lexicon)
        by_key = {e.match_key: e for e in entities if e.match_key}
        composites = [e for e in entities if parse_composite(e.name) is not None and e.name not in run.merged]
        origins = await self._repo.maker_origins(run.kind, [e.name for e in composites])
        for entity in composites:
            _own, own_notes = splitter.split_final(field_name, entity.name, entity.name)
            if not own_notes:
                continue
            run.settled.add(entity.name)
            # 复合名可能是规则 (别名) 的目标: 上级要按原值 (指向它的规则的来源名、影片的 DMM 原始写法) 判断, 与取值层一致, 不能按映射后的名字
            # (「アクアモール/エマニエル」被映射成「Aquamall/Hero」, 按名字会并进库里同名的 HERO). 有原值时以原值为准, 没有才看名字本身.
            sources = sorted(origins.get(entity.name) or {entity.name})
            own = parse_composite(entity.name)
            own_parent = _maker_key(own.parent) if own is not None else ""
            outs: dict[str, tuple[str, list[str]]] = {}
            conflict = False
            for raw in sources:
                out, notes = splitter.split_final(field_name, entity.name, raw)
                raw_parsed = parse_composite(raw)
                if not notes or not out:
                    conflict = True
                elif (
                    field_name == MetadataField.STUDIO
                    and raw_parsed is not None
                    and not any(n.startswith("composite_parent:") for n in notes)
                    and _maker_key(raw_parsed.parent) != own_parent
                    and lexicon.canonical.get(_maker_key(raw_parsed.parent)) is None
                ):
                    conflict = True  # 原值是复合名, 它的上级没有统一写法、也和复合名自己的上级不同键: 定不下来 (熟女卍 退回英文上级会算错)
                else:
                    outs[match_key(out)] = (out, notes)
            if conflict or len(outs) != 1:
                run.composite_info[entity.name] = ("conflict", "、".join(sources))
                continue
            (out, notes) = next(iter(outs.values()))
            run.composite_info[entity.name] = ("ok", out)
            target = by_key.get(match_key(out))
            if target is None or target.name == entity.name:
                continue
            names = [target.name, entity.name]
            if frozenset([entity.name]) in declined or self._declined(names, declined):
                run.result.skipped += 1  # 用户驳回过这个复合名 (确认它本来就带斜杠, 如 AC/DC): 不并
                run.composite_info[entity.name] = ("declined", out)
                continue
            part = "上级片商" if run.kind == FacetKind.STUDIO else "品牌"
            basis = "; ".join(notes[1:]) if len(notes) > 1 else "无统一写法"
            draft = FacetGroupDraft(
                kind=run.kind,
                names=names,
                suggested_canonical=target.name,
                reason=f"复合写法「{entity.name}」按取值层口径拆开 (取{part}, 原值: {'、'.join(sources)}; 依据 composite_split, {basis}) 为「{out}」, 与库里的「{target.name}」一致; 复合名并进拆好的名字",
                source=FacetDedupSource.RULE,
            )
            if self._config.auto_merge and not run.auto_only_key and not self._overlaps_declined(names, declined):
                await self._auto_merge(run, draft, target.name)
            else:
                run.pending.append((draft, {target.name: target.count, entity.name: entity.count}))

    async def _flag_composite_makers(self, run: _Run, declined: Sequence[frozenset[str]]) -> None:
        """库里还留着的「品牌/上级」复合写法 (取值层没能确认后段是一家片商, 见 ``aggregate/maker_composite.py``) 进待审, 一条一个名字.

        这类待审不能合并 (合并要至少两个写法), 只能「不是同一个」驳回 = 确认这个名字本来就带斜杠 (如 AC/DC), 以后不再提."""
        held = {name for draft, _counts in run.pending for name in draft.names}
        field_name = MetadataField.STUDIO if run.kind == FacetKind.STUDIO else MetadataField.PUBLISHER
        splitter = NormalizedMakers(views={}, siblings=frozenset(), lexicon=await self._repo.maker_lexicon(fresh=True))
        for entity in [
            e for e in await self._repo.list_facet_dedup_entities(run.kind) if e.name not in held
        ]:  # 含已确认能拆的 (有影片的还没改写)
            parsed = parse_composite(entity.name)
            if parsed is None or entity.name in run.merged or entity.count == 0 or frozenset([entity.name]) in declined:
                continue
            part = parsed.parent if run.kind == FacetKind.STUDIO else parsed.brand
            label = "片商" if run.kind == FacetKind.STUDIO else "发行商"
            out, notes = splitter.split_final(field_name, entity.name, entity.name)
            state, info = run.composite_info.get(entity.name, ("", ""))
            if state == "conflict":
                reason = f"复合写法, 能拆开, 但它的原值 ({info}) 给不出确定的上级 (对不上, 或上级没有统一写法), 没有自动并; 需要人工确认, 不自动改动"
            elif state == "declined":
                reason = f"复合写法, 按原值拆开应为「{info}」, 库里有这个名字, 但用户驳回过这一对 / 这个名字, 没有自动并; 需要人工确认, 不自动改动"
            elif state == "ok":
                reason = f"复合写法, 已确认能拆开, 按原值拆开后{label}应为「{info}」, 库里还没有这个名字的实体; 影片仍是复合写法, 用缓存重新合并 (不联网) 后会拆开, 不需要手动处理"
            elif notes:
                reason = f"复合写法, 已确认能拆开, 拆开后{label}应为「{out}」, 库里还没有这个名字的实体; 影片仍是复合写法, 用缓存重新合并 (不联网) 后会拆开, 不需要手动处理"
            else:
                reason = f"复合写法「品牌/上级片商」, 但没能确认「{parsed.parent}」是一家片商, 没有自动拆开 (拆开后{label}应为「{part}」); 需要人工确认, 不自动改动"
            draft = FacetGroupDraft(kind=run.kind, names=[entity.name], reason=reason, source=FacetDedupSource.RULE)
            run.pending.append((draft, {entity.name: entity.count}))

    def _canonical(self, kind: FacetKind, ranked: Sequence[FacetDedupEntity]) -> str:
        """标准名: 排最前的写法; 标签组里没有已是目标字形的写法时取它转换后的写法 (VR 固定写法除外)."""
        name = ranked[0].name
        if kind == FacetKind.SERIES:
            return strip_custom_marker(name)  # 「(自定义)」标记统一去掉, 建议名不再带它
        if kind != FacetKind.TAG or self._glyph_target is None or is_vr_tag(name):
            return name
        return to_target_glyphs(name, self._glyph_target)

    def _ranked(
        self, kind: FacetKind, entities: Sequence[FacetDedupEntity], hint: str | None = None
    ) -> list[FacetDedupEntity]:
        return _ranked(entities, hint, kind=kind, glyph_target=self._glyph_target)

    async def _hold_distinct_kanji(self, run: _Run, draft: FacetGroupDraft) -> bool:
        """(fork) 组里有两个写法只靠简体转换才相同而原字是不同的日文汉字: 不自动合并, 改进待审."""
        if not any(distinct_kanji(a, b) for a, b in combinations(draft.names, 2)):
            return False
        counts = {e.name: e.count for e in await self._live(run) if e.name in draft.names}
        note = "原字是不同的日文汉字 (简体化后才相同), 需要人工确认"
        held = draft.model_copy(update={"reason": f"{draft.reason}; {note}" if draft.reason else note})
        run.pending.append((held, counts))
        return True

    async def _hold_two_records(self, run: _Run, draft: FacetGroupDraft) -> bool:
        """(fork) 组里有两位演员是两条官方记录 (DMM 女优编号不同且资料站各有条目): 不自动合并, 改进待审."""
        if run.kind is not FacetKind.ACTOR or not (why := await self._repo.two_official_records(draft.names)):
            return False
        counts = {e.name: e.count for e in await self._live(run) if e.name in draft.names}
        held = draft.model_copy(update={"reason": f"{draft.reason}; {why}, 需要人工确认"})
        run.pending.append((held, counts))
        return True

    async def _auto_merge(self, run: _Run, draft: FacetGroupDraft, canonical: str) -> bool:
        if await self._hold_distinct_kanji(run, draft) or await self._hold_two_records(run, draft):
            return False
        merged = await self._repo.merge_facet_group(
            run.kind,
            draft.names,
            canonical,
            review=(draft, FacetDedupStatus.AUTO_MERGED),
            follow_translations=True,
        )
        if merged is None:
            run.result.skipped += 1
            return False
        run.result.auto_merged += 1
        run.merged.update(name for name in draft.names if name != canonical)
        await self._follow_nfo(run, merged.change)
        return True

    async def _follow_nfo(self, run: _Run, change: FacetChange) -> None:
        await follow_nfo(self._repo, change, sync_nfo=run.sync_nfo, enabled=self._config.sync_nfo)

    async def _merge_masked(
        self, run: _Run, entities: Sequence[FacetDedupEntity], declined: Sequence[frozenset[str]]
    ) -> None:
        """打码写法并入库里的完整写法 (规则见模块说明): 词表能唯一还原成它的自动合并, 其余进审核."""
        options = UnmaskOptions(
            lexicon_auto=self._hot.unmask.lexicon_auto,
            maker_masks=self._hot.unmask.maker_masks,
            minor_words=self._hot.unmask.minor_words,
        )
        by_name = {entity.name: entity for entity in entities}
        for match in mask_candidates(entities, options):
            await self._record_mask_match(run, match, by_name, declined)

    async def _record_mask_match(
        self,
        run: _Run,
        match: MaskMatch,
        by_name: Mapping[str, FacetDedupEntity],
        declined: Sequence[frozenset[str]],
        *,
        same_series_id: bool = False,
    ) -> None:
        """一组打码写法: 按 ``mask_auto_verdict`` 自动合并或进待审 (打码查重与「同 DMM 编号」两条路径共用)."""
        names = sorted(match.masked | match.full)
        if self._declined(names, declined) or self._distinct_genres(names):
            run.result.skipped += 1
            return
        full = self._ranked(run.kind, [by_name[name] for name in match.full])
        masked = self._ranked(run.kind, [by_name[name] for name in match.masked])
        members = [*full, *masked]
        canonical = self._canonical(run.kind, full)
        draft = FacetGroupDraft(
            kind=run.kind,
            names=[e.name for e in members],
            suggested_canonical=None if match.ambiguous else canonical,
            reason=match.reason,
            source=FacetDedupSource.UNMASK,
        )
        verdict = mask_auto_verdict(match, names, run.evidence)
        if (
            match.quiet and not verdict.auto and not same_series_id
        ):  # 开头 / 结尾的占位写法没有佐证就不提; 同 DMM 编号已是线索
            return
        if verdict.conflict:
            draft.reason = f"{match.reason}; {verdict.conflict}, 需要人工确认"
        elif verdict.evidence:
            draft.reason = f"{match.reason}; 已满足自动合并条件: {verdict.evidence}"
        if (
            verdict.auto
            and self._config.auto_merge
            and not run.auto_only_key
            and not self._overlaps_declined(names, declined)
        ):
            await self._auto_merge(run, draft, canonical)
        else:
            run.pending.append((draft, {e.name: e.count for e in members}))

    async def _merge_similar(
        self, run: _Run, entities: Sequence[FacetDedupEntity], declined: Sequence[frozenset[str]]
    ) -> None:
        by_name = {entity.name: entity for entity in entities}
        candidates = [
            group
            for group in rule_candidates(entities, run.series_studios if run.kind == FacetKind.SERIES else None)
            if not self._declined(sorted(group), declined) and not self._distinct_genres(sorted(group))
        ]
        candidates.extend(
            group for group in await self._variant_groups(run, entities, declined) if group not in candidates
        )
        evaluated: set[frozenset[str]] = set()
        sent: set[frozenset[str]] = set()  # 已随某一批送去大模型的候选组 (答复失败的批不重送)
        silent: set[frozenset[str]] = set()  # 系列: 主批送过、大模型没回答的候选组
        consumed: set[str] = set()
        if run.kind == FacetKind.SERIES:
            candidates = await self._settle_distinct_series(run, entities, candidates)
        if self._grouper is None or run.unattended:
            run.result.llm_unconfigured = self._grouper is None
        else:
            if not run.profiles:
                run.profiles = await self._repo.list_facet_profiles(run.kind)
            ordered = sorted(entities, key=lambda e: (e.match_key, e.id))
            for start in range(0, len(ordered), _BATCH):
                batch = ordered[start : start + _BATCH]
                names = {entity.name for entity in batch}
                hints = [group for group in candidates if group <= names]
                sent.update(hints)
                answer = await self._grouper.group(
                    run.kind,
                    [
                        DedupItem(
                            name=e.name, count=e.count, prefixes=tuple(e.prefixes), profile=self._profile(run, e.name)
                        )
                        for e in batch
                    ],
                    [sorted(group) for group in hints],
                )
                if answer is None:
                    run.result.llm_failed = True
                    continue
                run.result.llm_used = True
                evaluated.update(hints)
                for group in _different_last(answer):
                    await self._handle_llm_group(run, group, by_name, declined, consumed, hints)
                if run.kind == FacetKind.SERIES:
                    silent.update(g for g in hints if g not in run.variants and not _answered(g, answer))
            # 候选组的名字散在不同批里 (按比对键排序切批, 相近但不同头的名字不会排在一起): 逐组单独送一轮, 不能让它们一直没人判.
            # 系列: 主批送过但大模型没回答的候选 (没成组也没判不同) 并进这一轮再问一次
            unsent = [group for group in candidates if group not in sent and group not in run.variants]
            for group in sorted(silent, key=sorted):
                if group not in unsent:
                    unsent.append(group)
            for batch_groups in self._group_batches(unsent, lambda n: self._name_cost(run, n)):
                members = sorted({name for group in batch_groups for name in group if name in by_name})
                answer = await self._grouper.group(
                    run.kind,
                    [
                        DedupItem(
                            name=n,
                            count=by_name[n].count,
                            prefixes=tuple(by_name[n].prefixes),
                            profile=self._profile(run, n),
                            titles=tuple(t[:40] for t in run.evidence.titles.get(n, ())[:3]),
                        )
                        for n in members
                    ],
                    [sorted(group) for group in batch_groups],
                )
                if answer is None:
                    run.result.llm_failed = True
                    run.group_state.update(dict.fromkeys(batch_groups, _STATE_FAILED))
                    continue
                run.result.llm_used = True
                sent.update(batch_groups)
                evaluated.update(batch_groups)
                for group in _different_last(answer):
                    await self._handle_llm_group(run, group, by_name, declined, consumed, batch_groups)
                for g in batch_groups:
                    if not _answered(g, answer):
                        run.group_state[g] = _STATE_TWICE if g in silent else _STATE_SILENT
        await self._sync_llm_distinct(run, entities)
        # 写法变体组一律进审核: 不受大模型「看过没分组 / 吃掉其中一个」的影响; 已被自动合并掉的名字除外,
        # 已有一条待审组完全包含它的 (如大模型给出的同一组) 不重复提.
        for group in run.variants:
            live = group - run.merged
            if len(live) >= 2 and not any(live <= set(draft.names) for draft, _counts in run.pending):
                run.pending.append(self._variant_draft(run, group, by_name, live))
        # 括号注记写法 (A（B）与 A) 是确定性的强候选: 大模型看过没分组、或只吃掉了其中一个名字也要进审核, 不能悄悄丢掉
        # (已被自动合并掉的名字除外, 已有一条待审组完整包含这一对的不重复提).
        if run.kind != FacetKind.TAG:
            for pair in self._paren_pairs(run, entities):
                live = pair - run.merged  # 不减 consumed: 大模型分走其中一个名字也要提; 已有待审组完整包含时下面去重
                if (
                    len(live) >= 2
                    and not self._declined(sorted(live), declined)
                    and not self._distinct_genres(sorted(live))
                    and not any(live <= set(draft.names) for draft, _counts in run.pending)
                ):
                    members = self._ranked(run.kind, [by_name[name] for name in live])
                    run.pending.append(
                        (
                            FacetGroupDraft(
                                kind=run.kind,
                                names=[e.name for e in members],
                                suggested_canonical=self._canonical(run.kind, members),
                                reason="括号里是上级厂牌 / 发行渠道 / 注记的写法, 与括号前的名字多半是同一个, 需要人工确认",
                                source=FacetDedupSource.RULE,
                            ),
                            {e.name: e.count for e in members},
                        )
                    )
                    consumed.update(live)
        for group in candidates:
            # 系列: 大模型看过却既没成组、也没明确判不同的候选 = 拿不准 (提示词要求拿不准的不要出现), 仍进待审; 其它分类沿用「看过没分组就不再提」
            note_state = run.group_note.get(group)
            seen = (
                group in evaluated
                and run.kind != FacetKind.SERIES
                and not (note_state is not None and note_state[0] == _STATE_UNSURE)
            )
            if group in run.variants or seen or group & consumed or group in run.llm_distinct:
                continue
            members = self._ranked(run.kind, [by_name[name] for name in group])
            counts = {e.name: e.count for e in members}
            state = run.group_state.get(group)
            note = run.group_note.get(group)
            if state is None:
                if note is not None:
                    state = note[0]
                elif run.llm_reasons.get(group):
                    state = _STATE_AUTO_OFF
                elif group in sent:
                    state = _STATE_FAILED  # 随批送出但那一批答复失败 (非系列分类只会走到这里)
                else:
                    state = _STATE_NOT_SENT
            reason = _STATE_REASON[state]
            if state == _STATE_AUTO_OFF:
                reason = reason.format(run.llm_reasons.get(group, ""))
            elif note is not None and state == note[0]:
                reason = reason.format(*note[1])
            undecided = state in _UNDECIDED_STATES and self._ids_disjoint_or_missing(run, group)
            if undecided:
                reason += " (不挡落盘)"
            elif state in _UNDECIDED_STATES:
                reason += "; 两边有相同的 DMM 系列编号, 仍挡落盘"  # 编号有交集的组不能当「没结论」放行
            draft = FacetGroupDraft(
                kind=run.kind,
                names=[e.name for e in members],
                suggested_canonical=self._canonical(run.kind, members),
                reason=reason,
                source=FacetDedupSource.LLM_UNDECIDED if undecided else FacetDedupSource.RULE,
            )
            run.pending.append((draft, counts))

    @staticmethod
    def _profile(run: _Run, name: str) -> str:
        profile = run.profiles.get(name)
        return profile.render() if profile is not None else ""

    @staticmethod
    def _group_batches(
        groups: Sequence[frozenset[str]], cost: Callable[[str], int] = lambda _name: 0
    ) -> list[list[frozenset[str]]]:
        """候选组按顺序装进批, 每组完整地在一批里; 一批的名字总数不超过 ``_BATCH``, 名字 (含附带片名) 的总字数不超过 ``_BATCH_CHARS``."""
        batches: list[list[frozenset[str]]] = []
        current: list[frozenset[str]] = []
        names: set[str] = set()
        chars = 0
        for group in groups:
            added = sum(cost(n) for n in group - names)
            if current and (len(names | group) > _BATCH or chars + added > _BATCH_CHARS):
                batches.append(current)
                current, names, chars = [], set(), 0
                added = sum(cost(n) for n in group)
            current.append(group)
            names |= group
            chars += added
        if current:
            batches.append(current)
        return batches

    @staticmethod
    def _name_cost(run: _Run, name: str) -> int:
        """一个名字送进补送批的字数: 名字本身加每个名字的固定开销 (序号、引号、逗号、影片数与「请特别判断」部分约 25 字), 再加最多 3 个片名 (每个截 40 字)."""
        return len(name) + _NAME_OVERHEAD + sum(len(t[:40]) for t in run.evidence.titles.get(name, ())[:3])

    @staticmethod
    def _id_guard(run: _Run, names: Sequence[str]) -> str | None:
        """按编号判不同前的护栏 (命中就不凭编号判, 交大模型): 返回命中的说明, 没命中为 ``None``.

        - 组里某个系列的影片片名全都包含组内另一个更长的系列名 (系列名是片名的一部分: 01~09 连号, DMM 把其中几部另登了编号).
        同一条番号线 (影片番号前缀有交集) 的不拦: 同片商、同番号线的系列按编号判不同是已定的口径 (改名后 DMM 重新登记编号是已知代价)."""
        keys = {n: match_key(n) for n in names}
        for short in names:
            titles = [match_key(t) for t in run.evidence.titles.get(short, ())]
            if not titles:
                continue
            for long in names:
                if long != short and len(keys[long]) > len(keys[short]) and all(keys[long] in t for t in titles):
                    return f"护栏A: 「{short}」下的片名都含「{long}」"
        return None

    @classmethod
    def _distinct_by_dmm_id(cls, run: _Run, names: Sequence[str]) -> str | None:
        """组里每个名字都有 DMM 写法与系列名逐字一致的系列编号, 且任意两个名字的编号都不相交 (没有命中护栏): 返回依据 (两边的编号与片商), 否则 ``None``.

        通配得来的编号 (``run.wildcard_ids``) 是循环证据, 不算; (fork) DMM 给组里各个编号的写法互相都不是打码写法时才算: 那是 DMM 自己分开的几个系列."""
        apart = cls._dmm_names_apart(run, names)
        exact = {n: run.series_ids.get(n, set()) - (set() if apart else run.wildcard_ids.get(n, set())) for n in names}
        if not all(exact.values()):
            return None
        if any(a & b for i, a in enumerate(exact.values()) for b in list(exact.values())[i + 1 :]):
            return None
        if cls._id_guard(run, names) is not None:
            return None
        parts = []
        for name in names:
            studios = "、".join(sorted(run.series_studios.get(name, set()))) or "无片商"
            parts.append(f"「{name}」DMM 系列编号 {'、'.join(sorted(exact[name]))} (片商 {studios})")
        return "DMM 系列编号互不相同 (DMM 写法与系列名逐字一致): " + "; ".join(parts)

    @staticmethod
    def _dmm_names_apart(run: _Run, names: Sequence[str]) -> bool:
        """(fork) 组里不同编号的 DMM 写法都已知, 且任意两个编号的写法既不相同、也不是另一个的打码写法."""
        ids = {series_id for name in names for series_id in run.series_ids.get(name, set())}
        keys = [{match_key(n) for n in run.dmm_names.get(series_id, set())} for series_id in sorted(ids)]
        return all(keys) and not any(
            wildcard_either(a, b) for first, second in combinations(keys, 2) for a in first for b in second
        )

    @staticmethod
    def _ids_disjoint_or_missing(run: _Run, names: Iterable[str]) -> bool:
        """名字的 DMM 系列编号没有相交的 (没有编号的不算): 大模型判不同的记录的依据核对."""
        ids = [run.series_ids[n] for n in sorted(names) if run.series_ids.get(n)]
        return not any(a & b for i, a in enumerate(ids) for b in ids[i + 1 :])

    async def _settle_distinct_series(
        self, run: _Run, entities: Sequence[FacetDedupEntity], candidates: list[frozenset[str]]
    ) -> list[frozenset[str]]:
        """(fork) 系列规则候选 (前后缀 / 高相似名字对: 一边比另一边多出整段字) 里, 两边各有逐字一致的 DMM 系列编号且互不相同的, 是 DMM 登记的两个系列:
        不进待审, 记一条程序判定「不同」的记录 (``source=auto_distinct``, 可追溯, 不算用户驳回). 命中护栏 (``_id_guard``) 的不凭编号判, 交大模型.
        每轮先核旧记录的依据 (名字还在、编号不相交; 大模型判的还要不是变体 / 括号注记), 成立的才用来过滤候选, 不成立的当轮就撤回、这一组重新判.
        写法变体 / 括号注记写法 (这类 DMM 有时重新登记编号) 不在这里判. 返回剩下的候选."""
        run.paren_pairs = set(self._paren_pairs(run, entities))
        live = {e.name for e in entities}
        records: dict[frozenset[str], str] = {}
        kept: list[frozenset[str]] = []
        for group in candidates:
            skip = group in run.variants or group in run.paren_pairs
            why = None if skip else self._distinct_by_dmm_id(run, sorted(group))
            if why is None:
                kept.append(group)
            else:
                records[group] = why
        existing = await self._repo.list_auto_distinct(run.kind)
        valid = {
            frozenset(r.names): r.reason
            for r in existing
            if r.reason.startswith(_LLM_DISTINCT)
            and frozenset(r.names) <= live
            and frozenset(r.names) not in run.variants
            and frozenset(r.names) not in run.paren_pairs
            and self._ids_disjoint_or_missing(run, r.names)
        }
        run.llm_keep = set(valid)
        run.llm_distinct = (
            dict(valid) if self._config.auto_merge else {}
        )  # 自动判定关闭后不再用旧的大模型判不同去过滤候选
        run.distinct_groups.update(records)
        run.distinct_groups.update(run.llm_distinct)
        added, withdrawn = await self._repo.sync_auto_distinct(run.kind, records, keep=set(valid))
        run.result.auto_distinct += added
        run.result.distinct_withdrawn += withdrawn
        return [g for g in kept if g not in run.llm_distinct]

    def _take_llm_distinct(
        self,
        run: _Run,
        group: FacetGroup,
        by_name: dict[str, FacetDedupEntity],
        hints: Sequence[frozenset[str]],
        consumed: set[str],
    ) -> None:
        """大模型对一组候选明确判「不同」: 是这一轮送去的候选组 (不是写法变体 / 括号注记), 与本轮已判成同一个的组没有交集, 把握度够,
        且没有 DMM 系列编号相同的证据 (不能让大模型的「不同」盖过编号相同) 才记下来. 自动合并 / 判定关闭时不记, 带上模型理由进待审."""
        names = frozenset(name for name in group.names if name in by_name)
        if names not in hints or names in run.variants or names in run.paren_pairs or names & consumed:
            return
        if not self._ids_disjoint_or_missing(run, names):
            shared = sorted(set.intersection(*(run.series_ids.get(n, set()) for n in names)) or {"编号有交集"})
            run.group_note[names] = (_STATE_SHARED, ("、".join(shared), group.reason or "(没写理由)"))
            return
        if group.confidence < self._config.min_confidence:
            run.group_note[names] = (
                _STATE_LOWCONF,
                (f"{group.confidence:.2f} < {self._config.min_confidence:.2f}", group.reason or "(没写理由)"),
            )
            return
        if not self._config.auto_merge:
            run.llm_reasons[names] = group.reason or "(没写理由)"
            return
        run.llm_distinct[names] = f"{_LLM_DISTINCT}(把握 {group.confidence:.2f}): {group.reason}"

    @staticmethod
    def _take_llm_undecided(
        run: _Run, group: FacetGroup, by_name: dict[str, FacetDedupEntity], hints: Sequence[frozenset[str]]
    ) -> None:
        """大模型明确说拿不准: 与它重叠两个以上名字的候选组都进待审, 理由里带上模型写的原因 (不挡落盘)."""
        names = frozenset(name for name in group.names if name in by_name)
        reason = group.reason or "(没写理由)"
        for hint in hints:
            if len(hint & names) >= 2:
                run.group_note[hint] = (_STATE_UNSURE, (reason,))

    async def _sync_llm_distinct(self, run: _Run, entities: Sequence[FacetDedupEntity]) -> None:
        """大模型判不同的记录落库 (旧记录的依据在 ``_settle_distinct_series`` 里已核过); 本轮 DMM 编号判的记录保留."""
        if run.kind != FacetKind.SERIES:
            return
        records: dict[frozenset[str], str] = dict(run.llm_distinct)
        for row in await self._repo.list_auto_distinct(run.kind):
            names = frozenset(row.names)
            if not row.reason.startswith(_LLM_DISTINCT):
                records[names] = row.reason
        run.distinct_groups.update(records)
        added, withdrawn = await self._repo.sync_auto_distinct(run.kind, records, keep=run.llm_keep)
        run.result.auto_distinct += added
        run.result.distinct_withdrawn += withdrawn

    @staticmethod
    def _has_variant_evidence(run: _Run, names: Sequence[str]) -> bool:
        """大模型给出的组里, 任意两个名字有写法变体依据 (或与某个变体候选组重叠两个以上): 不自动合并.

        候选组超过上限被拆开或丢掉时 ``run.variants`` 里没有它, 所以这里对组内名字两两重新核对.
        """
        wanted = frozenset(names)
        if any(len(wanted & variant) >= 2 for variant in run.variants):
            return True
        ordered = sorted(wanted)
        return any(
            variant_matches(first, second, run.readings)
            for index, first in enumerate(ordered)
            for second in ordered[index + 1 :]
        )

    @classmethod
    def _batch_hold(cls, run: _Run, names: Sequence[str], declined: Sequence[frozenset[str]], *, pruned: bool) -> str:
        """(fork) 大模型成组的待审行是否带「原自动合并的护栏」: 命中的不进「建议批量确认」(逐条看), 界面显示原因. 空串 = 没有护栏命中.

        ``pruned`` 剔过成员的组 (把握度不再适用) / ``variant`` 任意两个名字有写法变体依据 / ``studio`` 系列片商集合不相交 /
        ``id`` DMM 系列编号没有相同的 / ``declined`` 与用户判过不是同一个的集合重叠两个以上 / ``readings`` 读音没取到而组里有汉字名."""
        if pruned:
            return "pruned"
        if cls._has_variant_evidence(run, names):
            return "variant"
        if run.kind == FacetKind.SERIES and cls._studio_conflict(run, names):
            return "studio"
        if run.kind == FacetKind.SERIES and cls._id_conflict(run, names):
            return "id"
        if cls._overlaps_declined(names, declined):
            return "declined"
        if run.readings_failed and any(has_han(name) for name in names):  # (fork) 读音没取到: 汉字名少了一道核对
            return "readings"
        return ""

    @classmethod
    def _without_distinct_pairs(cls, run: _Run, names: list[str], by_name: Mapping[str, FacetDedupEntity]) -> list[str]:
        """(fork) 系列: 大模型成组的结果里剔除已按编号判成不同的对 (``_distinct_by_dmm_id``, 同 ``_settle_distinct_series`` 的口径与豁免):
        每次剔掉冲突最多的名字 (打平取影片少的), 直到组内没有这样的对."""
        if run.kind != FacetKind.SERIES:
            return names
        kept = list(names)
        while True:
            bad = [
                (a, b)
                for i, a in enumerate(kept)
                for b in kept[i + 1 :]
                if frozenset((a, b)) not in run.variants
                and frozenset((a, b)) not in run.paren_pairs
                and cls._distinct_by_dmm_id(run, sorted((a, b))) is not None
            ]
            if not bad:
                return kept
            hits = Counter(n for pair in bad for n in pair)
            kept.remove(max(kept, key=lambda n: (hits[n], -by_name[n].count, kept.index(n))))

    async def _handle_llm_group(
        self,
        run: _Run,
        group: FacetGroup,
        by_name: dict[str, FacetDedupEntity],
        declined: Sequence[frozenset[str]],
        consumed: set[str],
        hints: Sequence[frozenset[str]] = (),
    ) -> None:
        if group.different:
            self._take_llm_distinct(run, group, by_name, hints, consumed)
            return
        if group.undecided:
            self._take_llm_undecided(run, group, by_name, hints)
            return
        names = [name for name in dict.fromkeys(group.names) if name in by_name]
        if (
            len(names) < 2
            or consumed.intersection(names)
            or self._declined(names, declined)
            or self._distinct_genres(names)
        ):
            run.result.skipped += 1
            return
        trimmed = self._without_distinct_pairs(run, names, by_name)
        pruned = len(trimmed) < len(names)  # (fork) 剔过成员的组: 大模型对原组给的把握度不再适用, 一律进待审
        names = trimmed
        if len(names) < 2:
            run.result.skipped += (
                1  # (fork) 剔掉按编号判成不同的名字后只剩一个: 不建待审 (编号判不同的结论优先, 不让大模型再提一遍)
            )
            return
        members = self._ranked(run.kind, [by_name[name] for name in names], group.canonical)
        canonical = self._canonical(run.kind, members)
        draft = FacetGroupDraft(
            kind=run.kind,
            names=[e.name for e in members],
            suggested_canonical=canonical,
            confidence=group.confidence,
            reason=group.reason,
            source=FacetDedupSource.LLM,
        )
        draft.batch_hold = self._batch_hold(run, names, declined, pruned=pruned)
        consumed.update(draft.names)
        # (fork) 大模型分出的组不再按把握度直接合并 (用户 12-18 #4 / 12-19): 一律进待审; 把握度够 (>= ``min_confidence``) 且有建议名的组列进
        # 「建议批量确认」(审核页一键确认整批, 每组可撤销), 低的逐条看. 只差装饰符号 / 比对键相同 / 读音注释这类规则判定的照旧直接合并 (``_merge_decor_key`` 等).
        run.pending.append((draft, {e.name: e.count for e in members}))
        if group.confidence >= self._config.min_confidence and not draft.batch_hold:
            logger.info(
                "facet dedup group queued for batch confirm",
                kind=str(run.kind),
                names=list(draft.names),
                confidence=group.confidence,
            )
        elif group.confidence >= self._config.min_confidence:
            logger.info(
                "facet dedup group held out of batch confirm",
                kind=str(run.kind),
                names=list(draft.names),
                confidence=group.confidence,
                hold=draft.batch_hold,
            )
