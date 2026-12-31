"""系列清单作品的 DVD 封套候选 (纯函数, 不联网). (fork)

配信柜台给重制版 (cid 带 ``ai``)、按需刻录蓝光、分割版与只配信作品的封面常是竖版单面图; 同一部片出过 DVD 时, 横版封套在图床的通販商品图里.
这里只拼候选地址: 图床没有的回占位图, 由图片缓存 (``media/series_catalog_cache.py``) 下载后按横竖取舍, 封面是竖图或没有封面时才会用到这些候选.

候选依次来自:

- 同一商品编号 (店铺前缀、字母前缀、数字都相同) 的 DVD、按需刻录 DVD (``dod``) 与配信原版; 编号带后缀的 (租赁版 ``r`` 等) 另有它自己的通販图, 来源可能没给;
- 清单里同一商品编号的其它条目自己的封面;
- 原片的上述候选. 原片取种类判定给的 ``kind_of``; 没有或不在清单里时, 从商品编号推 (``tkdvdm938`` 对 ``dvdms938``, ``1nhdtc01901`` 对 ``1nhdtc019``),
  推出的原片必须在同一清单里且标题有一大段相同, 否则不用.
"""

import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from difflib import SequenceMatcher

from .editions import CidParts, parse_cid
from .models import SeriesWork
from .series_kinds import normalize_title
from .sites.dmm_cdn import PICS_CDN, cid_image_candidates

__all__ = ["dvd_cover_candidates"]

_LABEL_VARIANT = re.compile(r"^(?:tk|dk|d\d)(?P<label>[a-z]{3,})0*(?P<digits>\d+)$")
"""版本商品在字母前缀前多出的标记; 字母前缀本身可能被截短 (``tkdvdm938`` 是 ``dvdms938`` 的特典版)."""
_SPLIT_DIGITS = re.compile(r"^(?P<store>\d+|[a-z]_\d+)?(?P<label>[a-z]+)(?P<digits>\d{3})(?P<part>0[1-9]|[1-9]\d)$")
"""分割版的配信编号: 原片号码 3 位加分片序号 2 位."""
_PADDED = "00"
"""(fork) 配信编号把号码补零到 5 位, ``00`` 开头的是普通编号 (``abc00123`` 是 123 号), 不当分割版."""
_MIN_BLOCK = 16
_BLOCK_RATIO = 0.6


def _mono_cover(cid: str) -> str:
    return f"{PICS_CDN}/mono/movie/adult/{cid}/{cid}pl.jpg"


def _product_covers(parts: CidParts) -> list[str]:
    stem = f"{parts.store}{parts.prefix}"
    short, long = f"{stem}{parts.digits.zfill(3)}", f"{stem}{parts.digits.zfill(5)}"
    mono = [short, f"{long}dod", f"{short}dod"]
    # 通販图只取标准图床: 实测这些老商品在高清图床的 mono 目录下都是占位图.
    return [*(_mono_cover(cid) for cid in mono), *cid_image_candidates("digital", long)[0]]


def _same_title(first: str, second: str) -> bool:
    """两个规范化标题有一大段连续相同 (版本与分割版在原标题前后加字)."""
    shorter = min(len(first), len(second))
    if shorter < _MIN_BLOCK:
        return False
    block = SequenceMatcher(None, first, second, autojunk=False).find_longest_match().size
    return block >= max(_MIN_BLOCK, _BLOCK_RATIO * shorter)


class _Listing:
    """一张清单的索引: 番号 → 作品, 商品编号 → 作品."""

    def __init__(self, works: Sequence[SeriesWork]) -> None:
        self.by_number = {work.number.upper(): work for work in works}
        self.by_product: dict[tuple[str, str, str], list[SeriesWork]] = defaultdict(list)
        self.by_digits: dict[str, list[tuple[CidParts, SeriesWork]]] = defaultdict(list)
        for work in works:
            if (parts := parse_cid(work.content_id or "")) is not None:
                self.by_product[parts.product].append(work)
                self.by_digits[parts.digits].append((parts, work))

    def covers(self, work: SeriesWork) -> list[str]:
        """``work`` 这个商品编号的封套候选与同编号各条目自己的封面."""
        parts = parse_cid(work.content_id or "")
        if parts is None:
            return work.covers()
        own = [_mono_cover((work.content_id or "").lower())] if parts.suffix else []
        listed = (url for item in self.by_product[parts.product] for url in item.covers())
        return [*_product_covers(parts), *own, *listed]

    def derived_origin(self, work: SeriesWork) -> SeriesWork | None:
        """从商品编号推出的原片; 清单里没有、标题对不上或不止一个商品编号时返回 None."""
        cid = (work.content_id or "").lower()
        if (variant := _LABEL_VARIANT.match(cid)) is not None:
            listed = self.by_digits.get(variant["digits"], [])
            found = [(parts, item) for parts, item in listed if parts.prefix.startswith(variant["label"])]
        elif (split := _SPLIT_DIGITS.match(cid)) is not None and not split["digits"].startswith(_PADDED):
            key = (split["store"] or "", split["label"], split["digits"].lstrip("0") or "0")
            found = [(parts, item) for parts, item in self.by_digits.get(key[2], []) if key == parts.product]
        else:
            return None
        title = normalize_title(work.title)
        matched = {parts.product: item for parts, item in found if _same_title(title, normalize_title(item.title))}
        return next(iter(matched.values())) if len(matched) == 1 else None


def dvd_cover_candidates(works: Sequence[SeriesWork], origins: Mapping[str, str | None]) -> dict[str, list[str]]:
    """每部作品的封套候选地址 (键为番号原样, 不含它自己已有的封面候选). ``origins`` 是番号 (大写) → 种类判定记下的原片番号."""
    listing = _Listing(works)
    out: dict[str, list[str]] = {}
    for work in works:
        if parse_cid(work.content_id or "") is None and _LABEL_VARIANT.match((work.content_id or "").lower()) is None:
            continue
        origin = listing.by_number.get((origins.get(work.number.upper()) or "").upper()) or listing.derived_origin(work)
        urls = [*listing.covers(work), *(listing.covers(origin) if origin is not None else [])]
        known = set(work.covers())
        out[work.number] = [url for url in dict.fromkeys(urls) if url not in known]
    return out
