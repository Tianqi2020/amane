"""商品版次: 同一部片在 DMM 一系有多个商品 (普通版、特典版、分割版、蓝光版...), 按数据分类, 并按文件片长选出对应的商品.

纯函数, 不读配置、不联网; 来源 (r18.dev 镜像、DMM) 各自把商品整理成 ``EditionProduct`` 再交给这里.
这是「商品版次」, 与另外两个「版本」概念无关: 文件版本 (流出 / 破解 / 无码, 见 ``organize/duplicates.py``) 与
``Metadata.variant`` (同号不同片的兄弟条目).

分类依据数据而不是后缀表: 标题带特典标记、与普通版的片长差都能认出新的后缀; 后缀只在没有普通版片长可比时作辅助.
"""

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from functools import lru_cache
from typing import TYPE_CHECKING

from pydantic import BaseModel

if TYPE_CHECKING:
    # 仅作类型标注; ``crawlers.models`` 反过来导入 ``EditionRef``, 运行时不能互相导入.
    from .models import FileDuration

__all__ = [
    "SPECIAL_SUFFIXES",
    "EditionBasis",
    "EditionKind",
    "EditionPick",
    "EditionProduct",
    "EditionRef",
    "cid_suffix",
    "classify",
    "edition_ref",
    "has_special_suffix",
    "pick_by_duration",
    "sibling_refs",
    "special_marker",
    "special_title",
]


class EditionKind(StrEnum):
    STANDARD = "standard"
    """普通版."""
    SPECIAL = "special"
    """特典版 / 特典映像付き / 加长版: 内容与普通版不同 (片长、标题、封面都可能不同)."""
    PACKAGING = "packaging"
    """蓝光、按需刻录、数量限定附实物等: 内容与普通版相同, 只是包装或赠品."""
    SPLIT = "split"
    """分割版: 普通版的一段, 比普通版短."""
    REMASTER = "remaster"
    """AI / 4K 重制画质版: 内容相同, 画质不同."""


class EditionBasis(StrEnum):
    """选中这个商品的依据."""

    FILE_DURATION = "file_duration"
    """文件实测片长与该商品标称片长吻合."""
    LEGACY_NFO_CID = "legacy_nfo_cid"
    """旧 NFO 里的商品编号带特典后缀."""
    FILENAME_MARKER = "filename_marker"
    """文件名里的特典标记."""
    MIRROR_SIBLING = "mirror_sibling"
    """镜像里同一部片的内容不同商品, 只是记下它存在 (没有按它选版)."""


class EditionRef(BaseModel):
    """来源选中的商品及其版次; 随 ``MediaMetadata`` 进入 ``raw`` 的来源快照 (第一层)."""

    kind: EditionKind
    product_id: str
    """商品编号 (DMM 一系的 cid)."""
    dvd_id: str | None = None
    """商品的品番 (``SDDE-733-V`` 一类); 配信商品多半没有."""
    runtime: int | None = None
    """商品的标称片长 (分钟)."""
    basis: EditionBasis = EditionBasis.FILE_DURATION


@dataclass(frozen=True)
class EditionProduct:
    """一个商品的版次判定所需事实; 来源把自己的行 / 页面整理成它."""

    product_id: str
    suffix: str = ""
    """商品编号里数字之后的字母后缀 (小写); 另起番号的特典版没有."""
    same_number: bool = True
    """商品编号与检索番号是同一个号 (只差后缀); 另起番号的特典版 (``CAWB-078`` 对 ``CAWD-077``) 为假."""
    dvd_id: str | None = None
    service: str | None = None
    """``digital`` / ``mono``; 同柜台的商品互相比对, 并列时配信优先."""
    runtime: int | None = None
    title: str | None = None
    release: date | None = None

    @property
    def is_standard(self) -> bool:
        return self.same_number and not self.suffix


@dataclass(frozen=True)
class EditionPick:
    product: EditionProduct
    kind: EditionKind


#: 数字后跟这些后缀的商品在没有普通版片长可比时视为特典版候选.
SPECIAL_SUFFIXES = frozenset({"v", "ex", "sp"})

