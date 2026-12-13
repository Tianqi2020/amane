"""r18dev 本地库里的片商 (derived_maker) 与厂牌 (derived_label): 给「同步片商 / 厂牌名」读牌子的名字."""

import datetime
from collections import defaultdict
from collections.abc import Collection

from sqlalchemy import text

from ...db.facet_names import R18_TABLES, DvdFilm, FilmBrandId, FilmRef, Ids, R18Row, build_brands, match_key
from ...db.models import FacetKind
from .database import R18Database
from .repository import R18Repository, _same_film, content_id_candidates, pick_rows, year_matched

__all__ = ["FilmBrandLookup", "generic_keys", "generic_names", "load_brand_rows", "load_dvd_ids", "same_dvd_film"]

_BRAND_COLUMN = {FacetKind.STUDIO: "maker_id", FacetKind.PUBLISHER: "label_id"}


async def load_brand_rows(db: R18Database, kind: FacetKind) -> list[R18Row]:
    """整张表读出 (六千到一万多行); 查询失败照常抛出, 由调用方决定怎么降级."""
    table = R18_TABLES[kind]  # 来自硬编码常量, 非用户输入
    async with db.session() as session:
        result = await session.execute(text(f"SELECT id, name_ja, name_en FROM {table} ORDER BY id"))
        return [R18Row(id=int(i), name_ja=ja, name_en=en) for i, ja, en in result.all()]


def _row_year(value: object) -> int | None:
    return value.year if isinstance(value, datetime.date) else None


async def load_dvd_ids(
    db: R18Database, kind: FacetKind, brands: Collection[Ids]
) -> dict[Ids, dict[str, tuple[DvdFilm, ...]]]:
    """每个牌子 (用它的全部 r18dev id 表示) 在 derived_video 里有 dvd_id 的作品: dvd_id (大写) → 带这个 dvd_id 的行 (标题、年份、片商); 孪生牌子判定用."""
    column = _BRAND_COLUMN[kind]  # 来自硬编码常量, 非用户输入
    owner_of = {i: ids for ids in brands for i in ids}
    found: dict[Ids, dict[str, list[DvdFilm]]] = defaultdict(lambda: defaultdict(list))
    if owner_of:
        async with db.session() as session:
            result = await session.execute(
                text(
                    f"SELECT {column}, upper(dvd_id), title_ja, release_date, maker_id FROM derived_video "
                    f"WHERE {column} = ANY(:ids) AND dvd_id IS NOT NULL"
                ),
                {"ids": sorted(owner_of)},
            )
            for brand_id, dvd_id, title, released, maker_id in result.all():
                if brand_id in owner_of and dvd_id:
                    found[owner_of[int(brand_id)]][str(dvd_id)].append(
                        DvdFilm(title, _row_year(released), int(maker_id) if maker_id is not None else None)
                    )
    return {ids: {d: tuple(rows) for d, rows in found.get(ids, {}).items()} for ids in brands}


def same_dvd_film(a: DvdFilm, b: DvdFilm, year_counts: bool = True) -> bool:
    """同一个 dvd_id 在两个牌子下的两行是同一部片: 片商相同、日文标题相似 (与刮削配通販行同一套 ``_same_film``), 或发行年相差不超过 1
    (配信行常没有标题; ``year_counts`` 为假时不凭这一条, 极小的牌子用). 被不同年代复用的番号不算."""
    if a.maker is not None and a.maker == b.maker:
        return True
    if _same_film({"maker_id": None, "title_ja": a.title}, {"maker_id": None, "title_ja": b.title}):
        return True
    return year_counts and a.year is not None and b.year is not None and abs(a.year - b.year) <= 1


