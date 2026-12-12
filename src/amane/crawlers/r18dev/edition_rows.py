"""r18.dev 镜像里同一部片的全部商品: 查询候选的拼法、严格过滤与行 → ``EditionProduct`` (纯函数, 不碰库).

SQL 在 ``repository.R18Repository.find_edition_rows``; 这里只放不需要连接的部分, 单测直接覆盖.
镜像可用的索引 (全表扫描会超过只读角色的 30 秒语句超时):

- ``upper(dvd_id)`` 的 btree: 品番前缀用范围查询;
- ``lower(replace(replace(content_id, '0', ''), '-', ''))`` 的 btree: 去零后的 cid 等值查询 (``strip_zeros`` 是它的 Python 写法);
- ``maker_id`` 的 btree: 另起番号的特典版先按片商缩小.
"""

import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from datetime import date
from typing import Any

from ..editions import SPECIAL_SUFFIXES, EditionProduct, cid_suffix, dvd_id_suffix, special_title

__all__ = [
    "BODY_LIMIT",
    "candidate_keys",
    "dvd_id_bounds",
    "other_number_specials",
    "sorted_rows",
    "strip_zeros",
    "title_core",
    "to_product",
]

BODY_LIMIT = 30
"""一次返回的商品行上限."""
_NUMBER = re.compile(r"([a-zA-Z]+)-?(\d+)")
_CID = re.compile(r"^(?P<store>\d+|[a-z]_\d+)?(?P<body>[a-z]+?)0*(?P<digits>\d+)(?P<suffix>[a-z]*)$")
_BRACKETS = re.compile(r"【[^】]*】|[（(][^）)]*[）)]")
_CORE_LENGTH = 10
_MIN_CORE_LENGTH = 6
"""标题核心 (去掉括号后的前 10 个字) 短于这个长度就不拿它认另起番号的特典版: 太短的标题到处撞."""
_GENERIC_STORES = ("", "1")
_GENERIC_SUFFIXES = tuple(sorted(SPECIAL_SUFFIXES))


def strip_zeros(text: str) -> str:
    """镜像索引表达式 ``lower(replace(replace(content_id, '0', ''), '-', ''))`` 的 Python 写法."""
    return text.lower().replace("0", "").replace("-", "")


def dvd_id_bounds(number: str) -> list[tuple[str, str]]:
    """品番的范围查询边界 ``(下界含, 上界不含)``: ``SDDE-733`` 到 ``SDDE-734`` 之间有 ``SDDE-733``、``SDDE-733-V``.

    数字部分按至少三位补零与号码原样各给一组; 范围里混进的别号 (``SDDE-7330``) 由 ``dvd_id_suffix`` 严格过滤掉.
    """
    match = _NUMBER.search(number)
    if match is None:
        return []
    prefix, digits = match.group(1).upper(), match.group(2)
    stripped = digits.lstrip("0") or "0"
    lows = list(dict.fromkeys([f"{prefix}-{stripped.zfill(3)}", f"{prefix}-{digits}"]))
    return [(low, low[:-1] + chr(ord(low[-1]) + 1)) for low in lows]


def _cid_parts(content_id: str) -> tuple[str, str] | None:
    """cid 的 (厂商代码, 后缀); 拆不出来为 ``None``."""
    match = _CID.match(content_id.lower())
    return (match.group("store") or "", match.group("suffix")) if match is not None else None


def candidate_keys(number: str, seeds: Iterable[Mapping[str, Any]]) -> list[str]:
    """配信 / 实体商品 cid 的索引键 (去零后): 厂商代码取自已找到的商品 (再加空与 ``1``), 后缀取自已找到的商品加通用的 ``v`` / ``ex`` / ``sp``.

    拼成 ``厂商代码 + 前缀 + 数字 + 后缀`` 再去零, 与镜像索引同一写法; 去零会让不同的号撞在一起, 查回来的行要再用 ``cid_suffix`` 严格过滤.
    """
    match = _NUMBER.search(number)
    if match is None:
        return []
    prefix, digits = match.group(1).lower(), (match.group(2).lstrip("0") or "0")
    stores: list[str] = list(_GENERIC_STORES)
    suffixes: list[str] = ["", *_GENERIC_SUFFIXES]
    for row in seeds:
        parts = _cid_parts(str(row.get("content_id") or ""))
        if parts is not None:
            stores.append(parts[0])
            suffixes.append(parts[1])
    return sorted(
        {
            strip_zeros(f"{store}{prefix}{digits}{suffix}")
            for store in dict.fromkeys(stores)
            for suffix in dict.fromkeys(suffixes)
        }
    )


def title_core(title: str | None) -> str:
    """标题去掉 ``【…】`` 与括号、空白后的前 10 个字 (NFKC): 认另起番号的特典版是不是同一部片."""
    text = unicodedata.normalize("NFKC", title or "")
    text = _BRACKETS.sub("", text)
    return re.sub(r"\s+", "", text)[:_CORE_LENGTH]


def other_number_specials(
    reference: Mapping[str, Any], rows: Iterable[Mapping[str, Any]], number: str, *, known: Iterable[str] = ()
) -> list[Mapping[str, Any]]:
    """另起番号的特典版 (``CAWB-078`` 对 ``CAWD-077``): 同片商的候选行里, 标题带特典标记、标题核心与参照行相同、编号不是这个号.

    片商与发行日窗口由查询限定; 这里只做标题判定. 参照行没有够长的标题核心时不认.
    """
    core = title_core(reference.get("title_ja"))
    if len(core) < _MIN_CORE_LENGTH:
        return []
    skip = set(known)
    out: list[Mapping[str, Any]] = []
    for row in rows:
        cid = str(row.get("content_id") or "")
        if cid in skip or cid_suffix(number, cid) is not None:
            continue
        title = row.get("title_ja")
        if special_title(title) and title_core(title) == core:
            out.append(row)
    return out


def _release(row: Mapping[str, Any]) -> date | None:
    released = row.get("release_date")
    return released if isinstance(released, date) else None


def to_product(number: str, row: Mapping[str, Any]) -> EditionProduct:
    """镜像行 → ``EditionProduct``. 编号与番号对得上就按 cid 取后缀; cid 对不上但品番对得上 (cid 不规整的老片) 按品番取;
    都对不上的是另起番号的商品."""
    content_id = str(row["content_id"])
    suffix = cid_suffix(number, content_id)
    if suffix is None:
        suffix = dvd_id_suffix(number, row.get("dvd_id"))
    runtime = row.get("runtime_mins")
    return EditionProduct(
        product_id=content_id,
        suffix=suffix or "",
        same_number=suffix is not None,
        dvd_id=row.get("dvd_id"),
        service=row.get("service_code"),
        runtime=runtime if isinstance(runtime, int) else None,
        title=row.get("title_ja") or row.get("title_en"),
        release=_release(row),
    )


def sorted_rows(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """确定顺序: 最早发行的在前 (没有日期的最后), 再按 cid、柜台."""
    return sorted(
        (dict(r) for r in rows),
        key=lambda r: (
            _release(r) is None,
            _release(r) or date.max,
            str(r.get("content_id")),
            str(r.get("service_code")),
        ),
    )
