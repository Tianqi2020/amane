"""同一作品的其它发行形态 (纯函数): 系列清单里 DMM 通贩 (mono) 的实体版 / 周边套装不是独立作品. (fork)

DMM 通贩给同一部片另开商品, 内容与基础番号相同, 只是包装或赠品不同; 商品的 content_id 在基础 cid 上加前缀或后缀:

- 后缀 ``bod`` 蓝光 / ``dod`` DVD on demand / ``ec`` 限定套装 (``START-371-EC``) / ``ta`` ``tka`` ``tkb`` 附赠品 (写真、切奇);
- 前缀 ``tk`` ``dk`` 限定版 (已有的 ``limited_edition_numbers`` 同口径) 与 ``k9`` (FANZA 限定).

与特典版 (``v`` / ``ex`` / ``sp`` 后缀: 内容不同的另一个商品, 见 ``docs/dev/fork-special-edition.md``) 分开: 这里一条也不碰那些后缀.
判定要有旁证才归并, 不误伤真正不同的作品: 基础番号也在同一清单里, 或标题带这类形态的标记
(``（BOD）`` ``（DOD）`` ``（ブルーレイディスク）`` ``【数量限定】`` ``【FANZA限定】``); 都没有时保留为独立作品.

前缀与后缀不按固定表认 (``FTKTABW`` ``ZTKTABW`` ``D1GVH`` ``NHDTB-736TK1`` ``HODV-21880A`` 这类写法每个片商都不同): 番号数字相同、
字母段以清单里另一部作品的字母段结尾 (或字母段相同而多出后缀), 并且标题相同, 或去掉【】与括号后以那部作品的标题开头且带形态标记,
就是那部作品的其它形态 (``_affix_base``; 带形态标记时基础作品标题以本作品标题开头也算: 基础作品末尾多出演者名). 标题带【数量限定】【FANZA限定】的作品在 DMM 一律是附赠实物的限定版商品, 基础番号不在清单里也归并.
(fork) 租赁 cid (尾带 ``r``) 的番号与另一部非租赁作品只差短横线位置 (``T-28523`` / ``T28-523``) 且标题相同的, 是那部的租赁版.
重制 / 再版标记 (リマスター、アウトレット、プレイバック、再販) 的作品不在这里归并, 由 ``series_kinds`` 判为重发.
"""

import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import lru_cache
from types import MappingProxyType

from .editions import SPECIAL_SUFFIXES, EditionKind, cid_format_kind, special_title
from .work_number import canonical_number, limited_edition_numbers

#: 前缀 tk / dk / k9 只在去掉后厂牌至少两个字母时才当前缀 (``TKI-005`` 的厂牌是 TKI, 不是 TK + I).
#: 开头的门店码 (``1start371ec`` 的 ``1``, ``h_139doks630ta`` 的 ``h_139``): 不属于番号.
_STORE = re.compile(r"^(?:[a-z]_\d+(?=[a-z])|\d+(?=[a-z]))")
_CID = re.compile(
    r"^(?P<pre>(?:tk|dk|k9)(?=[a-z][a-z\d]*?[a-z]\d))?(?P<label>[a-z][a-z\d]*?)(?P<digits>\d{2,5})"
    r"(?P<suf>(?:re)?(?:ec|bod|dod|ta|tk[a-z]))?(?P<tail>r?)$"
)
#: レンタル版 (租赁版): cid 是基础 cid 前加 ``r`` 后加 ``r`` (``1rsdmu931r`` 是 ``SDMU-931``), 内容同正片.
_RENTAL = re.compile(r"^r(?P<label>[a-z][a-z\d]*?)(?P<digits>\d{2,5})r$")
#: 号码写法里的 ``-EC`` 后缀 (``START-371-EC``); 无 content_id 时从番号取.
_NUMBER = re.compile(
    r"^(?P<pre>(?:TK|DK|K9)(?=[A-Z][A-Z\d]*?[A-Z]-?\d))?(?P<label>[A-Z][A-Z\d]*?)-?(?P<digits>\d{2,5})-?(?P<suf>EC|BOD|DOD|TA|TK[A-Z])?$"
)

