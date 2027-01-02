"""商品版次: 同一部片在 DMM 一系有多个商品 (普通版、特典版、分割版、蓝光版...), 按数据分类, 并按文件片长选出对应的商品.

纯函数, 不读配置、不联网; 来源 (r18.dev 镜像、DMM) 各自把商品整理成 ``EditionProduct`` 再交给这里.
这是「商品版次」, 与另外两个「版本」概念无关: 文件版本 (流出 / 破解 / 无码, 见 ``organize/duplicates.py``) 与
``Metadata.variant`` (同号不同片的兄弟条目).

分类依据数据而不是后缀表: 标题带特典标记、与普通版的片长差都能认出新的后缀; 后缀只在没有普通版片长可比时作辅助.
"""

import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from typing import TYPE_CHECKING

from pydantic import BaseModel

if TYPE_CHECKING:
    # 仅作类型标注; ``crawlers.models`` 反过来导入 ``EditionRef``, 运行时不能互相导入.
    from .models import FileDuration

__all__ = [
    "BLURAY_SUFFIXES",
    "FORMAT_KINDS",
    "REISSUE_EVIDENCE_DAYS",
    "REISSUE_SUFFIXES",
    "REMASTER_SUFFIXES",
    "SPECIAL_SUFFIXES",
    "CidParts",
    "EditionBasis",
    "EditionKind",
    "EditionPick",
    "EditionProduct",
    "EditionRef",
    "ProductKey",
    "cid_edition_kind",
    "cid_format_kind",
    "cid_suffix",
    "classify",
    "edition_ref",
    "has_special_suffix",
    "image_cid",
    "is_edition_label_series",
    "is_edition_of",
    "is_reissue_cid",
    "late_enough_for_reissue",
    "marker_kind",
    "parse_cid",
    "parse_day",
    "pick_by_duration",
    "sibling_refs",
    "special_marker",
    "special_title",
    "strip_edition_markers",
    "strip_markers",
    "tight",
    "tight_runtime",
    "url_cid",
    "url_format_kind",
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
    REISSUE = "reissue"
    """再版 / 廉价版 / 复刻 (DMM 商品编号带 ``so`` / ``dod`` 等后缀): 内容与普通版相同, 发售日是重新上架的日期, 不是这部片的实体发售日."""
    BLURAY = "bluray"
    """蓝光版 (DMM 商品编号后缀 ``bod``、标题「（ブルーレイディスク）」): 内容与普通版相同, 但封面带蓝光盒的上下边框、发售日是蓝光的日期, 标题带格式标记.
    不是再版 (``bod`` 曾误列在 ``REISSUE_SUFFIXES``): 有普通版时商品级字段与封面都不取它 (``aggregate/edition_decision`` 降级)."""
    RENTAL = "rental"
    """租赁版 (DMM ``/rental/`` 详情页、商品编号尾带 ``r``): 内容与普通版相同, 只是租赁盘; 同蓝光版一样有普通版时不取它的商品级字段与封面."""


class EditionBasis(StrEnum):
    """选中这个商品的依据."""

    FILE_DURATION = "file_duration"
    """文件实测片长与该商品标称片长吻合."""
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


def source_edition(ref: EditionRef | None) -> EditionRef | None:
    """来源自己标的版次 (商品编号 / 标题标记); 旧版本引擎推断后写进快照的版次 (``mirror_sibling`` 且没有商品编号) 不算来源事实, 返回 ``None``."""
    if ref is None:
        return None
    if ref.basis is EditionBasis.MIRROR_SIBLING and not ref.product_id:
        return None
    return ref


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
    evidence_only: bool = False
    """只作证据 (记进 ``edition_candidates``), 不能被选为商品: 另起番号的特典版没有演员 / 标题 / 片长三项佐证时."""

    @property
    def is_standard(self) -> bool:
        return self.same_number and not self.suffix


def is_edition_label_series(name: str | None) -> bool:
    """来源给的「系列」其实是版本 / 企划标记 (DMM 的「AIリマスター（SODクリエイト）」这类): 整个名字只由リマスター / 再編集字样与片商括号组成.

    リマスター版的系列应取原作系列 (``_resolve_scalars`` 跳过这种取值, 链上别的来源给了原作系列就用它), 它本身不当系列.
    名字里另有内容 (「リマスター姫」「リマスター学園」) 不命中."""
    if not name:
        return False
    return _EDITION_LABEL_SERIES.fullmatch(unicodedata.normalize("NFKC", name).strip()) is not None


@dataclass(frozen=True)
class EditionPick:
    product: EditionProduct
    kind: EditionKind


#: 数字后跟这些后缀的商品在没有普通版片长可比时视为特典版候选.
SPECIAL_SUFFIXES = frozenset({"v", "ex", "sp"})

#: 商品编号数字之后的这些后缀只是「可能是再版」的线索, 单凭后缀不判再版 (``7gvg268so`` 是再版, 而 ``nsps675so`` 与原版同日): 必须再有日期证据
#: (本站实体日比别的站 / 原版的日期晚 ``REISSUE_EVIDENCE_DAYS`` 天以上, 见 ``late_enough_for_reissue``), 才当重新上架日.
#: 开发库快照统计 (B10 C2): ``so`` 605 个里 582 个与别的站只差 14 天内、仅 23 个 (多为 GVG 系) 晚一年以上; ``bod`` 是蓝光 (不是再版, 见 ``BLURAY_SUFFIXES``); ``dod`` ``re`` ``rejo`` 库里没有样本.
REISSUE_SUFFIXES = frozenset({"so", "dod", "re", "rejo"})
BLURAY_SUFFIXES = frozenset({"bod"})
"""商品编号数字之后的蓝光后缀 (``118abp00937bod``: ABP-937 的蓝光版). 单凭它就判蓝光版: DMM 的 ``bod`` 商品标题都带「（ブルーレイディスク）」."""
REISSUE_EVIDENCE_DAYS = 365
"""后缀线索之外还要有的日期证据: 本站实体日比别的站 / 原版的日期晚这么多天以上."""


def parse_day(value: str | None) -> date | None:
    """``YYYY-M-D`` / ``YYYY/MM/DD`` (补零与否都行) 的日期; 解析不了为 ``None``."""
    match = re.search(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", value or "")
    if match is None:
        return None
    try:
        return date(int(match[1]), int(match[2]), int(match[3]))
    except ValueError:
        return None


def late_enough_for_reissue(own: date | None, others: Iterable[date | None]) -> bool:
    """再版后缀的日期证据: ``own`` 比 ``others`` 里最早的日期晚 ``REISSUE_EVIDENCE_DAYS`` 天以上. 没有可比的日期时为假."""
    days = [d for d in others if d is not None]
    return own is not None and bool(days) and (own - min(days)).days >= REISSUE_EVIDENCE_DAYS


REMASTER_SUFFIXES = frozenset({"ai"})
"""商品编号后缀: AI 高画质重制."""

_SPECIAL_TITLE = re.compile(r"特典版|特典映像|SP特典|映像特典|未公開映像|SP版|おまけ映像", re.IGNORECASE)
"""标题里的特典标记 (NFKC 之后比). 单独的「特典」(FANZA 限定附照片 / 实物) 不算: 那是包装, 内容相同.
「おまけ映像」是 MGS 版的加长 (【MGSだけのおまけ映像付き+15分】), 本编之外多出影像."""
_BONUS_DISC = re.compile(
    r"[+＋]?\s*(?:(?:SP特典|特典映像|映像特典|未公開映像)\s*)?(?:DVD|ディスク|BD|Blu-?ray)\s*付き?|特典\s*(?:DVD|ディスク|BD)",
    re.IGNORECASE,
)
"""随盘附赠的另一张盘 (「未公開映像DVD付き」「特典DVD」): 是包装, 本编内容不变, 不算特典版 (ABP-576: 文件是 MGS +30 分版, 标题被换成 prestige 的
「…3＋未公開映像DVD付き」). 附赠盘里的「特典映像」「未公開映像」字样不当版次标记."""
_REMASTER_TITLE = re.compile(r"リマスター")
_EDITION_LABEL_SERIES = re.compile(
    r"(?:AI|HD|4K|UHD)?\s*(?:リマスター|再編集)(?:版|作品|シリーズ)?\s*(?:[（(][^）)]*[）)])?",
    re.IGNORECASE,
)
_FILENAME_MARKER = re.compile(
    r"(?<![A-Za-z0-9])[A-Za-z]{2,6}-?\d{2,5}(?:-(?:V|SP)|V)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
"""文件名里番号后紧跟的 ``-V`` / ``V`` / ``-SP``; 要求后面不再接字母数字, ``SDDE-733.mp4`` 与 ``SDDE-733VR`` 不命中."""
_BRACKETS = re.compile(r"【[^】]*】|[（(][^）)]*[）)]")
_NUMBER = re.compile(r"([a-zA-Z]+)-?(\d+)")
_TRAILING_SUFFIX = re.compile(r"^(?:-?(?P<suffix>[A-Z]+))?$")

_TOLERANCE_MINUTES = 3
_TOLERANCE_RATIO = 0.03
_WEAK_RATIO = 0.10
"""没有标题标记、后缀也不是 ``v`` / ``ex`` / ``sp`` 的商品比普通版长多少才算特典版."""


def _nfkc(text: str | None) -> str:
    return unicodedata.normalize("NFKC", text or "")


def _edition_text(text: str | None) -> str:
    """NFKC 之后去掉随盘附赠盘的写法 (``_BONUS_DISC``), 用来找特典版标记."""
    return _BONUS_DISC.sub(" ", _nfkc(text))


def special_title(text: str | None) -> bool:
    """标题带特典标记 (特典版 / 特典映像 / SP特典 ...)."""
    return _SPECIAL_TITLE.search(_edition_text(text)) is not None


def strip_markers(title: str | None) -> str:
    """标题去掉特典 / 重制标记、``【…】`` 与括号、空白后的全文 (NFKC): 比两个标题是不是同一部片."""
    text = _BRACKETS.sub("", _edition_text(title))
    text = _SPECIAL_TITLE.sub("", text)
    return re.sub(r"\s+", "", text)


def special_marker(text: str | None) -> str | None:
    """文件名或旧 NFO 标题里的特典标记, 返回命中的文字; 没有返回 ``None``.

    两类写法: 标题式的 ``特典版`` / ``SP特典`` 等 (见 ``special_title``), 文件名式的番号后紧跟 ``-V`` / ``V`` / ``-SP``.
    """
    normalized = _edition_text(text)
    for pattern in (_SPECIAL_TITLE, _FILENAME_MARKER):
        match = pattern.search(normalized)
        if match is not None:
            return match.group(0)
    return None


def _parse_number(number: str) -> tuple[str, str] | None:
    match = _NUMBER.search(number)
    if match is None:
        return None
    return match.group(1).lower(), match.group(2).lstrip("0") or "0"


_CID = re.compile(r"^(?P<store>\d+|[a-z]_\d+)?(?P<body>[a-z]+?)0*(?P<digits>\d+)(?P<suffix>[a-z]*)$")


type ProductKey = tuple[str, str, str]


@dataclass(frozen=True)
class CidParts:
    """商品编号的拆解 (全仓库唯一的 cid 解析): ``1sdde00733v`` → 店铺前缀 ``1``、字母前缀 ``sdde``、数字 ``733`` (去补零)、后缀 ``v``."""

    store: str
    prefix: str
    digits: str
    suffix: str

    @property
    def product(self) -> ProductKey:
        """同一商品编号的键: 店铺前缀、字母前缀、数字 (不看补零与后缀). 番号相同而店铺前缀不同的是不同的片."""
        return self.store, self.prefix, self.digits


def parse_cid(content_id: str) -> CidParts | None:
    """拆商品编号; 拆不出 (没有字母前缀或没有数字) 返回 ``None``. 后缀是数字之后的全部字母, 不限长度."""
    match = _CID.match(content_id.lower())
    if match is None:
        return None
    return CidParts(match["store"] or "", match["body"], match["digits"].lstrip("0") or "0", match["suffix"])


_URL_CID = re.compile(r"(?:cid|id|content)=([^/&?]+)")


def url_cid(url: str) -> str | None:
    """详情页地址 (或旧 NFO 里的来源地址) 里的商品编号 (小写); 取 cid / id / content 查询参数."""
    match = _URL_CID.search(url)
    return match.group(1).lower() if match else None


def is_edition_of(content_id: str, bases: Sequence[str]) -> bool:
    """``content_id`` 与 ``bases`` 里某个 cid 同店铺前缀、同字母前缀、同数字 (只差补零与后缀); 索引键去 0 会撞号, 这里按原样核对."""
    parts = parse_cid(content_id)
    if parts is None:
        return False
    for base in bases:
        other = parse_cid(base)
        if other is not None and (other.store, other.prefix, other.digits) == (parts.store, parts.prefix, parts.digits):
            return True
    return False


def cid_suffix(number: str, content_id: str) -> str | None:
    """商品编号是检索番号这个号的商品时返回数字之后的字母后缀 (没有后缀为空串), 不是这个号返回 ``None``.

    数字比较去掉补零, 店铺前缀任意; ``sdde733`` 与 ``1sdde00733v`` 对 ``SDDE-733`` 分别是 ``""`` 与 ``"v"``,
    ``sdde7330`` 这类别的号不命中.
    """
    parsed = _parse_number(number)
    parts = parse_cid(content_id)
    if parsed is None or parts is None or (parts.prefix, parts.digits) != parsed:
        return None
    return parts.suffix


_NUMBER_SPLIT = re.compile(r"^(?P<prefix>.*?)-?(?P<digits>\d+)$")


_IMAGE_SUFFIXES = frozenset({"", "pl", "ps", "jp", "pb", "pt", "p", "l", "s", "b"})
"""商品图文件名里数字之后的已知图片后缀 (``pl`` 大图 / ``ps`` 小图 / ``jp`` 样张 / ``pb`` ``pt`` 等); 不在其中的字母尾巴 (版次后缀
``v`` / ``ex`` / ``sp`` / ``re`` 等) 说明图可能属于别的版次, 不算番号自证."""
_STILL_INDEX = re.compile(r"^[-_]\d")


def url_names_number(url: str, number: str) -> bool:
    """图片 / 页面网址 (路径部分) 里带着本片的番号: 字母前缀 + 数字, 允许补零、前面带店铺数字或字母前缀.

    ``1stars813pl.jpg`` / ``1DT-VDD174.jpg`` / ``h_491fsbk00006pl.jpg`` 对 ``STARS-813`` / ``VDD-174`` / ``FSBK-006`` 命中;
    判法: 逐个路径段 (去掉域名与查询串) 找 ``前缀[-_]?0*数字``, 左边不能紧挨字母 (``sis`` 不命中 ``ssis``),
    右边不能再接数字 (813 不命中 8130); 数字之后的字母只放行已知图片后缀 (``_IMAGE_SUFFIXES``), 带版次后缀的
    (``sdde733vpl.jpg`` 是特典版的图) 不算自证; 数字后直接跟 ``-N`` 序号的 (``abp-123-4.jpg`` 一类剧照序号) 也不算.
    番号拆不出字母前缀或数字时为假.
    """
    match = _NUMBER_SPLIT.match(re.sub(r"[^0-9a-z-]", "", number.lower().replace("_", "-")))
    if match is None or not re.search(r"[a-z]", match["prefix"]):
        return False
    prefix = re.sub(r"[^0-9a-z]", "", match["prefix"])
    digits = match["digits"].lstrip("0") or "0"
    pattern = re.compile(rf"(?<![a-z]){re.escape(prefix)}[-_]?0*{re.escape(digits)}(?!\d)(?P<tail>[a-z]*)(?P<rest>.*)")
    path = re.sub(r"^[a-z][a-z0-9+.-]*://[^/]*", "", url.lower().split("?", 1)[0].split("#", 1)[0])
    for segment in path.split("/"):
        for found in pattern.finditer(segment):
            if found["tail"] not in _IMAGE_SUFFIXES:
                continue
            if _STILL_INDEX.match(found["rest"]):
                continue
            return True
    return False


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


_IMAGE_CID = re.compile(r"/(?:mono|digital)/(?:movie|video)/(?:adult/)?([a-z0-9_]+)/", re.IGNORECASE)


def image_cid(url: str) -> str | None:
    """DMM 商品图地址里的商品编号 (小写): ``.../mono/movie/adult/7gvg268so/7gvg268sopl.jpg`` → ``7gvg268so``; 不是 DMM 商品图返回 ``None``."""
    match = _IMAGE_CID.search(url)
    return match.group(1).lower() if match else None


def is_reissue_cid(content_id: str) -> bool:
    """商品编号带再版后缀 (``REISSUE_SUFFIXES``)."""
    parts = parse_cid(content_id)
    return parts is not None and parts.suffix in REISSUE_SUFFIXES


def has_special_suffix(content_id: str) -> bool:
    """商品编号带 ``v`` / ``ex`` / ``sp`` 后缀 (旧 NFO 的 ``source_url`` 里的 cid 用它判)."""
    parts = parse_cid(content_id)
    return parts is not None and parts.suffix in SPECIAL_SUFFIXES


def _reference(product: EditionProduct, standards: Sequence[EditionProduct]) -> EditionProduct | None:
    """用来比片长的普通版: 同柜台的优先, 其次片长最接近的."""
    usable = [s for s in standards if s.runtime is not None and s.runtime > 0]
    if not usable or product.runtime is None:
        return None
    runtime = product.runtime
    return min(usable, key=lambda s: (s.service != product.service, abs((s.runtime or 0) - runtime), s.product_id))


def tight_runtime(runtime: int | float | None, file_duration: FileDuration) -> bool:
    """文件实测片长与标称片长 (分钟) 贴合: 差不超过 ``max(3 分, 3%)``. 比用户设的容差 (默认 10% 与 5 分取大) 紧, 专用于在普通版与特典版之间分辨;
    也是「要不要去找别的版次」的门槛: 文件与选定商品不贴合就找, 即使它仍在用户容差内 (SDDE-733 的 163.6 分文件对配信普通版 149 分)."""
    if runtime is None or runtime <= 0:
        return False
    return abs(runtime * 60.0 - file_duration.seconds) <= tight_window(runtime) * 60.0


def tight_window(runtime: int | float) -> float:
    """贴合窗口 (分钟): ``max(3, 3% * runtime)``."""
    return max(_TOLERANCE_MINUTES, runtime * _TOLERANCE_RATIO)


def tight(product: EditionProduct, file_duration: FileDuration) -> bool:
    return tight_runtime(product.runtime, file_duration)


def classify(product: EditionProduct, standards: Sequence[EditionProduct]) -> EditionKind:
    """商品的版次.

    1. 同号无后缀: 普通版.
    2. 标题带特典标记: 特典版; 标题带 ``リマスター``: 重制版.
    3. 与普通版片长比: 短出超过 ``max(3 分, 3%)`` 为分割版; 长出超过门槛为特典版 (后缀是 ``v`` / ``ex`` / ``sp`` 时门槛同样是
       ``max(3 分, 3%)``, 其余后缀与另起番号的商品没有标题标记佐证, 门槛提到 ``max(3 分, 10%)``), 差在其内为包装 (内容相同).
    4. 没有普通版片长可比时: ``v`` / ``ex`` / ``sp`` 后缀按特典版候选, 其余按包装 (不换版).
    """
    if product.is_standard:
        return EditionKind.STANDARD
    title = _edition_text(product.title)
    if _SPECIAL_TITLE.search(title):
        return EditionKind.SPECIAL
    if _REMASTER_TITLE.search(title):
        return EditionKind.REMASTER
    reference = _reference(product, standards)
    if reference is None or reference.runtime is None or product.runtime is None:
        return EditionKind.SPECIAL if product.suffix in SPECIAL_SUFFIXES else EditionKind.PACKAGING
    delta = product.runtime - reference.runtime
    shorter = max(_TOLERANCE_MINUTES, reference.runtime * _TOLERANCE_RATIO)
    ratio = _TOLERANCE_RATIO if product.suffix in SPECIAL_SUFFIXES else _WEAK_RATIO
    longer = max(_TOLERANCE_MINUTES, reference.runtime * ratio)
    if delta > longer:
        return EditionKind.SPECIAL
    if delta < -shorter:
        return EditionKind.SPLIT
    return EditionKind.PACKAGING


def _gap(product: EditionProduct, file_duration: FileDuration) -> float:
    return abs((product.runtime or 0) * 60.0 - file_duration.seconds)


_TIE_SECONDS = 1.0
"""两个候选与文件的片长差在这个秒数内算「差距相同」."""
_AMBIGUOUS_SECONDS = 60.0
"""片长分不开的两个版次, 离文件的差距相差不超过这么多秒就分不出谁更接近, 不换版."""


def _pool_pick(pool: Sequence[tuple[EditionProduct, EditionKind]], file_duration: FileDuration) -> EditionPick | None:
    """(fork) 同一档口径里的候选 (普通版与内容不同的版次一起) 选片长最接近文件的; 没有结论返回 ``None``.

    - 差距相同 (``_TIE_SECONDS`` 内) 且是不同版次: 分不出, 不选 (调用方保持原来的选择).
    - 差距相同的是同一版次的实体与配信: 实体 (非 ``digital``) 先; 再按商品编号.
    - 与最接近的候选不是同一版次、片长又分不开 (差不超过 2 倍贴合窗口, 见 ``_roughly_same_length``) 的候选, 离文件的差距相差不到
      ``_AMBIGUOUS_SECONDS`` 时, 贴合只是巧合: 最接近的是普通版就选它; 是特典 / 分割版而对手里有普通版则退回最接近的普通版;
      两个都不是普通版就不选.
    """
    items = sorted(pool, key=lambda item: (_gap(item[0], file_duration), item[0].product_id))
    top = _gap(items[0][0], file_duration)
    tied = [item for item in items if _gap(item[0], file_duration) - top <= _TIE_SECONDS]
    if len({kind is EditionKind.STANDARD for _, kind in tied}) > 1 or not _one_edition([p for p, _ in tied]):
        return None
    best, best_kind = min(tied, key=lambda item: (item[0].service == "digital", item[0].product_id))
    for other, other_kind in items:
        if (other, other_kind) in tied:
            continue
        if _gap(other, file_duration) - top > _AMBIGUOUS_SECONDS:
            break
        if _same_edition(best, best_kind, other, other_kind):
            continue
        if _roughly_same_length(best, other):
            if best_kind is EditionKind.STANDARD:
                continue
            if other_kind is EditionKind.STANDARD:
                return EditionPick(other, EditionKind.STANDARD)
            return None
    return EditionPick(best, best_kind)


def _same_edition(a: EditionProduct, a_kind: EditionKind, b: EditionProduct, b_kind: EditionKind) -> bool:
    if (a_kind is EditionKind.STANDARD) != (b_kind is EditionKind.STANDARD):
        return False
    return a_kind is EditionKind.STANDARD or _one_edition([a, b])


def _roughly_same_length(a: EditionProduct, b: EditionProduct) -> bool:
    """两个商品的片长差不超过 2 倍贴合窗口 (从片长上分不开). 缺片长时当作分得开."""
    if not a.runtime or not b.runtime:
        return False
    return abs(a.runtime - b.runtime) <= 2 * tight_window(max(a.runtime, b.runtime))


def pick_by_duration(
    standards: Sequence[EditionProduct], editions: Sequence[EditionProduct], file_duration: FileDuration
) -> EditionPick | None:
    """按文件片长选商品; 没有结论返回 ``None`` (调用方保持原来的选择). 内容相同的包装版与重制版从不参与换版.

    (fork) 容差内最接近的最优先 (用户 12-21: 「如果有多部在容差范围以内，最接近的最优先」). 分两档口径, 先紧后宽:

    1. 紧窗口 (``tight``, 差不超过 ``max(3 分, 3%)``): 普通版与内容不同的版次 (特典版 / 分割版) 里贴合的一起比, 选片长离文件最近的 (``_pool_pick``).
    2. 没有一个贴合时回落到用户的容差: 同样一起比, 选最接近的.

    不再「普通版贴合就先选普通版」「配信压过更接近」: 配信 149 与实体 145 的普通版对 145 分的文件选实体. 差距相同时先实体版; 差距相同又是不同版次、
    或两个版次片长分不开而差距相差不到 1 分钟时不换版 (``_pool_pick``).
    """
    different = [
        (p, kind)
        for p in editions
        if not p.evidence_only and (kind := classify(p, standards)) in (EditionKind.SPECIAL, EditionKind.SPLIT)
    ]
    candidates = [(s, EditionKind.STANDARD) for s in standards if s.runtime is not None and s.runtime > 0] + different
    close = [(p, k) for p, k in candidates if tight(p, file_duration)]
    if close:
        return _pool_pick(close, file_duration)
    within = [(p, k) for p, k in candidates if file_duration.matches(p.runtime) is True]
    if within:
        return _pool_pick(within, file_duration)
    return None


def _one_edition(products: Sequence[EditionProduct]) -> bool:
    """并列的候选是同一个版次: 同号的候选后缀是同一个短后缀的延伸 (``sp`` 与带包装赠品的 ``sptk``; 同一商品的配信与实体两个柜台后缀相同),
    另起番号的候选标题相同 (同一商品的两个柜台). 后缀互不相干 (``v`` 与 ``ex``, 分割版 ``a`` 与 ``b``) 就分不出是哪一个."""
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


_REMASTER_MARK = re.compile(
    r"(?:AI|ＡＩ)?\s*リマスター|4K\s*(?:リマスター|高画質|UHD)|AI\s*(?:高画質|アップコン|化)|高画質化"
)
_REISSUE_MARK = re.compile(r"再販|再版|廉価版|復刻|アンコール版|ベスト版|【[^】]*アウトレット[^】]*】")
"""「アウトレット」只认【】括号里的商品标注 (DMM / 駿河屋的写法); 正文里的「アウトレットモール」等不当再版标记."""


def has_reissue_mark(title: str) -> bool:
    """(fork) 标题带再版标记 (``_REISSUE_MARK``)."""
    return _REISSUE_MARK.search(_nfkc(title)) is not None


_PACKAGING_MARK = re.compile(
    r"[+＋]\s*通販限定特典(?:付き?)?|通販限定特典付き?|特典(?:DVD|ディスク)?付き?|生写真\s*(?:\d+\s*枚)?付き?|【(?:FANZA|DMM)限定】|【数量限定】"
)
"""包装版标记: 实物赠品与 DMM 通販的限定商品 (【数量限定】【FANZA限定】附照片、海报等, 本编内容与普通版相同)."""
_BLURAY_MARK = re.compile(r"[（(]\s*(?:ブルーレイディスク|Blu-?ray(?:\s*Disc)?)\s*[）)]", re.IGNORECASE)
"""标题里的蓝光标记 (DMM 蓝光商品的标题尾巴「（ブルーレイディスク）」). 「（BOD）」由「标题清洗词表」(``DEFAULT_TITLE_NOISE_PATTERNS``) 管, 用户可改, 不在这里."""
_MARKER_BRACKET = re.compile(
    r"【[^】]*(?:リマスター|再販|再版|廉価版|アウトレット|復刻|特典|4K|高画質|おまけ映像)[^】]*】|【(?:FANZA|DMM|数量)限定】"
)


def marker_kind(title: str | None) -> EditionKind | None:
    """标题里的版次标记: 重制 (リマスター / 4K / AI) > 再版 (再販 / 廉価版 / 復刻) > 特典版 (特典映像 / SP特典版) > 包装版 (＋通販限定特典付き
    这类实物赠品); 没有标记返回 ``None``. 「豪華版」「完全版」不在这里 (只有站间有写有不写时才算, 见 ``aggregate/edition_decision``)."""
    text = _nfkc(title)
    if _REMASTER_MARK.search(text):
        return EditionKind.REMASTER
    if _REISSUE_MARK.search(text):
        return EditionKind.REISSUE
    if _SPECIAL_TITLE.search(_BONUS_DISC.sub(" ", text)):
        return EditionKind.SPECIAL
    if _PACKAGING_MARK.search(text) or _BONUS_DISC.search(text):
        return EditionKind.PACKAGING
    if _BLURAY_MARK.search(text):
        return EditionKind.BLURAY
    return None


def strip_edition_markers(title: str | None) -> str | None:
    """标题去掉版次标记 (跨版次取来的标题不带别的版次的标记): 带标记的【…】整段去掉, 行尾 / 行首裸写的标记词与「＋通販限定特典付き」去掉."""
    if title is None:
        return None
    text = _MARKER_BRACKET.sub("", title)
    text = _BLURAY_MARK.sub("", text)
    for pattern in (_BONUS_DISC, _PACKAGING_MARK, _REMASTER_MARK, _REISSUE_MARK, _SPECIAL_TITLE):
        text = pattern.sub("", text)
    return re.sub(r"\s+", " ", text).strip(" 　-－・")


def cid_edition_kind(content_id: str) -> EditionKind | None:
    """商品编号后缀对应的版次: ``ai`` 重制, ``v`` / ``ex`` / ``sp`` 特典版, ``bod`` 蓝光 / 尾带 ``r`` 租赁 (``cid_format_kind``); 无后缀或不认识返回 ``None``.

    ``so`` / ``dod`` 等再版后缀 (``REISSUE_SUFFIXES``) 只是线索, 单凭后缀不判再版, 这里不返回 (见 ``late_enough_for_reissue``)."""
    parts = parse_cid(content_id)
    if parts is None or not parts.suffix:
        return None
    if parts.suffix in REMASTER_SUFFIXES:
        return EditionKind.REMASTER
    if parts.suffix in SPECIAL_SUFFIXES:
        return EditionKind.SPECIAL
    return cid_format_kind(content_id)


def cid_format_kind(content_id: str, url: str | None = None) -> EditionKind | None:
    """商品编号 / 详情页地址对应的格式版次: ``bod`` (``bodr`` 租赁蓝光) 蓝光, 地址在 ``/rental/`` 下或编号尾带单个 ``r`` 租赁; 都不是返回 ``None``.

    蓝光与租赁是内容与普通版相同的另一种商品 (封面不同、日期不同), 不是再版也不是特典版, 单独成类."""
    kind = url_format_kind(url) if url else None
    parts = parse_cid(content_id)
    if parts is None:
        return kind
    suffix = parts.suffix
    if suffix in BLURAY_SUFFIXES:
        return EditionKind.BLURAY
    if suffix.endswith("r") and suffix[:-1] in BLURAY_SUFFIXES:
        return EditionKind.BLURAY  # ``bodr``: 蓝光的租赁版, 仍是蓝光 (封面带蓝框)
    return EditionKind.RENTAL if suffix == "r" else kind


def url_format_kind(url: str | None) -> EditionKind | None:
    """详情页地址属于租赁柜台 (``/rental/``) 为租赁版, 否则 ``None``; 蓝光要看商品编号 (``cid_format_kind``) 或标题."""
    return EditionKind.RENTAL if url and "/rental/" in url else None


FORMAT_KINDS = frozenset({EditionKind.BLURAY, EditionKind.RENTAL})
"""内容与普通版相同、只是格式 (蓝光 / 租赁) 不同的版次: 有普通版时商品级字段与封面不取它们."""

_REMASTER_SERIES = re.compile(r"リマスター|ﾘﾏｽﾀｰ|re-?master", re.IGNORECASE)


def is_remaster_series(name: str | None) -> bool:
    """系列名是重制版商品自带的 (「AIリマスター（片商）」一类): 重制版归入原版的系列, 这样的系列名不当系列用."""
    return bool(name) and _REMASTER_SERIES.search(name or "") is not None
