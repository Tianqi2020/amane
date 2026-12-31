"""(fork) 系列清单作品按商品编号从官方资料库 (r18dev 镜像) 补的资料: 片长、缺的发售日与演员、实体发售日.

DMM 系列一览给的日期是配信开始日, 片长与演员不带; 同一部作品在资料库里是几行 (配信、通販、租赁、重制版, 商品编号后缀与补零不同),
系列编号也可能不同, 按作品编号认, 不按系列编号. 纯函数, 查询在 ``r18dev/repository.py::work_products``.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from .editions import BLURAY_SUFFIXES, REISSUE_SUFFIXES, late_enough_for_reissue, parse_cid
from .r18dev.models import R18Product

__all__ = ["OFFICIAL_GAP_DAYS", "WorkFact", "WorkKey", "sort_release", "work_facts"]

OFFICIAL_GAP_DAYS = 400
"""清单日期与官方发售日相差超过这么多天: 清单的日期多半是同号再上架 (重制版等), 按官方发售日排序."""


@dataclass(frozen=True)
class WorkKey:
    work_id: int
    content_id: str | None
    number: str
    release: str | None
    """清单现有的日期."""


@dataclass(frozen=True)
class WorkFact:
    work_id: int
    release: str | None
    """配信开始日 (清单没有日期时补这个)."""
    official_release: str | None
    """实体发售日; 没有实体行时, 只有与清单日期差得远的最早日期. 只取这部作品这个版本的行 (``_same_edition``): 正片不取后来的
    ``dod`` / ``bod`` / ``ai`` 等版本行的日期, 版本作品也不取正片的. 空 = 镜像里没有可认的官方发售日 (以前存的值应清掉)."""
    actors: list[str]
    runtime_mins: int | None
    """同一商品编号几行里最长的一个 (分割配信的单段不当整片片长); 没有本编号的行时取同版本行里最长的, 没有同版本行则空."""
    borrowed_mins: int | None = None
    """(fork, Q534) 本编号没有行、这次也给不出片长时, 以前退用别的版本会借到的那个值; 清单里存着它时应清掉."""

    runtime_only: bool = False
    """(fork, Q534) 本编号在镜像里认不出 (再贩尾巴带序号的 ``rejo01``), 只带着 ``borrowed_mins`` 来清片长: 日期与演员不动."""

    def runtime_over(self, stored: int | None) -> int | None:
        """写回清单的片长: 有官方值用官方值; 没有时保留已有的, 但借来的那个值不保留."""
        if self.runtime_mins:
            return self.runtime_mins
        return None if stored is not None and stored == self.borrowed_mins else stored


def _far(first: str | None, second: str | None) -> bool:
    try:
        return abs((date.fromisoformat(first or "") - date.fromisoformat(second or "")).days) > OFFICIAL_GAP_DAYS
    except ValueError:
        return False


def sort_release(release: str | None, official: str | None) -> str | None:
    """清单排序用的日期: 清单日期与官方发售日差得远时用官方的."""
    if official and (not release or _far(release, official)):
        return official
    return release


def _same_work(key: WorkKey, rows: Sequence[R18Product]) -> list[R18Product]:
    """这部作品的全部行: 商品编号同一个 (店铺前缀、字母段、号码); 没有商品编号的按番号, 且番号只对得上一个商品编号时才认."""
    cid = (key.content_id or "").lower()
    if cid:
        mine = parse_cid(cid)
        return [
            r
            for r in rows
            if r.content_id.lower() == cid
            or (mine is not None and (theirs := parse_cid(r.content_id)) is not None and theirs.product == mine.product)
        ]
    found = [r for r in rows if (r.dvd_id or "").upper() == key.number.upper()]
    products = {parts.product if (parts := parse_cid(r.content_id)) else r.content_id for r in found}
    return found if len(products) == 1 else []


_NUMBERED_REISSUE = re.compile(rf"^(?P<base>.+?\d)(?:{'|'.join(sorted(REISSUE_SUFFIXES))})\d+$")


def original_cid(content_id: str) -> str | None:
    """(fork, Q534) 带序号的再贩商品编号 (``1svvrt00052rejo01``, ``parse_cid`` 拆不出) 对应的原编号; 不是这种写法返回 ``None``."""
    match = _NUMBERED_REISSUE.match(content_id.lower())
    return match["base"] if match else None


def _suffix(content_id: str) -> str:
    """商品编号数字之后的版本后缀 (``dod`` / ``bod`` / ``ai`` / ``so`` / ``v`` ...); 正片为空."""
    parts = parse_cid(content_id)
    return parts.suffix if parts else ""


_PLAIN_SUFFIXES = frozenset({"z"})
"""不是版本后缀的后缀, 按正片认: ``cid_format_kind`` 不认它 (不是蓝光也不是租赁), 也不是重制 / 特典 / 再版后缀; 清单把带它的配信行归为正片
(``1sdjs00240z``), 实体行是不带后缀的 ``1sdjs240``."""


def _rental_of(suffix: str) -> str | None:
    """租赁版后缀对应的出售版本后缀 (``r`` → 正片 ``""``, ``bodr`` / ``sobodr`` → ``bod`` / ``sobod``); 不是租赁返回 ``None``.

    单个 ``r`` 是租赁, 蓝光后缀后面跟 ``r`` 是蓝光的租赁版 (``cid_format_kind`` 认 ``r`` / ``bodr``, 不认 ``sobodr``; 这里按「蓝光后缀 + r」一并认). ``br`` / ``ar`` 之类不是租赁.
    ``sobodr`` 归 ``sobod``; ``_same_edition`` 取行时收后缀等于 ``sobod`` 的行, 也收 ``sobod`` 末尾那个蓝光后缀 (``bod``) 的行, 两种都有实体行时取较早的."""
    if suffix == "r":
        return ""
    base = suffix.removesuffix("r")
    return base if base != suffix and any(base.endswith(b) for b in BLURAY_SUFFIXES) else None


def _same_edition(key: WorkKey, found: Sequence[R18Product]) -> list[R18Product]:
    """``found`` (同一部作品的全部行) 里这部作品这个版本的行, 日期只从它们取.

    版本作品 (商品编号带后缀): 只认后缀相同的行. 租赁版 (``_rental_of``) 按它对应的出售版本取日期: ``r`` 归正片, ``bodr`` / ``sobodr``
    归同后缀或 ``bod`` 的实体行, 那个版本没有实体行时只认租赁版自己的行. 正片: 认不带后缀的行; 它们没有实体 (mono) 行时, 再认与它们
    同期发售的带后缀实体行 (``rct203re`` 与配信同一天就是这部片的碟; 晚一年以上的是再版, 口径同 ``late_enough_for_reissue``), 不带后缀的行
    全都没有日期时无从比较, 不认. 没有商品编号的作品按正片认, 只有版本行时用全部.
    """
    wanted = _suffix(key.content_id or "")
    sale = _rental_of(wanted)
    if sale:
        rows = [r for r in found if (s := _suffix(r.content_id)) == sale or (s in BLURAY_SUFFIXES and sale.endswith(s))]
        if any(r.service_code == "mono" and r.release_date for r in rows):
            return rows
    if wanted and sale != "" and wanted not in _PLAIN_SUFFIXES:
        return [r for r in found if _suffix(r.content_id) == wanted]
    plain = [r for r in found if not _suffix(r.content_id) or _suffix(r.content_id) in _PLAIN_SUFFIXES]
    if not plain:
        return list(found)
    if any(r.service_code == "mono" and r.release_date for r in plain):
        return plain
    days = [r.release_date for r in plain]
    if not any(days):
        return plain
    return plain + [
        r
        for r in found
        if r not in plain and r.service_code == "mono" and not late_enough_for_reissue(r.release_date, days)
    ]


def _original_runtime(key: WorkKey, rows: Sequence[R18Product]) -> int | None:
    base = original_cid(key.content_id or "")
    if base is None:
        return None
    return max((r.runtime_mins for r in rows if r.content_id.lower() == base and r.runtime_mins), default=None)


def work_facts(keys: Sequence[WorkKey], rows: Sequence[R18Product]) -> list[WorkFact]:
    out: list[WorkFact] = []
    for key in keys:
        found = _same_work(key, rows)
        if not found:
            if borrowed := _original_runtime(key, rows):
                out.append(WorkFact(key.work_id, None, None, [], None, borrowed, runtime_only=True))
            continue
        listed = [r for r in found if r.content_id.lower() == (key.content_id or "").lower()]
        exact = listed or found
        same = _same_edition(key, found)
        dates = sorted(r.release_date.isoformat() for r in exact if r.release_date)
        earliest = sorted(r.release_date.isoformat() for r in same if r.release_date)
        physical = sorted(r.release_date.isoformat() for r in same if r.release_date and r.service_code == "mono")
        release = dates[0] if dates else (earliest[0] if earliest else None)
        official = physical[0] if physical else None
        if official is None and earliest and _far(key.release, earliest[0]):
            official = earliest[0]
        actors = next((r.actresses for r in [*exact, *found] if r.actresses), [])
        # (fork) 片长不退用别的版本: 版本 / 再贩条目在镜像里没有自己的行时留空, 不取原片的.
        runtime = max((r.runtime_mins for r in listed or same if r.runtime_mins), default=None)
        borrowed = None
        if runtime is None and not listed:
            borrowed = max((r.runtime_mins for r in found if r.runtime_mins), default=None)
        out.append(WorkFact(key.work_id, release, official, actors, runtime, borrowed))
    return out