_LIMITED_PREFIXES = ("tk", "dk", "k9")
_TITLE_MARKERS = ("（BOD）", "（DOD）", "（ブルーレイディスク）", "【数量限定】", "【FANZA限定】", "(BOD)", "(DOD)")
#: 番号写法拆分: 字母段 (可含数字: ``D1GVH`` ``K9PRED`` ``T38``) + 数字 + 可选后缀 (字母开头: ``TK1`` ``DL`` ``A`` ``EC``).
_AFFIX_NUMBER = re.compile(r"^(?P<label>[A-Z][A-Z\d]*?)-?(?P<digits>\d{2,6})(?:-?(?P<suf>[A-Z][A-Z\d]*))?$")
_LIMITED_MARK = re.compile(r"【(?:FANZA|DMM)限定】|【数量限定】")
_BLURAY_MARK = re.compile(r"[（(](?:ブルーレイディスク|BOD|(?:Ultra\s*HD\s*)?Blu-?ray(?:\s*Disc)?)[）)]", re.IGNORECASE)
_DOD_MARK = re.compile(r"[（(]DOD[）)]", re.IGNORECASE)
_VERTICAL_MARK = re.compile(r"【スマホ推奨】|縦型")
_REISSUE_MARK = re.compile(r"リマスター|【[^】]*(?:アウトレット|プレイバック|再販)[^】]*】")
"""重制 / 再版: 不是这里的「其它形态」, 交给 ``series_kinds`` 判重发."""
_BRACKETED = re.compile(r"【[^】]*】|［[^］]*］|\[[^\]]*\]|[（(][^）)]*[）)]")
_MIN_TITLE_KEY = 6
"""标题比对键短于这个字数不比: 太短的标题在系列里很容易撞上."""

FORM_BLURAY = "bluray"
FORM_DOD = "dod"
FORM_EC = "ec"
FORM_LIMITED = "limited"
FORM_BONUS = "bonus"
FORM_RENTAL = "rental"
FORM_VERTICAL = "vertical"
"""竖屏版 (【スマホ推奨】): 同一部片另剪的竖屏商品."""
FORM_OTHER = "other"
"""番号与标题都对得上基础作品、但标题没有形态标记的商品."""
FORM_LABELS = {
    FORM_BLURAY: "蓝光版",
    FORM_DOD: "DOD",
    FORM_EC: "限定套装",
    FORM_LIMITED: "限定版",
    FORM_BONUS: "附赠品",
    FORM_RENTAL: "租赁版",
    FORM_VERTICAL: "竖屏版",
    FORM_OTHER: "其它形态",
}
"""形态的中文名 (种类判定的理由里用)."""
_SUFFIX_FORMS = {"bod": FORM_BLURAY, "dod": FORM_DOD, "ec": FORM_EC}


@dataclass(frozen=True)
class Edition:
    """某条清单作品是 ``base`` (规范番号) 的其它发行形态 ``form``; 只凭【数量限定】一类标记归并、又拆不出基础番号时 ``base`` 为空."""

    base: str | None
    form: str


@dataclass(frozen=True)
class CatalogEntry:
    number: str
    content_id: str | None = None
    title: str | None = None


def _split(entry: CatalogEntry) -> tuple[str, str, str, str, str] | None:
    """-> (前缀, 字母段, 数字段, 后缀, 判定依据); 无形态标记返回 ``None``."""
    if entry.content_id:
        cid = entry.content_id.strip().lower()
        match = _CID.match(_STORE.sub("", cid))
        if match is not None and (match["pre"] or match["suf"]):
            return match["pre"] or "", match["label"], match["digits"], match["suf"] or "", "cid"
    match = _NUMBER.match(entry.number.strip().upper().replace("_", "-"))
    if match is not None and (match["pre"] or match["suf"]):
        return (
            (match["pre"] or "").lower(),
            match["label"].lower(),
            match["digits"],
            (match["suf"] or "").lower(),
            "number",
        )
    return None