async def generic_keys(db: R18Database, kind: FacetKind) -> frozenset[str]:
    """泛称的比对键: 厂牌的名字若和某个 r18dev 片商同键、且该片商在 r18dev 有 >= 2 个厂牌 (片商这一类反过来: 名字和某厂牌同键、且该厂牌被 >= 2 个片商用),
    这个名字不是一个牌子的专名 (如厂牌「MOODYZ」). 只查一次 (所有 (片商, 厂牌) 对一条查询取回), 不依赖库里的名字, 可以按数据包缓存."""
    other = FacetKind.PUBLISHER if kind is FacetKind.STUDIO else FacetKind.STUDIO
    partners: dict[int, set[int]] = defaultdict(set)
    async with db.session() as session:
        result = await session.execute(
            text(
                "SELECT DISTINCT maker_id, label_id FROM derived_video WHERE maker_id IS NOT NULL AND label_id IS NOT NULL"
            )
        )
        for maker_id, label_id in result.all():
            if other is FacetKind.STUDIO:  # 片商牌子看它有几个厂牌; 厂牌牌子看它被几个片商用
                partners[int(maker_id)].add(int(label_id))
            else:
                partners[int(label_id)].add(int(maker_id))
    out: set[str] = set()
    for brand in build_brands(await load_brand_rows(db, other)):
        if len({p for i in brand.ids for p in partners.get(i, ())}) >= 2:
            out.update(match_key(n) for n in brand.names())
    return frozenset(out)


async def generic_names(db: R18Database, kind: FacetKind, names: Collection[str]) -> set[str]:
    """``names`` 里属于泛称的 (见 ``generic_keys``): 按片只做片级改动、不写名字级规则."""
    if not names:
        return set()
    keys = await generic_keys(db, kind)
    return {n for n in names if match_key(n) in keys}


class FilmBrandLookup:
    """一部片在 r18dev 里属于哪个牌子 (maker_id / label_id): 与刮削同一套选行逻辑 (``find_video_rows`` + ``pick_rows``, 不取演员等别的信息).

    同一部片 (番号 + 年份) 只查一次, 片商与厂牌两类共用缓存. 查询失败照常抛出, 由调用方决定怎么降级.
    """

    def __init__(self, db: R18Database) -> None:
        self._db = db
        self._cache: dict[tuple[str, int | None], tuple[bool, int | None, int | None]] = {}
        self._pins: dict[tuple[FacetKind, str, int | None], int] = {}

    def pin(self, kind: FacetKind, film: FilmRef, brand_id: int) -> None:
        """这部片这一类的牌子编号固定用 ``brand_id`` (快照里记的编号), 不用现查的: 数据包更新之后、片重刮以前, 刮削核对用的是快照里的编号,
        同步跟着它判断才不会和刮削来回改; 重刮之后快照与现查一致, 不再需要."""
        self._pins[kind, film.number.upper(), film.year] = brand_id

    async def brand_id(self, kind: FacetKind, film: FilmRef) -> FilmBrandId:
        key = (film.number.upper(), film.year)
        if key not in self._cache:
            self._cache[key] = await self._fetch(film)
        pinned = self._pins.get((kind, *key))
        if pinned is not None:
            return FilmBrandId(in_r18=True, brand_id=pinned)
        in_r18, maker_id, label_id = self._cache[key]
        return FilmBrandId(in_r18=in_r18, brand_id=maker_id if kind is FacetKind.STUDIO else label_id)

    async def _fetch(self, film: FilmRef) -> tuple[bool, int | None, int | None]:
        async with self._db.session() as session:
            rows = await R18Repository(session).find_video_rows(film.number)
        picked = pick_rows(rows, content_id_candidates(film.number), film.year)
        if picked is None:
            return False, None, None
        main, partner = picked
        # 年份没选中行、而候选行里有不止一个牌子编号 (同一个番号被不同年代 / 不同牌子复用): 分不清是哪一部, 按认不到处理.
        ambiguous = not year_matched(rows, film.year)
        # 主行没有牌子编号时, 同一部片的通販行 (pick_rows 已核对是同一部) 可以补空位; 两边都有时只信主行.
        candidates = [row for row in rows if row.get("service_code") == "digital"] or rows
        ids = [
            None
            if ambiguous and len({row.get(column) for row in candidates if row.get(column) is not None}) > 1
            else (main.get(column) if main.get(column) is not None else (partner or {}).get(column))
            for column in (_BRAND_COLUMN[FacetKind.STUDIO], _BRAND_COLUMN[FacetKind.PUBLISHER])
        ]
        return True, ids[0], ids[1]
