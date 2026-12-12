"""与 r18 schema 的唯一契约: 只 SELECT 点名的列.

导入期用同款 SELECT 做 schema 探针; 列被删除或改名则拒绝换名.
"""

import datetime
import difflib
import re
import unicodedata
from collections.abc import Sequence
from typing import TYPE_CHECKING

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..editions import EditionRef, cid_suffix, dvd_id_suffix, edition_ref, pick_by_duration, sibling_refs
from .edition_rows import (
    BODY_LIMIT,
    EVIDENCE_ONLY_KEY,
    candidate_keys,
    cid_regex,
    dvd_id_bounds,
    other_number_specials,
    sorted_rows,
    to_product,
)
from .models import R18Named, R18Person, R18SeriesWork, R18Video, R18VideoDetail

if TYPE_CHECKING:
    from ..models import FileDuration

logger = structlog.get_logger(__name__)

_TITLE_SIMILARITY = 0.5


def _normalize(number: str) -> tuple[str, str] | None:
    m = re.search(r"([a-zA-Z]+)-?(\d+)", number)
    if not m:
        return None
    return m.group(1).lower(), m.group(2)


def content_id_candidates(number: str) -> list[str]:
    # 优先级: 5 位零填充 > 保留原始零填充 > 去掉前导零.
    parsed = _normalize(number)
    if not parsed:
        return []
    prefix, digits = parsed
    digits_int = digits.lstrip("0") or "0"
    padded = f"{prefix}{digits_int:0>5}"
    preserved = f"{prefix}{digits}"
    plain = f"{prefix}{digits_int}"
    out: list[str] = []
    for c in (padded, preserved, plain):
        if c not in out:
            out.append(c)
    return out


def _norm_title(value: object) -> str:
    text = unicodedata.normalize("NFKC", value if isinstance(value, str) else "").casefold()
    return "".join(ch for ch in text if unicodedata.category(ch)[0] not in "PZC")


def _same_film(main: dict, other: dict) -> bool:
    """通販行与主行是同一部片: 厂商 ID 相同, 或规范化后的日文标题相似 (相似度 >= 0.5 或前缀相同).

    同一 dvd_id 在 DMM 上会被不同年代 / 不同厂商的作品复用, 只凭番号命中不足以认定同一部.
    """
    maker, other_maker = main.get("maker_id"), other.get("maker_id")
    if maker is not None and maker == other_maker:
        return True
    a, b = _norm_title(main.get("title_ja")), _norm_title(other.get("title_ja"))
    if not a or not b:
        return False
    return a[:6] == b[:6] or difflib.SequenceMatcher(None, a, b).ratio() >= _TITLE_SIMILARITY


def _row_year(row: dict) -> int | None:
    released = row.get("release_date")
    return released.year if isinstance(released, datetime.date) else None


def pick_rows(
    rows: list[dict], content_ids: Sequence[str] = (), year: int | None = None
) -> tuple[dict, dict | None] | None:
    """同号多行中选主行与通販行: 配信 (digital) 行为主, 通販 (mono) 行只在与主行是同一部片时补实体日与封面.

    ``content_ids`` 是番号的 content_id 候选: 同类多行里 content_id 精确命中的排在只靠 dvd_id 命中的前面,
    其余保持 ``rows`` 顺序 (最早发行在前). 多条配信行时优先选能配上通販行的; 只有一种时它就是主行; 两种都没有 (レンタル / 电子书等) 时取第一行.

    ``year`` 给出且有发行年份相符 (没有就放宽到差一年, 跨年发售) 的行时, 主行只在这些行里选 (同号可能是不同年的两部片); 通販行仍在全部行里
    按 ``_same_film`` 配对 (配信与实体版可以跨年). 没有相符的行时与不给 ``year`` 一样.
    """
    if not rows:
        return None
    exact = frozenset(content_ids)
    ordered = sorted(rows, key=lambda row: 0 if row.get("content_id") in exact else 1)
    in_year = [row for row in ordered if year is not None and _row_year(row) == year] or [
        row for row in ordered if year is not None and (y := _row_year(row)) is not None and abs(y - year) == 1
    ]
    if in_year:
        digital = next((row for row in in_year if row.get("service_code") == "digital"), None)
        if digital is not None:
            monos = [row for row in ordered if row.get("service_code") == "mono"]
            return digital, next((row for row in monos if _same_film(digital, row)), None)
        mono_main = next((row for row in in_year if row.get("service_code") == "mono"), None)
        return (mono_main if mono_main is not None else in_year[0]), None
    digitals = [row for row in ordered if row.get("service_code") == "digital"]
    monos = [row for row in ordered if row.get("service_code") == "mono"]
    if digitals:
        # 同号多条配信行 (不同年代的作品复用同一番号) 时, 优先选能配上同一部片通販行的那条; 都配不上取排序里第一条.
        # 排在最前的配信行 content_id 已与番号原样精确命中时不再看别的行 (带前缀的是别片).
        first = digitals[0]
        candidates = digitals[:1] if first.get("content_id") in exact else digitals
        for digital in candidates:
            partner = next((row for row in monos if _same_film(digital, row)), None)
            if partner is not None:
                return digital, partner
        return first, None
    if monos:
        return monos[0], None
    return rows[0], None