def _form(prefix: str, suffix: str) -> str:
    bare = suffix.removeprefix("re")
    if bare in _SUFFIX_FORMS:
        return _SUFFIX_FORMS[bare]
    if bare == "ta" or bare.startswith("tk"):
        return FORM_BONUS
    return FORM_LIMITED if prefix else ""


def _rental_base(row: CatalogEntry) -> str | None:
    rental = _RENTAL.match(_STORE.sub("", (row.content_id or "").strip().lower()))
    return f"{rental['label'].upper()}-{int(rental['digits']):03d}" if rental is not None else None


def _dashless(number: str) -> str:
    return number.strip().upper().replace("-", "")


def _is_rental_cid(row: CatalogEntry) -> bool:
    return cid_format_kind(row.content_id or "") is EditionKind.RENTAL


def _hyphen_twin(row: CatalogEntry, regular: Mapping[str, list[CatalogEntry]]) -> str | None:
    """(fork) 租赁版番号只差短横线位置 (``T-28523`` 对 ``T28-523``): 返回同标题的那部非租赁作品的规范番号."""
    if not _is_rental_cid(row):
        return None
    mine, number = title_key(row.title), canonical_number(row.number)
    if len(mine) < _MIN_TITLE_KEY:
        return None
    for other in regular.get(_dashless(row.number), []):
        if canonical_number(other.number) != number and title_key(other.title) == mine:
            return canonical_number(other.number)
    return None


def title_key(title: str | None) -> str:
    """标题比对键: NFKC, 去掉【】［］[]（）() 括起的部分, 只留字母与数字, 统一大小写."""
    text = _BRACKETED.sub("", unicodedata.normalize("NFKC", title or ""))
    return "".join(ch for ch in text if unicodedata.category(ch)[0] in "LN").casefold()


def _affix_parts(row: CatalogEntry) -> tuple[str, int, str] | None:
    """-> (字母段, 数字, 后缀), 都是大写; 番号拆不出时用去掉门店码的 content_id."""
    for raw in (row.number, _STORE.sub("", (row.content_id or "").strip().lower())):
        match = _AFFIX_NUMBER.match(raw.strip().upper().replace("_", "-"))
        if match is not None:
            return match["label"], int(match["digits"]), match["suf"] or ""
    return None


def _marker_form(title: str) -> str | None:
    """标题里的形态标记 -> 形态; 没有标记返回 ``None``."""
    text = unicodedata.normalize("NFKC", title)
    if _BLURAY_MARK.search(text):
        return FORM_BLURAY
    if _DOD_MARK.search(text):
        return FORM_DOD
    if _VERTICAL_MARK.search(text):
        return FORM_VERTICAL
    if _LIMITED_MARK.search(text):
        return FORM_LIMITED
    return None


