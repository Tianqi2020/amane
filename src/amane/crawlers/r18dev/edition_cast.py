"""(fork, Q338) 本体没有出演者时, 同一作品别的版次 (AI 重制版、特典版、包装版...) 在镜像里登记的女优.

只取与本体是同一部片的商品: 版次查询 (``find_edition_rows``, 按番号与同一部片核对, 只作证据的另起番号行不要) 加上 AI 重制版
(``1sdms00491ai``, 版次查询的索引键里没有它: 单独按键查, 要同一片商且去掉版次标记后标题对得上; 重制隔几年发行, 不比年份).
几个版次的名单互相对不上时分不出哪份对, 一位都不借. 借来的只进 ``edition_cast``, 不混进本体的出演者; 用不用由聚合定.
"""

from collections.abc import Sequence
from typing import TYPE_CHECKING

from sqlalchemy import text

from ..editions import REMASTER_SUFFIXES, cid_suffix, parse_cid, strip_edition_markers
from .edition_rows import EVIDENCE_ONLY_KEY, cid_regex, strip_zeros
from .models import R18Person
from .repository import _VIDEO_COLS as VIDEO_COLS
from .sibling_fill import same_title_start, title_key

if TYPE_CHECKING:
    from .repository import R18Repository

__all__ = ["find_edition_cast"]


def _same_work(main: dict, other: dict) -> bool:
    """AI 重制版与本体是同一部片: 同一片商, 去掉版次标记后的日文标题相同或一个是另一个的开头."""
    maker = main.get("maker_id")
    a, b = (title_key(strip_edition_markers(row.get("title_ja"))) for row in (main, other))
    return maker is not None and other.get("maker_id") == maker and bool(a and b) and same_title_start(a, b)


def _remaster_keys(number: str, main_cid: str) -> list[str]:
    parts = parse_cid(main_cid)
    if parts is None:
        return []
    return sorted(
        {
            strip_zeros(f"{store}{parts.prefix}{parts.digits}{suffix}")
            for store in dict.fromkeys([parts.store, "", "1"])
            for suffix in REMASTER_SUFFIXES
        }
    )


async def _remaster_rows(repo: R18Repository, number: str, main: dict) -> list[dict]:
    keys, pattern = _remaster_keys(number, str(main["content_id"])), cid_regex(number)
    if not keys or pattern is None:
        return []
    result = await repo.session.execute(
        text(
            f"SELECT {VIDEO_COLS} FROM derived_video "
            "WHERE lower(replace(replace(content_id, '0', ''), '-', '')) = ANY(:keys) AND content_id ~* :pattern "
            "ORDER BY release_date ASC NULLS LAST, content_id, service_code LIMIT 20"
        ),
        {"keys": keys, "pattern": pattern},
    )
    return [
        row
        for row in (dict(r) for r in result.mappings().all())
        if cid_suffix(number, str(row["content_id"])) in REMASTER_SUFFIXES and _same_work(main, row)
    ]


def _agreed(casts: Sequence[tuple[str, list[R18Person]]]) -> tuple[str, list[R18Person]] | None:
    """人最多的那份版次名单 (它要包含别的每一份); 有对不上的返回 ``None``."""
    if not casts:
        return None
    best = max(casts, key=lambda found: len(found[1]))
    ids = {p.id for p in best[1]}
    return best if all({p.id for p in people} <= ids for _, people in casts) else None


async def find_edition_cast(repo: R18Repository, number: str, content_id: str) -> tuple[str, list[R18Person]] | None:
    """(版次商品编号, 女优); 没有可借的返回 ``None``."""
    rows = await repo.find_edition_rows(number, anchor_cid=content_id)
    main = next((row for row in rows if row["content_id"] == content_id), None)
    if main is None:
        return None
    others = [row for row in rows if not row.get(EVIDENCE_ONLY_KEY)]
    others += await _remaster_rows(repo, number, main)
    cids = [cid for cid in dict.fromkeys(str(row["content_id"]) for row in others) if cid != content_id]
    casts = [(cid, people) for cid in cids if (people := await repo._actresses(cid))]
    return _agreed(casts)
