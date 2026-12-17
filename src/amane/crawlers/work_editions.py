"""同一作品的其它发行形态 (纯函数): 系列清单里 DMM 通贩 (mono) 的实体版 / 周边套装不是独立作品. (fork)

DMM 通贩给同一部片另开商品, 内容与基础番号相同, 只是包装或赠品不同; 商品的 content_id 在基础 cid 上加前缀或后缀:

- 后缀 ``bod`` 蓝光 / ``dod`` DVD on demand / ``ec`` 限定套装 (``START-371-EC``) / ``ta`` ``tka`` ``tkb`` 附赠品 (写真、切奇);
- 前缀 ``tk`` ``dk`` 限定版 (已有的 ``limited_edition_numbers`` 同口径) 与 ``k9`` (FANZA 限定).

与特典版 (``v`` / ``ex`` / ``sp`` 后缀: 内容不同的另一个商品, 见 ``docs/dev/fork-special-edition.md``) 分开: 这里一条也不碰那些后缀.
判定要有旁证才归并, 不误伤真正不同的作品: 基础番号也在同一清单里, 或标题带这类形态的标记
(``（BOD）`` ``（DOD）`` ``（ブルーレイディスク）`` ``【数量限定】`` ``【FANZA限定】``); 都没有时保留为独立作品.
"""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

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

_TITLE_MARKERS = ("（BOD）", "（DOD）", "（ブルーレイディスク）", "【数量限定】", "【FANZA限定】", "(BOD)", "(DOD)")

FORM_BLURAY = "bluray"
FORM_DOD = "dod"
FORM_EC = "ec"
FORM_LIMITED = "limited"
FORM_BONUS = "bonus"
FORM_RENTAL = "rental"
_SUFFIX_FORMS = {"bod": FORM_BLURAY, "dod": FORM_DOD, "ec": FORM_EC}


@dataclass(frozen=True)
class Edition:
    """某条清单作品是 ``base`` (规范番号) 的其它发行形态 ``form``."""

    base: str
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


def classify_editions(entries: Iterable[CatalogEntry]) -> dict[str, Edition]:
    """同一清单的作品 -> {规范番号: Edition}; 不是其它形态的作品不在结果里. 清单要整批传 (基础番号在不在是旁证)."""
    rows = list(entries)
    canon = {canonical_number(row.number) for row in rows}
    out: dict[str, Edition] = {}
    rentals = {canonical_number(row.number): _rental_base(row) for row in rows if _rental_base(row) is not None}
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
        parts = _split(row)
        if parts is None:
            continue
        prefix, label, digits, suffix, _src = parts
        base = f"{label.upper()}-{int(digits):03d}"
        if base == canonical_number(row.number):
            continue
        form = _form(prefix, suffix)
        has_marker = any(marker in (row.title or "") for marker in _TITLE_MARKERS)
        if form and (base in canon or has_marker):
            out[canonical_number(row.number)] = Edition(base=base, form=form)
    return out


def editions_of(found: Mapping[str, Edition]) -> dict[str, list[tuple[str, Edition]]]:
    """反查: 基础番号 -> [(其它形态的规范番号, Edition)]."""
    grouped: dict[str, list[tuple[str, Edition]]] = {}
    for number, edition in sorted(found.items()):
        grouped.setdefault(edition.base, []).append((number, edition))
    return grouped


def other_edition_numbers(entries: Iterable[CatalogEntry]) -> set[str]:
    """清单里不算独立作品的番号 (规范写法): 其它发行形态, 加上沿用的 DK / TK 限定版判定."""
    rows = list(entries)
    return set(classify_editions(rows)) | limited_edition_numbers(row.number for row in rows)