def _affix_base(row: CatalogEntry, plain: dict[int, list[tuple[str, CatalogEntry]]]) -> tuple[str, str] | None:
    """清单里本作品的基础作品 -> (基础规范番号, 形态); 没有返回 ``None``.

    基础作品: 数字相同、没有后缀, 本作品的字母段以它的字母段结尾 (多出前缀) 或与它相同而多出后缀; 多个时取字母段最短的.
    标题要么比对键相同 (不短于 ``_MIN_TITLE_KEY``), 要么本作品带形态标记、且一方的比对键以另一方开头: 赠品说明接在本作品标题后面,
    或基础作品标题末尾多出演者名 (实体版商品名常不带演员). 番号的数字与字母段已对上, 标题只是旁证, 所以两个方向都认.
    """
    parts = _affix_parts(row)
    if parts is None:
        return None
    label, digits, suffix = parts
    if suffix.lower() in SPECIAL_SUFFIXES or special_title(row.title):
        return None  # 特典版: 内容不同的另一个商品, 归特典版规则
    bases = [
        (base_label, base)
        for base_label, base in plain.get(digits, [])
        if base is not row and label.endswith(base_label) and (len(label) > len(base_label) or suffix)
    ]
    if not bases:
        return None
    base_label, base = min(bases, key=lambda item: len(item[0]))
    mine, theirs = title_key(row.title), title_key(base.title)
    form = _marker_form(row.title or "")
    prefixed = mine.startswith(theirs) or (len(mine) >= _MIN_TITLE_KEY and theirs.startswith(mine))
    if len(theirs) < _MIN_TITLE_KEY or not (mine == theirs or (form is not None and prefixed)):
        return None
    prefix = label[: len(label) - len(base_label)].lower()
    form = form or _form(prefix if prefix in _LIMITED_PREFIXES else "", suffix.lower()) or None
    if form is None and not suffix:
        form = FORM_OTHER
    if form is None:
        return None  # 只多一个不认识的后缀 (``A`` / ``B``) 又没有形态标记: 可能是分割的一部, 不当其它形态
    return f"{base_label}-{digits:03d}", form


def _known_label_base(label: str, digits: int, labels: set[str]) -> str | None:
    """字母段多出前缀、基础作品又不在清单里时: 取清单里出现过的、本字母段以它结尾的最短字母段 (``FTKTABW`` 对 ``ABW``)."""
    tails = [known for known in labels if len(known) >= 2 and len(known) < len(label) and label.endswith(known)]
    return f"{min(tails, key=len)}-{digits:03d}" if tails else None


def classify_editions(entries: Iterable[CatalogEntry]) -> dict[str, Edition]:
    """同一清单的作品 -> {规范番号: Edition}; 不是其它形态的作品不在结果里. 清单要整批传 (基础番号在不在是旁证)."""
    rows = list(entries)
    canon = {canonical_number(row.number) for row in rows}
    out: dict[str, Edition] = {}
    rentals = {canonical_number(row.number): _rental_base(row) for row in rows if _rental_base(row) is not None}
    plain: dict[int, list[tuple[str, CatalogEntry]]] = {}
    for row in rows:
        parts = _affix_parts(row)
        if parts is not None and not parts[2]:
            plain.setdefault(parts[1], []).append((parts[0], row))
    labels = {label for group in plain.values() for label, _ in group}
    regular: dict[str, list[CatalogEntry]] = {}  # (fork) 非租赁作品, 按去掉短横线的番号
    for row in rows:
        if not _is_rental_cid(row):
            regular.setdefault(_dashless(row.number), []).append(row)
    for row in rows:
        number = canonical_number(row.number)
        base = rentals.get(number)
        if base is not None:
            title = (row.title or "").strip()
            # 旁证: 基础番号在清单里; 或同标题的另一部作品就是基础番号 / 同样是这个基础的租赁版 (基础本身已下架时).
            # 只凭「标题相同」不够: 系列里不同番号常共用标题.
            same_title_base = bool(title) and any(
                other is not row
                and (other.title or "").strip() == title
                and (canonical_number(other.number) == base or rentals.get(canonical_number(other.number)) == base)
                for other in rows
            )
            if base != number and (base in canon or same_title_base):
                out[number] = Edition(base=base, form=FORM_RENTAL)
            continue
        if (twin := _hyphen_twin(row, regular)) is not None:  # (fork)
            out[number] = Edition(base=twin, form=FORM_RENTAL)
            continue
        if _REISSUE_MARK.search(unicodedata.normalize("NFKC", row.title or "")):
            continue
        affix = _affix_base(row, plain)
        if affix is not None:
            out[number] = Edition(base=affix[0], form=affix[1])
            continue
        parts = _split(row)
        if parts is None:
            limited = _limited_without_base(row, labels)
            if limited is not None:
                out[number] = limited
            continue
        prefix, label, digits, suffix, _src = parts
        base = f"{label.upper()}-{int(digits):03d}"
        if base == canonical_number(row.number):
            continue
        form = _form(prefix, suffix)
        has_marker = any(marker in (row.title or "") for marker in _TITLE_MARKERS)
        if form and (base in canon or has_marker):
            if prefix and base not in canon:
                # 前缀拆法只认 tk / dk / k9 开头, ``tktabw`` 会拆成 tk + TABW; 清单里有更短的已知字母段时以它为准.
                base = _known_label_base((prefix + label).upper(), int(digits), labels) or base
            out[canonical_number(row.number)] = Edition(base=base, form=form)
        elif (limited := _limited_without_base(row, labels)) is not None:
            out[canonical_number(row.number)] = limited
    return out


