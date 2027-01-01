"""r18dev 本地库的人名读音 (name_kanji → name_kana / name_romaji), 给名字写法变体查重当读音来源."""

from collections.abc import Callable, Collection, Mapping, Sequence
from typing import cast

import structlog
from sqlalchemy import text

from ...utils.name_variants import Reading
from .database import R18Database, report_read_failure  # (fork)

logger = structlog.get_logger()

__all__ = ["R18ReadingSource"]

SOURCE = "r18dev"
_ACTRESS, _DIRECTOR = "derived_actress", "derived_director"
_CHUNK = 500


def _tables(kind: str | None) -> tuple[str, ...]:
    """按分类决定查表顺序: 导演先查导演表, 其它先查女优表; 两张表都查 (同一个名字在两边都可能出现)."""
    return (_DIRECTOR, _ACTRESS) if kind == "director" else (_ACTRESS, _DIRECTOR)


class R18ReadingSource:
    """实现 ``ReadingSource``. 没配置库时返回空表. (fork) 查询失败 (连不上、表缺失) 记一笔后抛 ``SourceError``: 和「库里没有读音」分开,
    调用方少一类依据照常做, 但不能据此撤掉已有的结论.

    同一个汉字名字在库里可能有多个读法 (同名不同人), 全部返回, 由调用方逐个比对; 按表顺序、再按 id 排, 结果确定.
    """

    def __init__(self, db: R18Database | Callable[[], R18Database | None] | None) -> None:
        # (fork) 也可以传 getter: 每次查询时才取当前的库, r18 设置热更新换了引擎后不会拿着旧对象
        self._db = db

    async def readings(self, names: Collection[str], *, kind: str | None = None) -> Mapping[str, Sequence[Reading]]:
        wanted = sorted({name for name in names if name})
        source = self._db
        db = cast("R18Database | None", source() if callable(source) else source)
        if db is None or not wanted:
            return {}
        found: dict[str, list[Reading]] = {}
        try:
            async with db.session() as session:
                for table in _tables(kind):
                    stmt = text(
                        f"SELECT name_kanji, name_kana, name_romaji FROM {table} "
                        "WHERE name_kanji = ANY(:names) ORDER BY id"
                    )
                    for start in range(0, len(wanted), _CHUNK):
                        rows = (await session.execute(stmt, {"names": wanted[start : start + _CHUNK]})).all()
                        for kanji, kana, romaji in rows:
                            if not kanji or not (kana or romaji):
                                continue
                            reading = Reading(kanji, SOURCE, kana=kana or None, romaji=romaji or None)
                            if reading not in found.setdefault(kanji, []):
                                found[kanji].append(reading)
        except Exception as exc:
            logger.warning("r18 reading lookup failed", exc_info=True)
            raise report_read_failure("从 r18 查读音", "", exc) from exc  # (fork)
        return found
