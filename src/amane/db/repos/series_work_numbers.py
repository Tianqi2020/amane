"""(fork) 系列清单作品的番号改名: 旧写法改成修正后的写法, 写法对齐片库.

作品的「有视频 / 只有资料 / 没有」按番号原样 (大小写不敏感) 与片库连表 (``metadata_number_matches``), 写法不同的同一部片
(``AV-066`` / ``AV-66``、``ID-017`` / ``24ID-017``) 会被当成缺片; 早先按旧规则拆出的番号 (``55T38-9``) 也一直留着, 因为刷新按 cid
认出同一部后不改号. 刷新清单时 (``SeriesCatalogsRepoMixin.apply_series_works``) 按下面的顺序改:

- 并条之后, 修正规则 (``repair_number``) 改得动的旧写法改成修正后的写法;
- 按 cid 或 ``number_key`` 认出的同一部, 改成这次一览给的写法;
- 片库里有同键的唯一写法时改成片库的写法.

片库里原样有的写法不改 (前两步不会把对齐过的写法改回去); 目标写法已被清单里另一条占用时不改. ``number_key`` 去掉开头的数字,
``24ID-017`` 与 ``25ID-017`` 同键, 所以只在键唯一 (片库与清单两边都唯一) 时用.
"""

from collections.abc import Iterable
from dataclasses import dataclass, field

from sqlalchemy import or_
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ...crawlers.series_numbers import number_key
from ..models import Metadata, SeriesCatalogWork

__all__ = ["LibrarySpellings", "load_library_spellings", "rename_work", "unique_by_key"]

_CHUNK = 500


@dataclass(frozen=True)
class LibrarySpellings:
    """片库里与一批番号相关的写法 (大写): 原样有的, 与按 ``number_key`` 同键的."""

    exact: frozenset[str] = frozenset()
    by_key: dict[tuple[str, int], frozenset[str]] = field(default_factory=dict)

    def has(self, number: str) -> bool:
        return number.upper() in self.exact

    def spelling(self, number: str) -> str | None:
        """片库里与 ``number`` 同键的唯一写法; 片库原样有、没有同键或同键不止一种时返回 None."""
        if self.has(number):
            return None
        key = number_key(number)
        found = self.by_key.get(key) if key is not None else None
        return next(iter(found)) if found is not None and len(found) == 1 else None


async def load_library_spellings(session: AsyncSession, numbers: Iterable[str]) -> LibrarySpellings:
    """查片库: ``numbers`` 里哪些原样在库, 以及与它们同键的写法. 同键的按字母标签 ``LIKE`` 取候选, 再按键筛."""
    wanted = sorted({n.strip().upper() for n in numbers if n.strip()})
    if not wanted:
        return LibrarySpellings()
    exact: set[str] = set()
    for start in range(0, len(wanted), _CHUNK):
        chunk = wanted[start : start + _CHUNK]
        stmt = select(col(Metadata.number)).where(col(Metadata.number).collate("NOCASE").in_(chunk))
        exact.update(n.upper() for n in (await session.exec(stmt)).all())
    keys = {key for n in wanted if (key := number_key(n)) is not None}
    labels = sorted({label for label, _ in keys})
    by_key: dict[tuple[str, int], set[str]] = {}
    for start in range(0, len(labels), _CHUNK):
        # 字母标签只含 A-Z 与数字, 拼进 LIKE 不用转义.
        likes = [col(Metadata.number).like(f"%{label}%") for label in labels[start : start + _CHUNK]]
        for number in (await session.exec(select(col(Metadata.number)).where(or_(*likes)).distinct())).all():
            key = number_key(number)
            if key in keys:
                by_key.setdefault(key, set()).add(number.upper())
    return LibrarySpellings(frozenset(exact), {k: frozenset(v) for k, v in by_key.items()})


def unique_by_key(rows: Iterable[SeriesCatalogWork]) -> dict[tuple[str, int], SeriesCatalogWork]:
    """清单里按 ``number_key`` 唯一的作品 (同键不止一条的不收)."""
    seen: dict[tuple[str, int], list[SeriesCatalogWork]] = {}
    for row in rows:
        key = number_key(row.number)
        if key is not None:
            seen.setdefault(key, []).append(row)
    return {key: group[0] for key, group in seen.items() if len(group) == 1}


async def rename_work(
    session: AsyncSession, row: SeriesCatalogWork, number: str, taken: dict[str, SeriesCatalogWork]
) -> bool:
    """把 ``row`` 改名成 ``number`` (``taken`` 是清单里番号到作品的映射, 就地更新); 目标已被别的作品占用时不改, 返回 False.

    每改一条就 flush: 同一批里一条腾出的番号可能马上被另一条用上, (catalog_id, number) 唯一约束不允许两条 UPDATE 乱序执行.
    """
    if number == row.number:
        return False
    holder = taken.get(number)
    if holder is not None and holder is not row:
        return False
    taken.pop(row.number, None)
    row.number = number
    taken[number] = row
    session.add(row)
    await session.flush()
    return True