_VIDEO_COLS = (
    "content_id, service_code, dvd_id, title_en, title_ja, comment_en, comment_ja, "
    "runtime_mins, release_date, sample_url, maker_id, label_id, series_id, "
    "jacket_full_url, jacket_thumb_url, gallery_full_first, gallery_full_last, "
    "gallery_thumb_first, gallery_thumb_last"
)


class R18Repository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def find_video_rows(self, number: str) -> list[dict]:
        # dvd_id 精确 (大小写不敏感) 或 content_id 落在零填充变体集合内; 配信行常无 dvd_id, 靠 content_id 命中.
        # 排序只为让结果确定: 最早发行的在前 (原版先于再发), 日期相同按 content_id.
        candidates = content_id_candidates(number)
        stmt = text(
            f"SELECT {_VIDEO_COLS} FROM derived_video "
            "WHERE upper(dvd_id) = upper(:number) OR content_id = ANY(:cids) "
            "ORDER BY release_date ASC NULLS LAST, content_id LIMIT 50"
        )
        result = await self.session.execute(stmt, {"number": number, "cids": candidates})
        return [dict(row) for row in result.mappings().all()]

    async def find_mono_content_ids(self, number: str, limit: int = 3) -> list[str]:
        """番号的通販 (mono) 行 cid, 最早发行的在前. 通販 cid 带厂牌前缀 (``1moon003``、``h_1234abc123`` 一类),
        前缀从番号推不出来, 靠镜像里 dvd_id 与 cid 的对应关系取 (Q105)."""
        stmt = text(
            "SELECT content_id FROM derived_video "
            "WHERE service_code = 'mono' AND (upper(dvd_id) = upper(:number) OR content_id = ANY(:cids)) "
            "ORDER BY release_date ASC NULLS LAST, content_id LIMIT :limit"
        )
        result = await self.session.execute(
            stmt, {"number": number, "cids": content_id_candidates(number), "limit": limit}
        )
        return [str(row[0]) for row in result.all() if row[0]]

    async def find_edition_rows(
        self, number: str, *, anchor: dict | None = None, anchor_cid: str | None = None
    ) -> list[dict]:
        """同一部片的全部商品行 (普通版、特典版、分割版、包装版...), 最早发行的在前, 至多 ``BODY_LIMIT`` 条. 全部走索引 (见 ``edition_rows``).

        1. 同号商品: 品番前缀范围 (``SDDE-733`` 含 ``SDDE-733-V``) 找到实体商品, 再按它们的厂商代码与后缀拼出配信商品
           (配信行带店铺前缀又没有品番, ``find_video_rows`` 找不到) 与通用后缀 ``v`` / ``ex`` / ``sp`` 的去零 cid 键, 等值查询;
           查回来的行用 ``cid_suffix`` 严格过滤, 并要求与参照行是同一部片 (同一品番会被不同年代的作品复用).
        2. 另起番号的特典版: 同片商、参照行发行日前后 60 天的行里, 标题带特典标记且标题核心与参照行相同的; 其中与参照行演员有交集、去掉标记后
           整题相似度 >= 0.8 且片长比参照行长的才是确认的 (可被选), 其余行带 ``EVIDENCE_ONLY_KEY`` 只作证据.

        ``anchor`` 是调用方已选中的主行, 作同一部片的参照; DMM 一侧只有选定页的 cid (``anchor_cid``), 取镜像里 cid 相同的行; 都没给时取品番精确命中的行.
        """
        bounds = dvd_id_bounds(number)
        if not bounds:
            return []
        clause = " OR ".join(f"(upper(dvd_id) >= :lo{i} AND upper(dvd_id) < :hi{i})" for i in range(len(bounds)))
        params: dict[str, object] = {}
        for i, (low, high) in enumerate(bounds):
            params[f"lo{i}"], params[f"hi{i}"] = low, high
        by_dvd = await self.session.execute(
            text(
                f"SELECT {_VIDEO_COLS} FROM derived_video WHERE {clause} "
                "ORDER BY release_date ASC NULLS LAST, content_id, service_code LIMIT 60"
            ),
            params,
        )
        found = [dict(row) for row in by_dvd.mappings().all() if dvd_id_suffix(number, row.get("dvd_id")) is not None]
        seeds = [*found, *([anchor] if anchor is not None else [])]
        keys = candidate_keys(number, seeds)
        by_key = await self.session.execute(
            text(
                f"SELECT {_VIDEO_COLS} FROM derived_video "
                "WHERE lower(replace(replace(content_id, '0', ''), '-', '')) = ANY(:keys) "
                "AND content_id ~ :pattern "
                "ORDER BY release_date ASC NULLS LAST, content_id, service_code LIMIT 100"
            ),
            {"keys": keys, "pattern": cid_regex(number)},
        )
        rows = {
            (row["content_id"], row["service_code"]): dict(row)
            for row in by_key.mappings().all()
            if cid_suffix(number, row["content_id"]) is not None
        }
        for row in found:
            rows.setdefault((row["content_id"], row["service_code"]), row)
        if anchor is None and anchor_cid is not None:
            anchor = next((r for r in rows.values() if r["content_id"] == anchor_cid), None)
        reference = anchor or next((r for r in found if dvd_id_suffix(number, r.get("dvd_id")) == ""), None)
        if reference is None:
            reference = next(iter(sorted_rows(list(rows.values()))), None)
        if reference is not None:
            # 同号商品要与参照行是同一部片: 品番被不同年代 / 不同片商的作品复用时, 别片的商品不能混进来.
            rows = {key: row for key, row in rows.items() if row is reference or _same_film(reference, row)}
        ordered = sorted_rows(list(rows.values()))
        if reference is not None:
            ordered.extend(await self._other_number_specials(number, reference, ordered))
        return ordered[:BODY_LIMIT]

    async def _other_number_specials(self, number: str, reference: dict, known: list[dict]) -> list[dict]:
        """另起番号的特典版 (``CAWB-078`` 对 ``CAWD-077``): 同片商、参照行发行日前后 60 天内的行, 再按标题 / 演员 / 片长判定 (见 ``other_number_specials``)."""
        maker = reference.get("maker_id")
        released = reference.get("release_date")
        if maker is None or not isinstance(released, datetime.date):
            return []
        window = datetime.timedelta(days=60)
        stmt = text(
            f"SELECT {_VIDEO_COLS} FROM derived_video WHERE maker_id = :maker "
            "AND release_date >= :since AND release_date <= :until AND title_ja IS NOT NULL "
            "ORDER BY release_date ASC NULLS LAST, content_id, service_code LIMIT 400"
        )
        result = await self.session.execute(
            stmt, {"maker": maker, "since": released - window, "until": released + window}
        )
        candidates = [dict(r) for r in result.mappings().all()]
        known_ids = [str(r["content_id"]) for r in known]
        # 先只按标题找出候选, 有候选才查演员 (多数番号没有另起番号的特典版, 不多发查询).
        confirmed, evidence = other_number_specials(reference, candidates, number, known=known_ids)
        possible = [*confirmed, *evidence]
        if not possible:
            return []
        cast = await self._cast_ids([str(reference["content_id"]), *(str(r["content_id"]) for r in possible)])
        confirmed, evidence = other_number_specials(reference, candidates, number, known=known_ids, cast=cast)
        return sorted_rows(confirmed) + sorted_rows([{**row, EVIDENCE_ONLY_KEY: True} for row in evidence])

    async def _cast_ids(self, content_ids: list[str]) -> dict[str, frozenset[int]]:
        """商品 → 演员 id 集合."""
        stmt = text("SELECT content_id, actress_id FROM derived_video_actress WHERE content_id = ANY(:cids)")
        rows = (await self.session.execute(stmt, {"cids": content_ids})).all()
        cast: dict[str, set[int]] = {}
        for content_id, actress_id in rows:
            cast.setdefault(str(content_id), set()).add(int(actress_id))
        return {cid: frozenset(ids) for cid, ids in cast.items()}

    async def find_series(self, number: str) -> R18Named | None:
        """番号所在的系列; 配信与通販两种行任一带 ``series_id`` 即可, 都没有 (或系列表缺行) 返回 None."""
        candidates = content_id_candidates(number)
        stmt = text(
            "SELECT series_id FROM derived_video "
            "WHERE (upper(dvd_id) = upper(:number) OR content_id = ANY(:cids)) AND series_id IS NOT NULL "
            "ORDER BY release_date ASC NULLS LAST, content_id LIMIT 1"
        )
        row = (await self.session.execute(stmt, {"number": number, "cids": candidates})).first()
        if row is None:
            return None
        return await self._get_named("derived_series", row[0]) or R18Named(id=row[0])

    async def list_series_works(self, series_id: int, limit: int = 2000) -> list[R18SeriesWork]:
        """系列下的全部行 (配信与通販); 同一部片的多行由调用方按番号合并."""
        stmt = text(
            "SELECT content_id, service_code, dvd_id, title_ja, release_date, jacket_thumb_url, jacket_full_url "
            "FROM derived_video WHERE series_id = :series_id "
            "ORDER BY release_date ASC NULLS LAST, content_id LIMIT :limit"
        )
        rows = (await self.session.execute(stmt, {"series_id": series_id, "limit": limit})).mappings().all()
        return [R18SeriesWork.model_validate(dict(row)) for row in rows]

    async def get_detail(
        self, number: str, year: int | None = None, file_duration: FileDuration | None = None
    ) -> R18VideoDetail | None:
        """同号的详情. ``file_duration`` 给出且选中的主行片长与文件对不上时, 在同一部片的全部商品里按文件片长重选
        (特典版、分割版, 或带店铺前缀而 ``find_video_rows`` 找不到的配信行); 没有结论时保持原来的主行."""
        rows = await self.find_video_rows(number)
        picked = pick_rows(rows, content_id_candidates(number), year)
        if picked is None:
            return None
        row, mono_row = picked
        edition: EditionRef | None = None
        candidates: list[EditionRef] = []
        if file_duration is not None and file_duration.matches(row.get("runtime_mins")) is False:
            try:
                # 重选的查询失败 (语句超时、连接断开) 不能连累主流程: savepoint 回滚后会话仍可用, 保持原来的主行.
                async with self.session.begin_nested():
                    row, mono_row, edition, candidates = await self._reselect_by_duration(
                        number, row, mono_row, file_duration, year
                    )
            except Exception as exc:
                logger.warning("edition reselect failed, keeping the first row", number=number, error=str(exc))

        video = R18Video.model_validate(row)
        cid = video.content_id

        maker = await self._get_named("derived_maker", row.get("maker_id"))
        label = await self._get_named("derived_label", row.get("label_id"))
        series = await self._get_named("derived_series", row.get("series_id"))
        actresses = await self._actresses(cid)
        actors = await self._actors(cid)
        directors = await self._directors(cid)
        categories = await self._categories(cid)
        trailer = await self._trailer(cid)

        return R18VideoDetail(
            video=video,
            mono_video=R18Video.model_validate(mono_row) if mono_row is not None else None,
            maker=maker,
            label=label,
            series=series,
            actresses=actresses,
            actors=actors,
            directors=directors,
            categories=categories,
            trailer_url=trailer or video.sample_url,
            edition=edition,
            edition_candidates=candidates,
        )

    async def _reselect_by_duration(
        self, number: str, row: dict, mono_row: dict | None, file_duration: FileDuration, year: int | None = None
    ) -> tuple[dict, dict | None, EditionRef | None, list[EditionRef]]:
        """按文件片长在同一部片的全部商品里重选主行; 通販伙伴取同后缀、同一部片的实体行 (配不上就没有). 没有结论时主行不变.
        第四项是同一部片里内容不同的商品 (特典版 / 分割版) 的记录, 无论有没有换商品都带出.
        给了 ``year`` (hint 的年份) 时只在发行年份相差不超过一年的商品里选: 同号的别的年代作品不能因为片长吻合被选中."""
        found = await self.find_edition_rows(number, anchor=row)
        if year is not None:
            found = [r for r in found if (y := _row_year(r)) is None or abs(y - year) <= 1]
        products = {(p.product_id, p.service): (p, r) for r in found for p in (to_product(number, r),)}
        standards = [p for p, _ in products.values() if p.is_standard]
        others = [p for p, _ in products.values() if not p.is_standard]
        pick = pick_by_duration(standards, others, file_duration)
        siblings = sibling_refs(standards, others)
        if pick is None or (pick.product.product_id, pick.product.service) == (
            row["content_id"],
            row.get("service_code"),
        ):
            return row, mono_row, None, siblings
        chosen = products[(pick.product.product_id, pick.product.service)][1]
        partner: dict | None = None
        if chosen.get("service_code") == "digital":
            partner = next(
                (
                    r
                    for p, r in products.values()
                    if p.service == "mono"
                    and p.same_number == pick.product.same_number
                    and p.suffix == pick.product.suffix
                    and _same_film(chosen, r)
                ),
                None,
            )
        ref = edition_ref(pick, dvd_id=chosen.get("dvd_id") or (partner or {}).get("dvd_id"))
        logger.info(
            "edition chosen by file duration",
            number=number,
            content_id=chosen.get("content_id"),
            kind=str(ref.kind),
            replaced=row.get("content_id"),
            runtime=chosen.get("runtime_mins"),
        )
        return chosen, partner, ref, siblings

    async def _get_named(self, table: str, entity_id: int | None) -> R18Named | None:
        if entity_id is None:
            return None
        # table 来自硬编码常量, 非用户输入.
        stmt = text(f"SELECT id, name_en, name_ja FROM {table} WHERE id = :id")
        row = (await self.session.execute(stmt, {"id": entity_id})).mappings().first()
        return R18Named.model_validate(dict(row)) if row else None

    async def _actresses(self, content_id: str) -> list[R18Person]:
        stmt = text(
            "SELECT a.id, a.name_romaji, a.name_kanji, a.name_kana "
            "FROM derived_video_actress va JOIN derived_actress a ON a.id = va.actress_id "
            "WHERE va.content_id = :cid ORDER BY va.ordinality NULLS LAST"
        )
        rows = (await self.session.execute(stmt, {"cid": content_id})).mappings().all()
        return [R18Person.model_validate(dict(r)) for r in rows]

    async def _actors(self, content_id: str) -> list[R18Person]:
        stmt = text(
            "SELECT a.id, NULL AS name_romaji, a.name_kanji, a.name_kana "
            "FROM derived_video_actor va JOIN derived_actor a ON a.id = va.actor_id "
            "WHERE va.content_id = :cid ORDER BY va.ordinality NULLS LAST"
        )
        rows = (await self.session.execute(stmt, {"cid": content_id})).mappings().all()
        return [R18Person.model_validate(dict(r)) for r in rows]

    async def _directors(self, content_id: str) -> list[R18Person]:
        stmt = text(
            "SELECT d.id, d.name_romaji, d.name_kanji, d.name_kana "
            "FROM derived_video_director vd JOIN derived_director d ON d.id = vd.director_id "
            "WHERE vd.content_id = :cid"
        )
        rows = (await self.session.execute(stmt, {"cid": content_id})).mappings().all()
        return [R18Person.model_validate(dict(r)) for r in rows]

    async def _categories(self, content_id: str) -> list[R18Named]:
        stmt = text(
            "SELECT c.id, c.name_en, c.name_ja "
            "FROM derived_video_category vc JOIN derived_category c ON c.id = vc.category_id "
            "WHERE vc.content_id = :cid"
        )
        rows = (await self.session.execute(stmt, {"cid": content_id})).mappings().all()
        return [R18Named.model_validate(dict(r)) for r in rows]

    async def _trailer(self, content_id: str) -> str | None:
        stmt = text("SELECT url FROM source_dmm_trailer WHERE content_id = :cid LIMIT 1")
        row = (await self.session.execute(stmt, {"cid": content_id})).first()
        return row[0] if row else None

    @staticmethod
    def index_signature(definition: str) -> str:
        """索引定义的比对签名: 取列 / 表达式部分, 去掉类型转换 (``::text``)、括号与空白. 官方 dump 的索引名是 PG 自动取的
        (``derived_video_lower_idx3``), 定义里带转换与多余括号, 与 ``index_statements`` 的写法不同; 按表达式比才认得出已经有了."""
        body = re.split(
            r"\bON\s+(?:\w+\.)?derived_video\b(?:\s+USING\s+\w+)?", definition, maxsplit=1, flags=re.IGNORECASE
        )[-1]
        body = re.sub(r"::[a-z ]+?(?=[,)])", "", body, flags=re.IGNORECASE)
        return re.sub(r"[\s()]", "", body).lower()

    @staticmethod
    def index_statements() -> Sequence[str]:
        # find_video_rows 按 upper(dvd_id) 匹配, 没有表达式索引就是全表扫描 (百万行级约 6 秒); 导入器在换名前补建.
        # find_edition_rows 另按去零的 cid (``lower(replace(replace(content_id, '0', ''), '-', ''))``) 等值查询和按 maker_id 缩小范围;
        # 官方 dump 已带这两个索引 (名字是 PG 自动取的 ``derived_video_lower_idx3``), 同名时这里不重复建.
        return (
            "CREATE INDEX IF NOT EXISTS derived_video_upper_dvd_id_idx ON derived_video (upper(dvd_id))",
            "CREATE INDEX IF NOT EXISTS derived_video_lower_idx3 ON derived_video "
            "(lower(replace(replace(content_id, '0', ''), '-', '')))",
            "CREATE INDEX IF NOT EXISTS derived_video_maker_id_idx ON derived_video (maker_id)",
        )

    @staticmethod
    def schema_probes() -> Sequence[str]:
        # 覆盖运行时实际依赖的表与列; 任一条失败则拒绝换名. 修改查询时必须同步修改此处.
        return (
            f"SELECT {_VIDEO_COLS} FROM derived_video LIMIT 1",
            "SELECT id, name_en, name_ja FROM derived_maker LIMIT 1",
            "SELECT id, name_en, name_ja FROM derived_label LIMIT 1",
            "SELECT id, name_en, name_ja FROM derived_series LIMIT 1",
            "SELECT id, name_en, name_ja FROM derived_category LIMIT 1",
            "SELECT id, name_romaji, name_kanji, name_kana FROM derived_actress LIMIT 1",
            "SELECT id, name_kanji, name_kana FROM derived_actor LIMIT 1",
            "SELECT id, name_romaji, name_kanji, name_kana FROM derived_director LIMIT 1",
            "SELECT content_id, actress_id, ordinality FROM derived_video_actress LIMIT 1",
            "SELECT content_id, actor_id, ordinality FROM derived_video_actor LIMIT 1",
            "SELECT content_id, category_id FROM derived_video_category LIMIT 1",
            "SELECT content_id, director_id FROM derived_video_director LIMIT 1",
            "SELECT content_id, url FROM source_dmm_trailer LIMIT 1",
        )
