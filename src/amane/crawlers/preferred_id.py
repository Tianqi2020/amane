"""(fork) 库里已核实的 content_id 优先: 来源在同号多条商品里选哪一条时的偏好, 比年份 / 片长这类启发式更先.

纯函数, 不读库. 谁来「核实」见 ``handlers/preferred_content_id.py``; 这里只有来源侧要用的东西: 把来源给的编号规整成 cid、
核对 cid 与番号 / 条目 (variant) 对得上、按偏好在候选里挑. 偏好是软的: 候选里没有这个 cid 时来源回落到自己原有的选法.
"""

import re
from collections.abc import Iterable

from .editions import EditionKind, cid_edition_kind, cid_format_kind, cid_suffix, dvd_id_suffix, parse_cid, url_cid
from .hint import YEAR_TOLERANCE
from .models import SearchQuery

__all__ = [
    "CID_SITES",
    "PREFERRED_SITES",
    "cid_key",
    "cid_of",
    "edition_compatible",
    "is_physical_page",
    "preferred_for",
    "same_cid",
    "same_product",
]

PREFERRED_SITES = frozenset({"r18dev", "dmm"})
"""会按偏好挑商品的来源 (站名, 不含语言后缀)."""
CID_SITES = frozenset({"r18dev", "dmm", "javdatabase", "javtrailers", "avwiki"})
"""外部编号就是 DMM 一系商品编号的来源: 它们指向同一个 cid 才算「多个来源一致指向」."""

_PLAIN_BLOCKED = frozenset({EditionKind.BLURAY, EditionKind.RENTAL, EditionKind.SPECIAL, EditionKind.REMASTER})
_YEAR_VARIANT = re.compile(r"^\d{4}$")


def cid_of(external_id: object) -> str | None:
    """来源的外部编号 (r18dev 是 cid 本身, DMM 是详情页地址) 规整成小写 cid; 取不出为 ``None``."""
    if not isinstance(external_id, str) or not external_id.strip():
        return None
    value = external_id.strip().lower()
    return (url_cid(value) if "://" in value else value) or None


def cid_key(cid: str) -> tuple[str, str, str, str] | None:
    """cid 的比较键 (店铺前缀、字母前缀、去补零的数字、后缀): 补零写法不同的同一商品相等, 店铺前缀或后缀不同的不相等."""
    parts = parse_cid(cid)
    return None if parts is None else (parts.store, parts.prefix, parts.digits, parts.suffix)


def same_cid(first: str | None, second: str | None) -> bool:
    """两个 cid 是同一个商品 (``cid_key`` 相等, 拆不出的退回字符串相等); 任一为空为假."""
    if not first or not second:
        return False
    key = cid_key(first)
    return first == second or (key is not None and key == cid_key(second))


def is_physical_page(value: str | None) -> bool:
    """来源给的详情页地址在通販 (实体商品) / 租赁柜台 (``/mono/`` ``/rental/``) 下; 配信页、只有 cid 的外部编号为假."""
    return bool(value) and "://" in str(value) and ("/mono/" in str(value) or "/rental/" in str(value))


def same_product(found: str | None, wanted: str | None) -> bool:
    """来源给的外部编号 / 详情页地址 ``found`` 就是 ``wanted`` 这个商品: cid 相同 (``same_cid``), 且两边都是地址时配信与通販分开
    (同一个 cid 写法在两个柜台上是两个页面; 只有 cid 没有地址的一边不判柜台)."""
    if not same_cid(cid_of(found), cid_of(wanted)):
        return False
    both_pages = isinstance(found, str) and isinstance(wanted, str) and "://" in found and "://" in wanted
    return not both_pages or is_physical_page(found) == is_physical_page(wanted)


def edition_compatible(
    number: str,
    variant: str,
    content_id: str,
    *,
    source_url: str | None = None,
    years: Iterable[int] = (),
    edition_kind: str | None = None,
) -> bool:
    """这个 cid 能是 ``(番号, variant)`` 这一条目的商品.

    - 番号对得上: 字母前缀与数字 (去补零) 一致, 店铺前缀不限 (``editions.cid_suffix``);
    - 版次对得上: 番号自带特典后缀 (``-V`` / ``-SP``) 的, cid 后缀必须就是它; 番号没有后缀的, cid 后缀必须为空 (再版 ``so`` / ``dod`` / ``re`` / ``rejo``、
      蓝光、租赁、特典、重制商品都不放行; 蓝光与租赁含 ``/rental/`` 地址, 与 ``aggregate/edition_decision`` 同一口径);
    - 快照自己标的版次 ``edition_kind`` (只靠标题认出的蓝光等也算) 必须是普通版; 番号自带特典后缀的也可以是特典版;
    - variant 是四位年份 (同号另一部片) 的, 来源给出的年份里要有与它相差不超过 ``YEAR_TOLERANCE`` 的; 来源没给年份不判.
    """
    suffix = cid_suffix(number, content_id)
    if suffix is None:
        return False
    wanted = dvd_id_suffix(number, number) or ""
    if wanted:
        if suffix != wanted:
            return False
    elif (
        suffix
        or cid_edition_kind(content_id) in _PLAIN_BLOCKED
        or cid_format_kind(content_id, source_url) in _PLAIN_BLOCKED
    ):
        return False
    allowed = {EditionKind.STANDARD.value, *((EditionKind.SPECIAL.value,) if wanted else ())}
    if edition_kind is not None and str(edition_kind) not in allowed:
        return False
    if _YEAR_VARIANT.match(variant):
        found = list(years)
        if found and min(abs(year - int(variant)) for year in found) > YEAR_TOLERANCE:
            return False
    return True


def preferred_for(query: SearchQuery, site: str) -> str | None:
    """这次查询里库里已核实的、``site`` 上这部片的 cid (小写); 没有为 ``None``. ``site`` 可带语言后缀."""
    if not query.preferred_ids:
        return None
    return query.preferred_ids.get(site.split(":", 1)[0])
