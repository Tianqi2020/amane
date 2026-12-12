"""r18dev 本地库里的片商 (derived_maker) 与厂牌 (derived_label): 给「同步片商 / 厂牌名」读牌子的名字."""

from sqlalchemy import text

from ...db.facet_names import R18_TABLES, FilmBrandId, FilmRef, R18Row
from ...db.models import FacetKind
from .database import R18Database
from .repository import R18Repository, content_id_candidates, pick_rows

__all__ = ["FilmBrandLookup", "load_brand_rows"]

_BRAND_COLUMN = {FacetKind.STUDIO: "maker_id", FacetKind.PUBLISHER: "label_id"}


async def load_brand_rows(db: R18Database, kind: FacetKind) -> list[R18Row]:
    """整张表读出 (六千到一万多行); 查询失败照常抛出, 由调用方决定怎么降级."""
    table = R18_TABLES[kind]  # 来自硬编码常量, 非用户输入
    async with db.session() as session:
        result = await session.execute(text(f"SELECT id, name_ja, name_en FROM {table} ORDER BY id"))
        return [R18Row(id=int(i), name_ja=ja, name_en=en) for i, ja, en in result.all()]


class FilmBrandLookup:
    """一部片在 r18dev 里属于哪个牌子 (maker_id / label_id): 与刮削同一套选行逻辑 (``find_video_rows`` + ``pick_rows``, 不取演员等别的信息).

    同一部片 (番号 + 年份) 只查一次, 片商与厂牌两类共用缓存. 查询失败照常抛出, 由调用方决定怎么降级.
    """

    def __init__(self, db: R18Database) -> None:
        self._db = db
        self._cache: dict[tuple[str, int | None], tuple[bool, int | None, int | None]] = {}

    async def brand_id(self, kind: FacetKind, film: FilmRef) -> FilmBrandId:
        key = (film.number.upper(), film.year)
        if key not in self._cache:
            self._cache[key] = await self._fetch(film)
        in_r18, maker_id, label_id = self._cache[key]
        return FilmBrandId(in_r18=in_r18, brand_id=maker_id if kind is FacetKind.STUDIO else label_id)

    async def _fetch(self, film: FilmRef) -> tuple[bool, int | None, int | None]:
        async with self._db.session() as session:
            rows = await R18Repository(session).find_video_rows(film.number)
        picked = pick_rows(rows, content_id_candidates(film.number), film.year)
        if picked is None:
            return False, None, None
        main, partner = picked
        # 主行没有牌子编号时, 同一部片的通販行 (pick_rows 已核对是同一部) 可以补空位; 两边都有时只信主行.
        ids = [
            main.get(column) if main.get(column) is not None else (partner or {}).get(column)
            for column in (_BRAND_COLUMN[FacetKind.STUDIO], _BRAND_COLUMN[FacetKind.PUBLISHER])
        ]
        return True, ids[0], ids[1]