def _limited_without_base(row: CatalogEntry, labels: set[str]) -> Edition | None:
    """标题带【数量限定】【FANZA限定】、基础作品不在清单里: 照样是限定版. 有后缀时基础番号去掉后缀; 只有前缀时用清单里出现过的字母段."""
    if not _LIMITED_MARK.search(unicodedata.normalize("NFKC", row.title or "")):
        return None
    parts = _affix_parts(row)
    if parts is None:
        return Edition(base=None, form=FORM_LIMITED)
    label, digits, suffix = parts
    base = f"{label}-{digits:03d}" if suffix else _known_label_base(label, digits, labels)
    if base == canonical_number(row.number):
        base = None
    return Edition(base=base, form=FORM_LIMITED)


def editions_of(found: Mapping[str, Edition]) -> dict[str, list[tuple[str, Edition]]]:
    """反查: 基础番号 -> [(其它形态的规范番号, Edition)]."""
    grouped: dict[str, list[tuple[str, Edition]]] = {}
    for number, edition in sorted(found.items()):
        if edition.base is not None:
            grouped.setdefault(edition.base, []).append((number, edition))
    return grouped


def edition_bases(entries: Iterable[CatalogEntry]) -> Mapping[str, str]:
    """(fork) 清单里不算独立作品的番号 -> 它所属的基础番号 (都是规范写法); 与 ``other_edition_numbers`` 同口径.

    拆不出基础番号的 (只凭【数量限定】一类标记认出) 不在结果里; 基础番号本身又是某作品的其它形态时一直追到最底层."""
    return _edition_bases(tuple(entries))


@lru_cache(maxsize=4096)
def _edition_bases(rows: tuple[CatalogEntry, ...]) -> Mapping[str, str]:
    editions, limited = _classified(rows)
    direct = {number: e.base for number, e in editions.items() if e.base is not None}
    for number in limited:
        letters, _, digits = number.partition("-")
        direct.setdefault(number, f"{letters[2:]}-{digits}")  # DK / TK: 去掉这两个字母就是基础番号
    out: dict[str, str] = {}
    for number, base in direct.items():
        seen = {number}
        while base in direct and base not in seen:
            seen.add(base)
            base = direct[base]
        out[number] = base
    return MappingProxyType(out)


def other_edition_numbers(entries: Iterable[CatalogEntry]) -> frozenset[str]:
    """清单里不算独立作品的番号 (规范写法): 其它发行形态, 加上沿用的 DK / TK 限定版判定."""
    return _other_edition_numbers(tuple(entries))


@lru_cache(maxsize=4096)  # (fork) 系列总览每次对每个清单都要算, 作品没变结果就不变; 键就是全部输入.
def _other_edition_numbers(rows: tuple[CatalogEntry, ...]) -> frozenset[str]:
    editions, limited = _classified(rows)
    return frozenset(editions) | limited


@lru_cache(maxsize=4096)  # (fork) 上面两个对同一清单共用一次判定
def _classified(rows: tuple[CatalogEntry, ...]) -> tuple[Mapping[str, Edition], frozenset[str]]:
    return MappingProxyType(classify_editions(rows)), frozenset(limited_edition_numbers(row.number for row in rows))
