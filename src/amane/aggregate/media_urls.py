"""(fork) 取值时丢掉不能用的图片 / 预告片网址 (聚合结束前, 各站来源都汇总完之后).

- 只有图床根地址、没有路径的网址不指向任何文件 (站点给了空 ``src``), 不进封面 / 海报 / 剧照 / 预告片;
- DMM 样式的预告片网址 (``…/freepv/a/abc/abc00123/…``) 里的商品编号与本片任何一个已知编号都对不上的, 是挂错的 (别的片或别的商品), 不用.
  已知编号: 番号、各站快照里的番号与站内编号、本片各图片网址里的编号. 认不出编号的网址照用.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from ..observability import current
from .actor_merge import NON_INDEPENDENT_SITES

if TYPE_CHECKING:
    from ..crawlers.models import MediaMetadata
    from .models import AggregatedMetadata

__all__ = ["cid_parts", "drop_unusable_media", "image_matches", "is_bare_host", "known_ids", "trailer_matches"]

_PREVIEW_DIRS = frozenset({"freepv", "pv"})
_CODED_MAKER_SITES = frozenset({"nagae"})
"""(fork) 实测封面按商品编号命名的片商官网."""
_MAKER_PREFIX = re.compile(r"^(?:[a-z]_\d+|\d+)")
_CID = re.compile(r"([a-z]+)0*(\d+)[a-z]*$")
_IMAGE_CID = re.compile(r"/(?:video|movie(?:/adult)?)/([a-z0-9_]+)/")


def is_bare_host(url: str) -> bool:
    """只有图床根地址: ``https://host/`` (以 ``/`` 结尾、没有文件名也没有查询串)."""
    parts = urlsplit(url)
    return parts.scheme in ("http", "https") and parts.path == "/" and not parts.query


def cid_parts(text: str) -> tuple[str, str] | None:
    """番号或 DMM 商品编号 → (字母段, 序号); ``h_1435clo00292``、``CLO-292`` 都是 ``("clo", "292")``. 认不出返回 ``None``."""
    squeezed = re.sub(r"[-\s]", "", text.strip().lower())
    squeezed = _MAKER_PREFIX.sub("", squeezed)
    match = _CID.search(squeezed)
    return (match.group(1), match.group(2)) if match else None


def _trailer_cid(url: str) -> str | None:
    """DMM 样式预告片网址里的商品编号: ``…/freepv/<首字母>/<前三位>/<编号>/…``."""
    parts = urlsplit(url).path.lower().split("/")
    for index, part in enumerate(parts):
        if part in _PREVIEW_DIRS and len(parts) > index + 4:
            return parts[index + 3]
    return None


def trailer_matches(url: str, known: Iterable[str]) -> bool:
    """预告片网址里的编号对得上本片任一已知编号 (``known``); 网址里认不出编号、或没有可比的已知编号时算对得上.

    同一字母段下, 序号相同或网址的序号以本片序号结尾 (前面多拼了年份等数字) 算同一个."""
    return _cid_known(_trailer_cid(url), known)


def image_matches(url: str, known: Iterable[str]) -> bool:
    """(fork, Q573) DMM 样式图片网址目录里的编号对得上本片任一已知编号; 认不出编号的网址算对得上."""
    match = _IMAGE_CID.search(url.lower())
    return _cid_known(match.group(1) if match else None, known)


def _cid_known(cid: str | None, known: Iterable[str]) -> bool:
    if cid is None or (found := cid_parts(cid)) is None:
        return True
    ids = [parts for text in known if (parts := cid_parts(text)) is not None]
    if not ids:
        return True
    letters, serial = found
    return any(letters == other and (serial == number or serial.endswith(number.zfill(3))) for other, number in ids)


_MAKER_IMAGE_CODE = re.compile(r"/([a-z]{2,8}-\d{2,5})(?:_[a-z])?\.(?:jpe?g|png|webp)$")
"""(fork) 片商官网把封面按商品编号命名: ``…/sbnr-054_l.jpg``."""


def maker_image_codes(snapshots: Iterable[tuple[str, Iterable[str]]]) -> set[str]:
    """(fork) 片商官网本片页面的封面文件名里的编号, 与番号不同时是同一作品的另一个编号 (SBNS-054 页的图名是 sbnr-054,
    DMM 就用 SBNR 编号放预告). ``snapshots`` 是 (站点, 封面地址)."""
    return {
        match.group(1)
        for site, urls in snapshots
        if site in _CODED_MAKER_SITES
        for url in urls
        if (match := _MAKER_IMAGE_CODE.search(urlsplit(url).path.lower()))
    }


def known_ids(numbers: Iterable[str | None], images: Iterable[str]) -> set[str]:
    """本片的已知编号: 给出的番号 / 站内编号, 加图片网址目录里的编号."""
    known = {text for text in numbers if text}
    known.update(match.group(1) for url in images if (match := _IMAGE_CID.search(url.lower())))
    return known


def _result_ids(result: AggregatedMetadata, fetched: Mapping[str, MediaMetadata | None], number: str) -> set[str]:
    numbers = [number, result.number]
    images = [*result.thumb_urls, *result.poster_urls]
    for urls in result.extrafanart_urls.values():
        images.extend(urls)
    for key, data in fetched.items():
        if data is None or key.split(":", 1)[0] in NON_INDEPENDENT_SITES:  # (fork) 旧 NFO 的番号不当已知编号
            continue
        numbers.extend(filter(None, (data.number, data.external_id)))
        images.extend((*data.thumb_urls, *data.poster_urls, *data.extrafanart))
    pages = ((key.split(":", 1)[0], data.thumb_urls) for key, data in fetched.items() if data is not None)
    return known_ids([*numbers, *maker_image_codes(pages)], images)


def drop_unusable_media(result: AggregatedMetadata, fetched: Mapping[str, MediaMetadata | None], number: str) -> None:
    """见模块说明; 就地改 ``result`` 的图片与预告片字段 (连同 ``item_sources`` 里的对应项)."""
    for name in ("thumb_urls", "poster_urls", "trailer_urls"):
        setattr(result, name, [url for url in getattr(result, name) if not is_bare_host(url)])
    stills = {key: [u for u in urls if not is_bare_host(u)] for key, urls in result.extrafanart_urls.items()}
    result.extrafanart_urls = {key: urls for key, urls in stills.items() if urls}
    if not result.trailer_urls:
        return
    known = _result_ids(result, fetched, number)
    kept = [url for url in result.trailer_urls if trailer_matches(url, known)]
    if len(kept) != len(result.trailer_urls):
        current().warning(
            "trailer of another product dropped",
            number=number,
            urls=[url for url in result.trailer_urls if url not in kept],
        )
        result.trailer_urls = kept
