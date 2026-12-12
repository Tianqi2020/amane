"""r18dev 本地库里的片商 (derived_maker) 与厂牌 (derived_label): 给「同步片商 / 厂牌名」读牌子的名字."""

from collections import defaultdict
from collections.abc import Collection

from sqlalchemy import text

from ...db.facet_names import R18_TABLES, FilmBrandId, FilmRef, Ids, R18Row, build_brands
from ...db.models import FacetKind
from ...utils.name_key import match_key
from .database import R18Database
from .repository import R18Repository, content_id_candidates, pick_rows, year_matched

__all__ = ["FilmBrandLookup", "generic_names", "load_brand_rows", "load_dvd_ids"]

_BRAND_COLUMN = {FacetKind.STUDIO: "maker_id", FacetKind.PUBLISHER: "label_id"}


async def load_brand_rows(db: R18Database, kind: FacetKind) -> list[R18Row]:
    """整张表读出 (六千到一万多行); 查询失败照常抛出, 由调用方决定怎么降级."""
    table = R18_TABLES[kind]  # 来自硬编码常量, 非用户输入
    async with db.session() as session:
        result = await session.execute(text(f"SELECT id, name_ja, name_en FROM {table} ORDER BY id"))
        return [R18Row(id=int(i), name_ja=ja, name_en=en) for i, ja, en in result.all()]


_PARTNER_COLUMN = {FacetKind.STUDIO: "label_id", FacetKind.PUBLISHER: "maker_id"}
"""一个牌子 (maker / label) 在 derived_video 里的「对方」列: 片商看它有几个厂牌, 厂牌看它被几个片商用."""


async def load_dvd_ids(db: R18Database, kind: FacetKind, brands: Collection[Ids]) -> dict[Ids, frozenset[str]]:
    """每个牌子 (用它的全部 r18dev id 表示) 在 derived_video 里有 dvd_id 的作品的 dvd_id 集合 (大写); 孪生牌子判定用."""
    column = _BRAND_COLUMN[kind]  # 来自硬编码常量, 非用户输入
    owner_of = {i: ids for ids in brands for i in ids}
    found: dict[Ids, set[str]] = defaultdict(set)
    if owner_of:
        async with db.session() as session:
            result = await session.execute(
                text(
                    f"SELECT {column}, upper(dvd_id) FROM derived_video "
                    f"WHERE {column} = ANY(:ids) AND dvd_id IS NOT NULL"
                ),
                {"ids": sorted(owner_of)},
            )
            for brand_id, dvd_id in result.all():
                if brand_id in owner_of and dvd_id:
                    found[owner_of[int(brand_id)]].add(str(dvd_id))
    return {ids: frozenset(found.get(ids, ())) for ids in brands}


async def generic_names(db: R18Database, kind: FacetKind, names: Collection[str]) -> set[str]:
    """泛称: 厂牌的名字若和某个 r18dev 片商同键、且该片商在 r18dev 有 >= 2 个厂牌 (片商这一类反过来: 名字和某厂牌同键、且该厂牌被 >= 2 个片商用),
    这个名字不是一个牌子的专名 (如厂牌「MOODYZ」), 按片只做片级改动、不写名字级规则."""
    if not names:
        return set()
    other = FacetKind.PUBLISHER if kind is FacetKind.STUDIO else FacetKind.STUDIO
    by_key: dict[str, list[str]] = defaultdict(list)
    for name in names:
        by_key[match_key(name)].append(name)
    column, partner = _BRAND_COLUMN[other], _PARTNER_COLUMN[other]  # 来自硬编码常量, 非用户输入
    out: set[str] = set()
    for brand in build_brands(await load_brand_rows(db, other)):
        hit = [n for key in {match_key(x) for x in brand.names()} for n in by_key.get(key, ())]
        if not hit:
            continue
        async with db.session() as session:
            result = await session.execute(
                text(
                    f"SELECT count(DISTINCT {partner}) FROM derived_video "
                    f"WHERE {column} = ANY(:ids) AND {partner} IS NOT NULL"
                ),
                {"ids": list(brand.ids)},
            )
            count = int(result.all()[0][0] or 0)
        if count >= 2:
            out.update(hit)
    return out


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
