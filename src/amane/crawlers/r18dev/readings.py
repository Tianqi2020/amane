"""r18dev 本地库的人名读音 (name_kanji → name_kana / name_romaji), 给名字写法变体查重当读音来源."""

from collections.abc import Collection, Mapping

import structlog
from sqlalchemy import text

from ...utils.name_variants import Reading
from .database import R18Database

logger = structlog.get_logger()

__all__ = ["R18ReadingSource"]

SOURCE = "r18dev"
_TABLES = ("derived_actress", "derived_director")
_CHUNK = 500


class R18ReadingSource:
    """实现 ``ReadingSource``. 库不可用、查询失败或表缺失时返回空表, 不抛错 (只是少一类依据)."""

    def __init__(self, db: R18Database | None) -> None:
        self._db = db

    async def readings(self, names: Collection[str]) -> Mapping[str, Reading]:
        wanted = sorted({name for name in names if name})
        if self._db is None or not wanted:
            return {}
        found: dict[str, Reading] = {}
        try:
            async with self._db.session() as session:
                for table in _TABLES:
                    stmt = text(
                        f"SELECT name_kanji, name_kana, name_romaji FROM {table} WHERE name_kanji = ANY(:names)"
                    )
                    for start in range(0, len(wanted), _CHUNK):
                        rows = (await session.execute(stmt, {"names": wanted[start : start + _CHUNK]})).all()
                        for kanji, kana, romaji in rows:
                            if kanji and (kana or romaji) and kanji not in found:
                                found[kanji] = Reading(kanji, SOURCE, kana=kana or None, romaji=romaji or None)
        except Exception:
            logger.warning("r18 reading lookup failed", exc_info=True)
            return {}
        return found
