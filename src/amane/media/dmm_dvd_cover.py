"""DMM 搜不到时按图床规则直接拼 DVD 封面地址去探测 (本 fork 新增, 见 docs/dev/lineage.md「DMM 图床直取」).

DMM 已不上架 (搜不到、详情页 404) 的片, 图床上的商品图常常还在: ``pics.dmm.co.jp/mono/movie/adult/<cid>/<cid>pl.jpg`` (高清副本
``awsimgsrc.dmm.co.jp/pics_dig/mono/movie/<cid>/<cid>pl.jpg``). DVD 的 cid 是 ``店铺前缀 + 字母前缀 + 数字 (补零到 3 位) + 版次后缀``,
如 ``1sdde733`` (普通版)、``1sdde733v`` (特典版 SDDE-733-V).

cid 不能只凭番号猜, 必须有依据, 按可信度依次:

1. 别的站给出的这部片的 DMM 商品编号: r18dev 的商品编号 (``1sdde00733v``, 配信形态数字补零到 5 位)、第一层快照里的版次商品编号、
   外部 ID、别的站直接引用的 DMM 图床地址; 取其店铺前缀与字母前缀, 数字补零成 DVD 的形态;
2. 库里同厂牌 (字母前缀) 其他片已用过的 DMM 图床 cid: 取店铺前缀与补零宽度, 拼上这部片的数字.

拼出的每个候选都要探测: 状态 200、不是「没有图」占位图 (pics 缺图是 302 到 now_printing, aws 缺图是 404) 才算存在.
版次要对上: 影片是特典版 (``SDDE-733-V``) 就拼带 ``v`` 的 cid, 普通版拼不带后缀的; 版次未知按普通版. 普通版与特典版两个都探测
(``probe_editions``), 供对照; 只有与影片版次相同的那张会被采用.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ..crawlers.editions import (
    EditionRef,
    cid_suffix,
    image_cid,
    parse_cid,
    source_edition,
)
from ..crawlers.sites.dmm_cdn import cid_image_candidates
from .placeholders import is_placeholder_url

if TYPE_CHECKING:
    from ..net.http import WebClient

MIN_DIGITS = 3
"""DVD cid 数字部分至少补零到几位."""

MIN_COVER_BYTES = 20_000
"""应答带长度时低于它不算封面 (占位图与错误页都很小)."""

BASIS_PRODUCT = "product_cid"
BASIS_MAKER = "maker_prefix"


@dataclass(frozen=True)
class CidChoice:
    cid: str
    basis: str
    """``product_cid`` (别的站给的这部片的商品编号) / ``maker_prefix`` (库里同厂牌其他片的 cid 规律)."""
    evidence: str
    """依据: 别的站给的商品编号 / 同厂牌的某个 cid."""


@dataclass(frozen=True)
class DvdCover:
    cid: str
    url: str
    basis: str
    evidence: str
    suffix: str


def _split_number(number: str) -> tuple[str, str] | None:
    """番号 → (小写字母前缀, 去补零数字); 拆不出返回 ``None``."""
    parts = parse_cid(number.lower().replace("-", "").replace("_", "").strip())
    if parts is None or parts.store or not parts.prefix or parts.suffix:
        return None
    return parts.prefix, parts.digits


def _padded(digits: str, width: int) -> str:
    return digits.zfill(max(width, MIN_DIGITS))


def _width_of(content_id: str) -> int:
    """cid 里数字部分 (含补零) 的位数."""
    parts = parse_cid(content_id)
    if parts is None:
        return MIN_DIGITS
    rest = content_id.lower().removeprefix(parts.store).removeprefix(parts.prefix)
    return len(rest) - len(parts.suffix)


def film_edition_suffix(number: str, raw: Mapping[str, Any] | None) -> str | None:
    """影片版次的商品编号后缀 (小写, 普通版为空串), 来源没有给版次时 ``None``.

    取各来源第一层快照里自己标的版次 (``edition``, 旧版本推断的不算, 见 ``source_edition``) 的商品编号后缀; 各来源不一致时 ``None``.
    """
    suffixes: set[str] = set()
    for snapshot in (raw or {}).values():
        if not isinstance(snapshot, Mapping):
            continue
        ref = _edition_ref(snapshot.get("edition"))
        if ref is None or not ref.product_id:
            continue
        suffix = cid_suffix(number, ref.product_id)
        if suffix is not None:
            suffixes.add(suffix)
    return suffixes.pop() if len(suffixes) == 1 else None


def _edition_ref(value: Any) -> EditionRef | None:
    if not isinstance(value, Mapping):
        return None
    try:
        return source_edition(EditionRef.model_validate(value))
    except ValueError:
        return None


def product_cids(
    number: str, raw: Mapping[str, Any] | None, external_ids: Mapping[str, str] | None = None
) -> list[str]:
    """别的站给出的这部片 (同号, 不论版次后缀) 的 DMM 商品编号: 第一层快照里版次的商品编号与候选、外部 ID; 去重保序."""
    found: list[str] = []
    for snapshot in (raw or {}).values():
        if not isinstance(snapshot, Mapping):
            continue
        refs = [snapshot.get("edition"), *(snapshot.get("edition_candidates") or [])]
        for value in refs:
            ref = _edition_ref(value)
            if ref is not None and ref.product_id:
                found.append(ref.product_id.lower())
    found.extend(str(v).lower() for v in (external_ids or {}).values())
    return [cid for cid in dict.fromkeys(found) if cid_suffix(number, cid) is not None]


def image_cids(number: str, urls: Iterable[str]) -> list[str]:
    """别的站直接引用的 DMM 图床地址里、是这部片 (同号) 的商品编号."""
    cids = (image_cid(url) for url in urls)
    return [cid for cid in dict.fromkeys(c for c in cids if c) if cid_suffix(number, cid) is not None]


def has_edition_cover(number: str, suffix: str, urls: Iterable[str]) -> bool:
    """候选里已经有这部片、这个版次的 DMM 图床封面."""
    return any(cid_suffix(number, cid) == suffix for cid in image_cids(number, urls))


def names_edition_product(url: str, number: str, suffix: str | None) -> bool:
    """DMM 图床商品图的 cid 是这部片这个版次的商品 (``1sdde733v`` 对特典版 SDDE-733): 商品图自证身份. 版次未知不算."""
    if suffix is None:
        return False
    cid = image_cid(url)
    return cid is not None and cid_suffix(number, cid) == suffix


def dvd_cid_candidates(
    number: str,
    suffix: str,
    product: Sequence[str],
    maker: Sequence[str],
) -> list[CidChoice]:
    """按依据拼 DVD cid 候选 (可信度从高到低, 去重). ``product`` 是别的站给的这部片的商品编号, ``maker`` 是库里同厂牌其他片的 cid."""
    split = _split_number(number)
    if split is None:
        return []
    prefix, digits = split
    out: dict[str, CidChoice] = {}
    for cid in product:
        parts = parse_cid(cid)
        if parts is None or parts.prefix != prefix or parts.digits != digits:
            continue
        for width in (MIN_DIGITS, _width_of(cid)):
            built = f"{parts.store}{prefix}{_padded(digits, width)}{suffix}"
            out.setdefault(built, CidChoice(built, BASIS_PRODUCT, cid))
    shapes = Counter(
        (parts.store, _width_of(cid))
        for cid in maker
        if (parts := parse_cid(cid)) is not None and parts.prefix == prefix
    )
    for (store, width), _count in shapes.most_common():
        sample = next(c for c in maker if (p := parse_cid(c)) is not None and p.prefix == prefix and p.store == store)
        built = f"{store}{prefix}{_padded(digits, width)}{suffix}"
        out.setdefault(built, CidChoice(built, BASIS_MAKER, sample))
    return list(out.values())


Alive = Callable[[str], Awaitable[bool]]


def head_alive(client: WebClient, egress: Any = None) -> Alive:
    """用 HEAD 探测 (跟随跳转): 状态 200、终址不是占位图、带长度时不小于 ``MIN_COVER_BYTES`` 才算图还在. 网络问题当作不在."""

    async def alive(url: str) -> bool:
        info = await client.head_info(url, egress=egress)
        if info is None or info.skipped or info.status != 200:
            return False
        if info.final_url and is_placeholder_url(info.final_url):
            return False
        return info.length is None or info.length >= MIN_COVER_BYTES

    return alive


async def probe_cid(cid: str, alive: Alive) -> str | None:
    """cid 的封面地址 (高清副本在前、标准在后) 里第一个还在的; 没有返回 ``None``."""
    thumbs, _ = cid_image_candidates("mono", cid)
    for url in thumbs:
        if not is_placeholder_url(url) and await alive(url):
            return url
    return None


async def find_dvd_cover(
    number: str,
    suffix: str,
    product: Sequence[str],
    maker: Sequence[str],
    alive: Alive,
) -> DvdCover | None:
    """按候选顺序探测, 第一个还在的返回."""
    for choice in dvd_cid_candidates(number, suffix, product, maker):
        url = await probe_cid(choice.cid, alive)
        if url is not None:
            return DvdCover(choice.cid, url, choice.basis, choice.evidence, suffix)
    return None


async def probe_editions(
    number: str,
    product: Sequence[str],
    maker: Sequence[str],
    alive: Alive,
    suffixes: Sequence[str] = ("", "v"),
) -> dict[str, DvdCover | None]:
    """普通版与特典版都探测 (诊断 / 预演用), 按版次后缀给结果."""
    return {s: await find_dvd_cover(number, s, product, maker, alive) for s in suffixes}


def trace_note(cover: DvdCover) -> str:
    """第二层 steps 的留痕."""
    return f"dmm_dvd_cover:probed:{cover.cid}:{cover.basis}:{cover.evidence}"


def maker_cids(number: str, urls: Iterable[str]) -> list[str]:
    """库里同厂牌其他片的 DMM 图床地址里的商品编号 (字母前缀与这部片相同, 不含这部片自己)."""
    split = _split_number(number)
    if split is None:
        return []
    prefix, digits = split
    found: dict[str, None] = {}
    for url in urls:
        cid = image_cid(url)
        parts = parse_cid(cid) if cid else None
        if cid and parts is not None and parts.prefix == prefix and parts.digits != digits:
            found[cid] = None
    return list(found)


async def plan_dvd_cover(
    number: str,
    raw: Mapping[str, Any] | None,
    external_ids: Mapping[str, str] | None,
    thumb_urls: Sequence[str],
    maker_urls: Iterable[str],
    alive: Alive,
) -> DvdCover | None:
    """这部片要不要从图床直取 DVD 封面, 要的话取哪张; ``None`` 是不用 / 没有依据 / 图不在.

    候选里已经有这部片这个版次的 DMM 图床封面 (别的站给的) 就不用; 没有任何依据 (别的站的商品编号、库里同厂牌的 cid) 不猜.
    """
    suffix = film_edition_suffix(number, raw) or ""
    if has_edition_cover(number, suffix, thumb_urls):
        return None
    product = [*product_cids(number, raw, external_ids), *image_cids(number, thumb_urls)]
    maker = maker_cids(number, maker_urls)
    if not product and not maker:
        return None
    return await find_dvd_cover(number, suffix, list(dict.fromkeys(product)), maker, alive)
