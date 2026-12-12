"""r18.dev 镜像里同一部片的全部商品: 查询候选的拼法、严格过滤与行 → ``EditionProduct`` (纯函数, 不碰库).

SQL 在 ``repository.R18Repository.find_edition_rows``; 这里只放不需要连接的部分, 单测直接覆盖.
镜像可用的索引 (全表扫描会超过只读角色的 30 秒语句超时):

- ``upper(dvd_id)`` 的 btree: 品番前缀用范围查询;
- ``lower(replace(replace(content_id, '0', ''), '-', ''))`` 的 btree: 去零后的 cid 等值查询 (``strip_zeros`` 是它的 Python 写法);
- ``maker_id`` 的 btree: 另起番号的特典版先按片商缩小.
"""

import difflib
import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from datetime import date
from typing import Any

from ..editions import (
    SPECIAL_SUFFIXES,
    EditionProduct,
    cid_suffix,
    dvd_id_suffix,
    parse_cid,
    special_title,
    strip_markers,
)

__all__ = [
    "BODY_LIMIT",
    "EVIDENCE_ONLY_KEY",
    "OTHER_NUMBER_SIMILARITY",
    "VIDEO_COLS",
    "candidate_keys",
    "cid_regex",
    "dvd_id_bounds",
    "norm_title",
    "other_number_specials",
    "row_year",
    "same_film",
    "sorted_rows",
    "strip_zeros",
    "title_core",
    "to_product",
]

BODY_LIMIT = 30
"""一次返回的商品行上限."""
_NUMBER = re.compile(r"([a-zA-Z]+)-?(\d+)")
OTHER_NUMBER_SIMILARITY = 0.8
"""另起番号的特典版与参照行去掉标记后的整题相似度下限."""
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


def cid_regex(number: str) -> str | None:
    """镜像 ``content_id`` 的严格正则 (PostgreSQL 写法): 可选店铺前缀 + 前缀 + 补零 + 数字 + 任意字母后缀. 去零索引键会让别的号撞进同一批结果, 先在 SQL 里筛掉."""
    match = _NUMBER.search(number)
    if match is None:
        return None
    digits = match.group(2).lstrip("0") or "0"
    return f"^([0-9]+|[a-z]_[0-9]+)?{re.escape(match.group(1).lower())}0*{digits}[a-z]*$"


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
        parts = parse_cid(str(row.get("content_id") or ""))
        if parts is not None:
            stores.append(parts.store)
            suffixes.append(parts.suffix)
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


def _runtime(row: Mapping[str, Any]) -> int | None:
    value = row.get("runtime_mins")
    return value if isinstance(value, int) and value > 0 else None


def other_number_specials(
    reference: Mapping[str, Any],
    rows: Iterable[Mapping[str, Any]],
    number: str,
    *,
    known: Iterable[str] = (),
    cast: Mapping[str, frozenset[int]] | None = None,
) -> tuple[list[Mapping[str, Any]], list[Mapping[str, Any]]]:
    """另起番号的特典版 (``CAWB-078`` 对 ``CAWD-077``): 同片商、发行日窗口内的候选行里, 标题带特典标记、编号不是这个号、标题核心与参照行相同的.

    返回 (确认的, 只作证据的). 确认要三项都成立: 与参照行演员有交集 (``cast``: cid → 演员 id 集合, 没有演员数据就不能确认)、
    去掉标记后整题与参照行相似度 >= ``OTHER_NUMBER_SIMILARITY``、片长比参照行长. 只有标题核心相同 (前三项之外) 的记为只作证据,
    调用方不会据此换商品. 参照行没有够长的标题核心时两类都不认.
    """
    core = title_core(reference.get("title_ja"))
    if len(core) < _MIN_CORE_LENGTH:
        return [], []
    skip = set(known)
    reference_title = strip_markers(reference.get("title_ja"))
    reference_cast = (cast or {}).get(str(reference.get("content_id")), frozenset())
    reference_runtime = _runtime(reference)
    confirmed: list[Mapping[str, Any]] = []
    evidence: list[Mapping[str, Any]] = []
    for row in rows:
        cid = str(row.get("content_id") or "")
        if cid in skip or cid_suffix(number, cid) is not None:
            continue
        title = row.get("title_ja")
        if not (special_title(title) and title_core(title) == core):
            continue
        runtime = _runtime(row)
        similar = (
            difflib.SequenceMatcher(None, reference_title, strip_markers(title)).ratio() >= OTHER_NUMBER_SIMILARITY
        )
        shared = bool(reference_cast & (cast or {}).get(cid, frozenset()))
        longer = runtime is not None and reference_runtime is not None and runtime > reference_runtime
        (confirmed if similar and shared and longer else evidence).append(row)
    return confirmed, evidence


def _release(row: Mapping[str, Any]) -> date | None:
    released = row.get("release_date")
    return released if isinstance(released, date) else None


VIDEO_COLS = (
    "content_id, service_code, dvd_id, title_en, title_ja, comment_en, comment_ja, "
    "runtime_mins, release_date, sample_url, maker_id, label_id, series_id, "
    "jacket_full_url, jacket_thumb_url, gallery_full_first, gallery_full_last, "
    "gallery_thumb_first, gallery_thumb_last"
)
"""``derived_video`` 查询的列 (与 ``R18Video`` 对应)."""

TITLE_SIMILARITY = 0.5


def norm_title(value: object) -> str:
    text = unicodedata.normalize("NFKC", value if isinstance(value, str) else "").casefold()
    return "".join(ch for ch in text if unicodedata.category(ch)[0] not in "PZC")


def same_film(main: dict, other: dict) -> bool:
    """通販行与主行是同一部片: 厂商 ID 相同, 或规范化后的日文标题相似 (相似度 >= 0.5 或前缀相同).

    同一 dvd_id 在 DMM 上会被不同年代 / 不同厂商的作品复用, 只凭番号命中不足以认定同一部.
    """
    maker, other_maker = main.get("maker_id"), other.get("maker_id")
    if maker is not None and maker == other_maker:
        return True
    a, b = norm_title(main.get("title_ja")), norm_title(other.get("title_ja"))
    if not a or not b:
        return False
    return a[:6] == b[:6] or difflib.SequenceMatcher(None, a, b).ratio() >= TITLE_SIMILARITY


def row_year(row: dict) -> int | None:
    released = row.get("release_date")
    return released.year if isinstance(released, date) else None


EVIDENCE_ONLY_KEY = "_evidence_only"
"""镜像行里标记「只作证据」的键 (``find_edition_rows`` 加, ``to_product`` 读); 不属于库里的列."""


def to_product(number: str, row: Mapping[str, Any]) -> EditionProduct:
    """镜像行 → ``EditionProduct``. 编号与番号对得上就按 cid 取后缀; cid 对不上但品番对得上 (cid 不规整的老片) 按品番取;
    都对不上的是另起番号的商品 (行带 ``EVIDENCE_ONLY_KEY`` 时只作证据)."""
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
        evidence_only=bool(row.get(EVIDENCE_ONLY_KEY)),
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