_SPECIAL_TITLE = re.compile(r"特典版|特典映像|SP特典|映像特典|未公開映像|SP版", re.IGNORECASE)
"""标题里的特典标记 (NFKC 之后比). 单独的「特典」(FANZA 限定附照片 / 实物) 不算: 那是包装, 内容相同."""
_REMASTER_TITLE = re.compile(r"リマスター")
_FILENAME_MARKER = re.compile(
    r"(?<![A-Za-z0-9])[A-Za-z]{2,6}-?\d{2,5}(?:-(?:V|SP)|V)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
"""文件名里番号后紧跟的 ``-V`` / ``V`` / ``-SP``; 要求后面不再接字母数字, ``SDDE-733.mp4`` 与 ``SDDE-733VR`` 不命中."""
_NUMBER = re.compile(r"([a-zA-Z]+)-?(\d+)")
_TRAILING_SUFFIX = re.compile(r"^(?:-?(?P<suffix>[A-Z]+))?$")

_TOLERANCE_MINUTES = 3
_TOLERANCE_RATIO = 0.03


def _nfkc(text: str | None) -> str:
    return unicodedata.normalize("NFKC", text or "")


def special_title(text: str | None) -> bool:
    """标题带特典标记 (特典版 / 特典映像 / SP特典 ...)."""
    return _SPECIAL_TITLE.search(_nfkc(text)) is not None


def special_marker(text: str | None) -> str | None:
    """文件名或旧 NFO 标题里的特典标记, 返回命中的文字; 没有返回 ``None``.

    两类写法: 标题式的 ``特典版`` / ``SP特典`` 等 (见 ``special_title``), 文件名式的番号后紧跟 ``-V`` / ``V`` / ``-SP``.
    """
    normalized = _nfkc(text)
    for pattern in (_SPECIAL_TITLE, _FILENAME_MARKER):
        match = pattern.search(normalized)
        if match is not None:
            return match.group(0)
    return None


@lru_cache(maxsize=256)
def _cid_pattern(prefix: str, digits: str) -> re.Pattern[str]:
    # 厂商代码 (``1`` / ``118`` / ``h_068``) 可有可无, 番号数字前允许补零, 数字之后的字母是后缀.
    return re.compile(rf"^(?:\d+|[a-z]_\d+)?{re.escape(prefix)}0*{re.escape(digits)}(?P<suffix>[a-z]*)$")


def _parse_number(number: str) -> tuple[str, str] | None:
    match = _NUMBER.search(number)
    if match is None:
        return None
    return match.group(1).lower(), match.group(2).lstrip("0") or "0"


def cid_suffix(number: str, content_id: str) -> str | None:
    """商品编号是检索番号这个号的商品时返回数字之后的字母后缀 (没有后缀为空串), 不是这个号返回 ``None``.

    数字比较去掉补零, 厂商代码任意; ``sdde733`` 与 ``1sdde00733v`` 对 ``SDDE-733`` 分别是 ``""`` 与 ``"v"``,
    ``sdde7330`` 与 ``414sdde00733`` 以外的形态 (别的号) 不命中.
    """
    parsed = _parse_number(number)
    if parsed is None:
        return None
    match = _cid_pattern(*parsed).match(content_id.lower())
    return match.group("suffix") if match is not None else None


def dvd_id_suffix(number: str, dvd_id: str | None) -> str | None:
    """品番是这个号 (含 ``-V`` / ``V`` 后缀) 时返回小写后缀, 否则 ``None``."""
    parsed = _parse_number(number)
    if parsed is None or not dvd_id:
        return None
    prefix, digits = parsed
    match = re.match(rf"^{re.escape(prefix)}-?0*{re.escape(digits)}(?P<rest>.*)$", dvd_id.strip().lower())
    if match is None:
        return None
    rest = _TRAILING_SUFFIX.match(match.group("rest").upper())
    return (rest.group("suffix") or "").lower() if rest is not None else None


def has_special_suffix(content_id: str) -> bool:
    """商品编号带 ``v`` / ``ex`` / ``sp`` 后缀 (旧 NFO 的 ``source_url`` 里的 cid 用它判)."""
    match = re.match(r"^(?:\d+|[a-z]_\d+)?[a-z]+?0*\d+(?P<suffix>[a-z]+)$", content_id.lower())
    return match is not None and match.group("suffix") in SPECIAL_SUFFIXES


def _reference(product: EditionProduct, standards: Sequence[EditionProduct]) -> EditionProduct | None:
    """用来比片长的普通版: 同柜台的优先, 其次片长最接近的."""
    usable = [s for s in standards if s.runtime is not None and s.runtime > 0]
    if not usable or product.runtime is None:
        return None
    runtime = product.runtime
    return min(usable, key=lambda s: (s.service != product.service, abs((s.runtime or 0) - runtime), s.product_id))


def classify(product: EditionProduct, standards: Sequence[EditionProduct]) -> EditionKind:
    """商品的版次.

    1. 同号无后缀: 普通版.
    2. 标题带特典标记: 特典版; 标题带 ``リマスター``: 重制版.
    3. 与普通版片长比: 长出超过 ``max(3 分, 3%)`` 为特典版, 短出同样的量为分割版, 差在其内为包装 (内容相同).
    4. 没有普通版片长可比时: ``v`` / ``ex`` / ``sp`` 后缀按特典版候选, 其余按包装 (不换版).
    """
    if product.is_standard:
        return EditionKind.STANDARD
    title = _nfkc(product.title)
    if _SPECIAL_TITLE.search(title):
        return EditionKind.SPECIAL
    if _REMASTER_TITLE.search(title):
        return EditionKind.REMASTER
    reference = _reference(product, standards)
    if reference is None or reference.runtime is None or product.runtime is None:
        return EditionKind.SPECIAL if product.suffix in SPECIAL_SUFFIXES else EditionKind.PACKAGING
    delta = product.runtime - reference.runtime
    tolerance = max(_TOLERANCE_MINUTES, reference.runtime * _TOLERANCE_RATIO)
    if delta > tolerance:
        return EditionKind.SPECIAL
    if delta < -tolerance:
        return EditionKind.SPLIT
    return EditionKind.PACKAGING


def _gap(product: EditionProduct, file_duration: FileDuration) -> float:
    return abs((product.runtime or 0) * 60.0 - file_duration.seconds)


def _order(product: EditionProduct, file_duration: FileDuration) -> tuple[float, bool, str]:
    return (_gap(product, file_duration), product.service != "digital", product.product_id)


def pick_by_duration(
    standards: Sequence[EditionProduct], editions: Sequence[EditionProduct], file_duration: FileDuration
) -> EditionPick | None:
    """按文件片长选商品; 没有结论返回 ``None`` (调用方保持原来的选择).

    - 普通版有与文件吻合的: 选它 (配信优先, 其次最接近). 内容相同的包装版与重制版从不参与换版.
    - 普通版都不吻合时, 在特典版与分割版里选吻合且最接近的; 并列的候选来自不同后缀 (分不出是哪一个) 时不选.
    """
    matching = [s for s in standards if file_duration.matches(s.runtime) is True]
    if matching:
        # 配信优先 (与 r18.dev 的主行选择一致), 其次最接近.
        best = min(matching, key=lambda s: (s.service != "digital", _gap(s, file_duration), s.product_id))
        return EditionPick(best, EditionKind.STANDARD)
    candidates: list[tuple[EditionProduct, EditionKind]] = []
    for product in editions:
        kind = classify(product, standards)
        if kind in (EditionKind.SPECIAL, EditionKind.SPLIT) and file_duration.matches(product.runtime) is True:
            candidates.append((product, kind))
    if not candidates:
        return None
    best_gap = min(_gap(p, file_duration) for p, _ in candidates)
    tied = [(p, k) for p, k in candidates if _gap(p, file_duration) == best_gap]
    if not _one_edition([p for p, _ in tied]):
        return None
    product, kind = min(tied, key=lambda item: _order(item[0], file_duration))
    return EditionPick(product, kind)


def _one_edition(products: Sequence[EditionProduct]) -> bool:
    """并列的候选是同一个版次: 同号的候选后缀是同一个短后缀的延伸 (``sp`` 与带包装赠品的 ``sptk``; 同一商品的配信与实体两个柜台后缀相同),
    另起番号的候选标题相同 (同一商品的两个柜台). 后缀互不相干 (``v`` 与 ``ex``) 就分不出是哪一个."""
    same = [p for p in products if p.same_number]
    other = [p for p in products if not p.same_number]
    if same and other:
        return False
    if other:
        return len({p.title for p in other}) == 1
    base = min((p.suffix for p in same), key=len)
    return all(p.suffix.startswith(base) for p in same)


def sibling_refs(standards: Sequence[EditionProduct], others: Sequence[EditionProduct]) -> list[EditionRef]:
    """同一部片里内容不同的商品 (特典版与分割版) 的记录, 随来源快照一起存 (第一层): 之后没有商品与文件片长吻合时, 靠它认出「这部片确有特典版」."""
    refs: list[EditionRef] = []
    for product in others:
        kind = classify(product, standards)
        if kind in (EditionKind.SPECIAL, EditionKind.SPLIT):
            refs.append(
                EditionRef(
                    kind=kind,
                    product_id=product.product_id,
                    dvd_id=product.dvd_id,
                    runtime=product.runtime,
                    basis=EditionBasis.MIRROR_SIBLING,
                )
            )
    return refs


def edition_ref(
    pick: EditionPick, *, dvd_id: str | None = None, basis: EditionBasis = EditionBasis.FILE_DURATION
) -> EditionRef:
    """选中的商品 → 写进来源快照的版次记录; ``dvd_id`` 给出时优先 (配信商品没有品番, 取同后缀实体商品的)."""
    product = pick.product
    return EditionRef(
        kind=pick.kind,
        product_id=product.product_id,
        dvd_id=dvd_id or product.dvd_id,
        runtime=product.runtime,
        basis=basis,
    )
