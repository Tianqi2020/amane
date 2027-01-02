"""与 r18 schema 的唯一契约: 只 SELECT 点名的列.

导入期用同款 SELECT 做 schema 探针; 列被删除或改名则拒绝换名.
"""

import datetime
import difflib
import re
import unicodedata
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

import structlog
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from ... import failures  # (fork)
from ...utils.trailer_quality import best_first  # (fork)
from .. import partial  # (fork)
from ..editions import EditionRef, tight_runtime
from ..same_number import (
    Candidate,
    Selection,
    is_distinct,
    names_clue,
    path_segments,
    report_undecided,
    select_by_evidence,
    year_clue,
)
from ..work_number import split_cid_number
from .database import report_read_failure  # (fork)
from .models import R18Named, R18Person, R18Product, R18SeriesWork, R18Video, R18VideoDetail, R18WorkTraits
from .sibling_fill import fill_from_siblings, same_title_start

if TYPE_CHECKING:
    from ..models import FileDuration, SearchHint

logger = structlog.get_logger(__name__)

_TITLE_SIMILARITY = 0.5
_RESELECT_ALERT = "r18_edition_reselect"  # (fork)


def _normalize(number: str) -> tuple[str, str] | None:
    return split_cid_number(number)


def padded_dvd_id(number: str) -> str:
    """(fork) 镜像里有些品番的编号补到 6 位 (``XYZ-000054``); 拆不出番号时给原样大写 (不多匹配任何行)."""
    parsed = _normalize(number)
    if not parsed:
        return number.upper()
    return f"{parsed[0].upper()}-{int(parsed[1]):06d}"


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
    """通販行与主行是同一部片: 厂商 ID 相同且发行年相差不超过一年, 或规范化后的日文标题相似 (相似度 >= 0.5, 或短标题至少 10 字且是长标题的开头).

    同一 dvd_id 在 DMM 上会被不同年代 / 不同厂商的作品复用, 只凭番号命中不足以认定同一部. (fork) 同片商也可能隔几年复用番号,
    与 ``_same_row_film`` 一样要求年差 <= 1 (缺日期的行不据此否定).
    """
    maker, other_maker = main.get("maker_id"), other.get("maker_id")
    year, other_year = _row_year(main), _row_year(other)
    close = year is None or other_year is None or abs(year - other_year) <= 1
    if maker is not None and maker == other_maker and close:
        return True
    a, b = _norm_title(main.get("title_ja")), _norm_title(other.get("title_ja"))
    if not a or not b:
        return False
    return same_title_start(a, b) or difflib.SequenceMatcher(None, a, b).ratio() >= _TITLE_SIMILARITY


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


def _row_key(row: dict) -> str:
    return f"{row.get('content_id')}|{row.get('service_code')}"


def _row_candidates(
    rows: Sequence[dict],
    hint: SearchHint | None,
    clue_names: Mapping[str, Sequence[str]] | None = None,
    file_path: str | None = None,
) -> list[Candidate]:
    path_text = path_segments(file_path)
    films = _film_groups(rows)
    return [
        Candidate(
            key=_row_key(row),
            detail=(
                f"{row.get('content_id')} / 片商 {row.get('maker_id') or '-'} / {row.get('release_date') or '-'} / "
                f"{row.get('runtime_mins') or '-'} 分 / {row.get('title_ja') or '-'}"
            ),
            runtime=row.get("runtime_mins"),
            maker=str(row["maker_id"]) if row.get("maker_id") is not None else "",
            year=_row_year(row),
            path_clue=names_clue((clue_names or {}).get(_row_key(row), ()), path_text),
            year_clue=(y := _row_year(row)) is not None and year_clue([y], file_path),
            film=films[index],
            hint_match=hint is not None
            and hint.year is not None
            and (y := _row_year(row)) is not None
            and abs(y - hint.year) <= 1,
        )
        for index, row in enumerate(rows)
    ]


def _same_row_film(a: dict, b: dict) -> bool:
    """镜像里两行是同一部片: 日文标题相近; 或片商 id 相同且年份相差不超过一年; 或发售日相同且片长相差不超过 3 分
    (配信行常没有日文标题, 片商 id 也可能与通販行不同: BAZX-148 的配信 40586 / 通販 40071)."""
    ta, tb = _norm_title(a.get("title_ja")), _norm_title(b.get("title_ja"))
    if ta and tb and (same_title_start(ta, tb) or difflib.SequenceMatcher(None, ta, tb).ratio() >= _TITLE_SIMILARITY):
        return True
    ya, yb = _row_year(a), _row_year(b)
    if (
        a.get("maker_id") is not None
        and a.get("maker_id") == b.get("maker_id")
        and (ya is None or yb is None or abs(ya - yb) <= 1)
    ):
        return True
    ra, rb = a.get("runtime_mins"), b.get("runtime_mins")
    return (
        a.get("release_date") is not None
        and a.get("release_date") == b.get("release_date")
        and isinstance(ra, int)
        and isinstance(rb, int)
        and abs(ra - rb) <= 3
    )


def _film_groups(rows: Sequence[dict]) -> list[str]:
    """各行的「同一部片」分组键 (按 ``_same_row_film`` 连通)."""
    parent = list(range(len(rows)))

    def root(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(len(rows)):
        for j in range(i + 1, len(rows)):
            if _same_row_film(rows[i], rows[j]):
                parent[root(j)] = root(i)
    return [f"film{root(i)}" for i in range(len(rows))]


def several_films(rows: Sequence[dict]) -> bool:
    """同号各行里有不同的片 (片商 id 不同, 或年份相差一年以上)."""
    cands = _row_candidates(rows, None)
    return any(is_distinct(a, b) for i, a in enumerate(cands) for b in cands[i + 1 :])


def select_row_film(
    rows: Sequence[dict],
    file_duration: FileDuration,
    hint: SearchHint | None,
    clue_names: Mapping[str, Sequence[str]] | None = None,
    file_path: str | None = None,
) -> Selection:
    """同号各行 (配信 / 通販) 按文件时长等证据挑出这次要的那一部片 (键 ``content_id|service``), 见 ``select_by_evidence``.

    ``clue_names`` 是各行 (键同上) 在镜像里登记的片商 / 厂牌 / 系列名 (日文与英文) 与女优名, 与文件名 / 目录名对得上才算路径线索 (ABF-076 的
    目录「全裸と日常」是 2024 年プレステージ那部的系列名). 条目线索 (variant 年份) 只作旁证."""
    cands = _row_candidates(rows, hint, clue_names, file_path)
    if not any(is_distinct(a, b) for i, a in enumerate(cands) for b in cands[i + 1 :]):
        return Selection()  # 同号只有一部片: 没有可挑的
    return select_by_evidence(cands, file_duration, decisive=bool(hint and hint.decisive))


def rows_of_same_film(rows: Sequence[dict], key: str) -> list[dict]:
    """与 ``key`` 那一行是同一部片的各行 (``_film_groups`` 同一组), 保持原顺序."""
    index = next((i for i, row in enumerate(rows) if _row_key(row) == key), None)
    if index is None:
        return list(rows)
    groups = _film_groups(rows)
    return [row for row, group in zip(rows, groups, strict=True) if group == groups[index]]


def pick_preferred_row(rows: Sequence[dict], content_id: str) -> tuple[dict, dict | None] | None:
    """(fork) 候选行里 content_id 就是 ``content_id`` 的那一行 (同 cid 有配信与通販两行时配信优先), 配信行再配同一部片的通販行; 没有这个 cid 返回 None."""
    wanted = content_id.lower()
    matches = [row for row in rows if str(row.get("content_id") or "").lower() == wanted]
    if not matches:
        return None
    row = next((r for r in matches if r.get("service_code") == "digital"), matches[0])
    mono = None
    if row.get("service_code") == "digital":
        mono = next((r for r in rows if r.get("service_code") == "mono" and _same_film(row, r)), None)
    return row, mono


def _shadows_digital(row: dict, rows: Sequence[dict]) -> bool:
    """(fork) ``row`` 不是配信行, 而候选里有同一部片的配信行."""
    if row.get("service_code") == "digital":
        return False
    return any(other.get("service_code") == "digital" and _same_film(other, row) for other in rows)


def year_matched(rows: Sequence[dict], year: int | None) -> bool:
    """``pick_rows`` 会不会按年份选行: 有发行年份相符 (没有就差一年) 的行."""
    if year is None:
        return False
    years = [_row_year(row) for row in rows]
    return any(y == year for y in years) or any(y is not None and abs(y - year) == 1 for y in years)


_VIDEO_COLS = (
    "content_id, service_code, dvd_id, title_en, title_ja, comment_en, comment_ja, "
    "runtime_mins, release_date, sample_url, maker_id, label_id, series_id, "
    "jacket_full_url, jacket_thumb_url, gallery_full_first, gallery_full_last, "
    "gallery_thumb_first, gallery_thumb_last"
)


class R18Repository:
    borrow_edition_cast = False
    """(fork, Q338) 详情没有女优时是否带上别的版次的; 只有刮削打开, 单独查详情的地方不多查."""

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
        rows = [dict(row) for row in result.mappings().all()]
        if not rows and (padded := padded_dvd_id(number)) != number.upper():
            # (fork) 原样一行都没有才按补零写法查: 有原写法的片不因此多带进别的行
            result = await self.session.execute(stmt, {"number": padded, "cids": []})
            rows = [dict(row) for row in result.mappings().all()]
        return rows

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
        found = [str(row[0]) for row in result.all() if row[0]]
        if not found and (padded := padded_dvd_id(number)) != number.upper():  # (fork) 同上
            result = await self.session.execute(stmt, {"number": padded, "cids": [], "limit": limit})
            found = [str(row[0]) for row in result.all() if row[0]]
        return found

    async def find_edition_rows(
        self, number: str, *, anchor: dict | None = None, anchor_cid: str | None = None
    ) -> list[dict]:
        """同一部片的全部商品行 (见 ``EditionLookup.find_rows``)."""
        from .edition_lookup import EditionLookup  # 延迟导入: edition_lookup 要用本模块的行辅助函数

        return await EditionLookup(self.session).find_rows(number, anchor=anchor, anchor_cid=anchor_cid)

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

    async def list_maker_series(self, number: str) -> list[R18Named]:
        """(fork) 番号所属片商名下的全部系列 (这部片自己没挂系列时按名字去认); 片商为空或镜像没有这个番号时为空.

        只在同一家片商里找: 不同片商常有同名系列. 系列里过半作品是这家片商的才算它的 (联动作品会让别家的系列也出现一两部).
        """
        stmt = text(
            "WITH mine AS (SELECT DISTINCT maker_id FROM derived_video "
            "WHERE (upper(dvd_id) = upper(:number) OR content_id = ANY(:cids)) AND maker_id IS NOT NULL), "
            "found AS (SELECT DISTINCT series_id FROM derived_video "
            "WHERE maker_id IN (SELECT maker_id FROM mine) AND series_id IS NOT NULL) "
            "SELECT s.id, s.name_en, s.name_ja FROM derived_series s JOIN derived_video v ON v.series_id = s.id "
            "WHERE s.id IN (SELECT series_id FROM found) GROUP BY s.id, s.name_en, s.name_ja "
            "HAVING 2 * count(*) FILTER (WHERE v.maker_id IN (SELECT maker_id FROM mine)) > count(*) ORDER BY s.id"
        )
        rows = await self.session.execute(stmt, {"number": number, "cids": content_id_candidates(number)})
        return [R18Named.model_validate(dict(row)) for row in rows.mappings().all()]

    async def main_maker(self, series_id: int) -> int | None:
        """(fork) 系列里过半作品所属的片商; 没有哪家过半时为空."""
        stmt = text("SELECT maker_id, count(*) FROM derived_video WHERE series_id = :series_id GROUP BY maker_id")
        counts = {row[0]: int(row[1]) for row in (await self.session.execute(stmt, {"series_id": series_id})).all()}
        return next((m for m, n in counts.items() if m is not None and 2 * n > sum(counts.values())), None)

    async def list_series_with_maker(self, maker_id: int) -> list[R18Named]:
        """(fork) 收有这家片商作品的全部系列 (含别家的系列里只有它几部的)."""
        stmt = text(
            "SELECT id, name_en, name_ja FROM derived_series "
            "WHERE id IN (SELECT series_id FROM derived_video WHERE maker_id = :maker_id AND series_id IS NOT NULL) ORDER BY id"
        )
        rows = await self.session.execute(stmt, {"maker_id": maker_id})
        return [R18Named.model_validate(dict(row)) for row in rows.mappings().all()]

    async def list_series_works(
        self, series_id: int, limit: int = 2000, *, maker_id: int | None = None
    ) -> list[R18SeriesWork]:
        """系列下的全部行 (配信与通販); 同一部片的多行由调用方按番号合并. (fork) ``maker_id`` 只取这家片商的."""
        only = "" if maker_id is None else "AND maker_id = :maker_id "
        stmt = text(
            "SELECT content_id, service_code, dvd_id, title_ja, title_en, release_date, jacket_thumb_url, jacket_full_url, "
            "gallery_full_first, gallery_full_last, gallery_thumb_first, gallery_thumb_last "
            f"FROM derived_video WHERE series_id = :series_id {only}"
            "ORDER BY release_date ASC NULLS LAST, content_id LIMIT :limit"
        )
        params = {"series_id": series_id, "limit": limit} | ({} if maker_id is None else {"maker_id": maker_id})
        rows = (await self.session.execute(stmt, params)).mappings().all()
        cast = await self._series_actresses([str(row["content_id"]) for row in rows])  # (fork)
        return [R18SeriesWork.model_validate({**row, "actresses": cast.get(row["content_id"], [])}) for row in rows]

    async def _series_actresses(self, content_ids: Sequence[str]) -> dict[str, list[str]]:
        """(fork) 一批 cid 的出演女优名 (日文名优先, 按片里的顺序); 没有女优的 cid 不在结果里."""
        if not content_ids:
            return {}
        stmt = text(
            "SELECT va.content_id, a.name_romaji, a.name_kanji, a.name_kana "
            "FROM derived_video_actress va JOIN derived_actress a ON a.id = va.actress_id "
            "WHERE va.content_id = ANY(:cids) ORDER BY va.content_id, va.ordinality NULLS LAST"
        )
        out: dict[str, list[str]] = {}
        for row in (await self.session.execute(stmt, {"cids": list(content_ids)})).mappings().all():
            name = R18Person.model_validate(dict(row)).best()
            names = out.setdefault(str(row["content_id"]), [])
            if name and name not in names:
                names.append(name)
        return out

    async def work_traits(self, content_ids: Sequence[str], category_ids: Sequence[int]) -> dict[str, R18WorkTraits]:
        """按 content_id 取片长与 ``category_ids`` 里给出的那几个分类 (系列清单判定作品种类用); 镜像里没有的 cid 不在结果里. (fork)"""
        out: dict[str, R18WorkTraits] = {}
        unique = list(dict.fromkeys(content_ids))
        for start in range(0, len(unique), 500):
            chunk = unique[start : start + 500]
            rows = await self.session.execute(
                text("SELECT content_id, runtime_mins FROM derived_video WHERE content_id = ANY(:cids)"),
                {"cids": chunk},
            )
            for content_id, runtime in rows.all():
                known = out.get(content_id)
                # (fork) 同一商品编号几行 (配信 / 通販): 取最长的, 分割配信的单段不当整片片长
                longest = max((runtime or 0), (known.runtime_mins or 0) if known else 0)
                out[content_id] = R18WorkTraits(runtime_mins=longest or None)
            cats = await self.session.execute(
                text(
                    "SELECT content_id, category_id FROM derived_video_category "
                    "WHERE content_id = ANY(:cids) AND category_id = ANY(:cats)"
                ),
                {"cids": chunk, "cats": list(category_ids)},
            )
            for content_id, category_id in cats.all():
                traits = out.get(content_id) or R18WorkTraits()
                out[content_id] = traits.model_copy(
                    update={"category_ids": sorted({*traits.category_ids, category_id})}
                )
        return out

    async def work_products(self, content_ids: Sequence[str], numbers: Sequence[str]) -> list[R18Product]:
        """(fork) 商品编号或番号对得上的全部商品行 (不限系列编号), 带女优; 归到哪部作品由 ``crawlers/series_facts.py`` 定."""
        cids = list(dict.fromkeys(content_ids))
        wanted = list(dict.fromkeys(n.upper() for n in numbers))
        found: dict[tuple[str, str | None], R18Product] = {}
        for start in range(0, max(len(cids), len(wanted)), 500):
            rows = await self.session.execute(
                text(
                    "SELECT content_id, dvd_id, service_code, release_date, runtime_mins FROM derived_video "
                    "WHERE content_id = ANY(:cids) OR upper(dvd_id) = ANY(:numbers)"
                ),
                {"cids": cids[start : start + 500], "numbers": wanted[start : start + 500]},
            )
            for row in rows.mappings().all():
                product = R18Product.model_validate(dict(row))
                found[(product.content_id, product.service_code)] = product
        ids = list(dict.fromkeys(p.content_id for p in found.values()))
        cast: dict[str, list[str]] = {}
        for start in range(0, len(ids), 500):
            cast.update(await self._series_actresses(ids[start : start + 500]))
        return [p.model_copy(update={"actresses": cast.get(p.content_id, [])}) for p in found.values()]

    async def get_detail_by_content_id(
        self, content_id: str, number: str, file_duration: FileDuration | None = None
    ) -> R18VideoDetail | None:
        """按 content_id 精确取库里快照记的那一版, 不走番号 / 年份的选行; 同 cid 有多行 (配信与通販) 时按 ``pick_rows`` 的口径选 (配信优先),
        配信行按同号通販行补实体日与封面; 之后与 ``get_detail`` 一样按片长做版本重选 (特典 / 分割版, 带 ``edition`` 与 ``edition_candidates``,
        重查写进来源库的快照不会比日常刮削少这两项). 镜像里已没有这个 content_id 返回 None, 由调用方退回按番号查."""
        result = await self.session.execute(
            text(
                f"SELECT {_VIDEO_COLS} FROM derived_video WHERE content_id = :cid ORDER BY release_date ASC NULLS LAST, service_code"
            ),
            {"cid": content_id},
        )
        rows = [dict(r) for r in result.mappings().all()]
        if not rows:
            return None
        picked = pick_rows(rows, [content_id])
        assert picked is not None
        row, _ = picked
        mono_row: dict | None = None
        if row.get("service_code") == "digital":
            monos = [r for r in await self.find_video_rows(number) if r.get("service_code") == "mono"]
            mono_row = next((r for r in monos if _same_film(row, r)), None)
        return await self._finish_detail(number, row, mono_row, None, file_duration)

    async def get_detail(
        self,
        number: str,
        year: int | None = None,
        file_duration: FileDuration | None = None,
        hint: SearchHint | None = None,
        file_path: str | None = None,
        preferred_cid: str | None = None,
    ) -> R18VideoDetail | None:
        """同号的详情. ``file_duration`` 给出且选中的主行片长与文件对不上时, 在同一部片的全部商品里按文件片长重选
        (特典版、分割版, 或带店铺前缀而 ``find_video_rows`` 找不到的配信行); 没有结论时保持原来的主行.

        同号有多部不同的片 (片商不同或年份相差一年以上) 且片长都在容差内时, 先按证据挑片 (``same_number.select_by_evidence``:
        片长分得开就选, 条目线索 ``hint`` 只在与片长互相印证时才算数); 挑不出返回 None (这一来源这次不供值), 不再默认取最早发行的那部.

        (fork) ``preferred_cid`` 是库里这部片已核实的 content_id (``SearchQuery.preferred_ids``): 同号候选行里有它就直接选它
        (先于年份线索与片长挑片), 之后照常按片长重选版本; 候选里没有时回落到上面的选法, 只记一条 debug."""
        rows = await self.find_video_rows(number)
        if preferred_cid is not None:
            preferred = pick_preferred_row(rows, preferred_cid)
            if preferred is not None and _shadows_digital(preferred[0], rows):
                # (fork) 钉在通販行上配信的信息进不来 (``preferred_id.is_physical_page`` 只认网址, 这里只有 cid): 照常选行
                logger.debug("preferred row is a physical product, not pinned", number=number, content_id=preferred_cid)
            elif preferred is None:
                logger.debug("preferred content_id not among candidates", number=number, content_id=preferred_cid)
            else:
                heuristic = await self._pick_by_evidence(
                    rows, number, year, file_duration, hint, file_path, report=False
                )
                if heuristic is None or heuristic[0].get("content_id") != preferred[0].get("content_id"):
                    logger.info(
                        "verified content_id overrides the heuristic pick",
                        number=number,
                        content_id=preferred_cid,
                        heuristic=None if heuristic is None else heuristic[0].get("content_id"),
                    )
                return await self._finish_detail(number, preferred[0], preferred[1], year, file_duration)
        picked = await self._pick_by_evidence(rows, number, year, file_duration, hint, file_path, report=True)
        if picked is None:
            return None
        row, mono_row = picked
        return await self._finish_detail(number, row, mono_row, year, file_duration)

    async def _pick_by_evidence(
        self,
        rows: list[dict],
        number: str,
        year: int | None,
        file_duration: FileDuration | None,
        hint: SearchHint | None,
        file_path: str | None,
        *,
        report: bool,
    ) -> tuple[dict, dict | None] | None:
        """同号各行按文件时长 / 路径线索 / 年份挑出主行与通販行; ``report`` 为假时不登记「同号分不清」 (只为比对, 不是这次的选择)."""
        if file_duration is not None:
            clue_names = await self.clue_names(rows) if file_path and several_films(rows) else None
            selection = select_row_film(rows, file_duration, hint, clue_names, file_path)
            if selection.ambiguous:
                if report:
                    logger.warning("same number, several films, undecided", number=number)
                    report_undecided("r18dev", selection.candidates, file_duration)
                return None
            if selection.key is not None:
                rows = rows_of_same_film(rows, selection.key)
        return pick_rows(rows, content_id_candidates(number), year)

    async def _finish_detail(
        self, number: str, row: dict, mono_row: dict | None, year: int | None, file_duration: FileDuration | None
    ) -> R18VideoDetail:
        edition: EditionRef | None = None
        candidates: list[EditionRef] = []
        runtime = row.get("runtime_mins")
        if file_duration is not None and runtime and runtime > 0 and not tight_runtime(runtime, file_duration):
            from .edition_lookup import EditionLookup  # 延迟导入: edition_lookup 要用本模块的行辅助函数

            try:
                # 重选的查询失败 (语句超时、连接断开) 不能连累主流程: savepoint 回滚后会话仍可用, 保持原来的主行.
                async with self.session.begin_nested():
                    row, mono_row, edition, candidates = await EditionLookup(self.session).reselect(
                        number, row, mono_row, file_duration, year
                    )
            # (fork) ↓ 没做成不能静默: 记进任务警告与告警栏, 结果打上「版次没核全」; 做成一次就撤掉告警
            except (SQLAlchemyError, OSError, TimeoutError) as exc:
                logger.warning("edition reselect failed, keeping the first row", number=number, exc_info=True)
                report_read_failure("从 r18 按片长重选版本", number, exc)
                # 原因只写异常类型和番号: 驱动异常文本带整条 SQL
                failures.note(_RESELECT_ALERT, "r18 按片长重选版本没做成", f"{type(exc).__name__} ({number})")
                partial.missed(partial.EDITION)
            else:
                failures.ok(_RESELECT_ALERT)
            # (fork) ↑

        detail = await self._build_detail(row, mono_row, edition, candidates)
        detail = await fill_from_siblings(self, number, row, detail)  # (fork) 主记录空的导演 / 系列 / 厂牌
        if self.borrow_edition_cast and not detail.actresses:  # (fork, Q338)
            await self._add_edition_cast(number, detail)
        return detail

    async def _add_edition_cast(self, number: str, detail: R18VideoDetail) -> None:
        """(fork, Q338) 带上同一作品别的版次的女优 (``edition_cast.py``). 这步没做成不连累本体: 记任务警告, 结果打上
        「版次没核全」, 下次重新请求."""
        from .edition_cast import find_edition_cast  # 延迟导入: edition_cast 要用本模块的查询列

        try:
            async with self.session.begin_nested():
                found = await find_edition_cast(self, number, detail.video.content_id)
        except (SQLAlchemyError, OSError, TimeoutError) as exc:
            logger.warning("edition cast lookup failed", number=number, exc_info=True)
            report_read_failure("从 r18 取别的版次的出演者", number, exc)
            partial.missed(partial.EDITION)
        else:
            if found is not None:
                detail.edition_cast_cid, detail.edition_cast = found

    async def _build_detail(
        self, row: dict, mono_row: dict | None, edition: EditionRef | None, candidates: list[EditionRef]
    ) -> R18VideoDetail:
        video = R18Video.model_validate(row)
        cid = video.content_id

        maker = await self._get_named("derived_maker", row.get("maker_id"))
        label = await self._get_named("derived_label", row.get("label_id"))
        # (fork) 配信行没挂系列而通販行挂了的, 取通販行的 (``mono_row`` 已核对是同一部片)
        series = await self._get_named("derived_series", row.get("series_id") or (mono_row or {}).get("series_id"))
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

    async def clue_names(self, rows: Sequence[dict]) -> dict[str, list[str]]:
        """各行 (键 ``content_id|service``) 在镜像里登记的片商 / 厂牌 / 系列名 (日文与英文) 和女优名 (汉字 / 假名 / 罗马字), 给路径线索比对用.
        只在同号有不同的片时查 (每行几次小查询)."""
        out: dict[str, list[str]] = {}
        named: dict[tuple[str, int], R18Named | None] = {}
        for row in rows:
            names: list[str] = []
            for table, column in (
                ("derived_maker", "maker_id"),
                ("derived_label", "label_id"),
                ("derived_series", "series_id"),
            ):
                entity_id = row.get(column)
                if entity_id is None:
                    continue
                if (table, entity_id) not in named:
                    named[(table, entity_id)] = await self._get_named(table, entity_id)
                entity = named[(table, entity_id)]
                if entity is not None:
                    names.extend(n for n in (entity.name_ja, entity.name_en) if n)
            content_id = row.get("content_id")
            if content_id:
                for person in await self._actresses(str(content_id)):
                    names.extend(n for n in (person.name_kanji, person.name_kana, person.name_romaji) if n)
            out[_row_key(row)] = names
        return out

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
        stmt = text("SELECT url FROM source_dmm_trailer WHERE content_id = :cid ORDER BY url")
        rows = (await self.session.execute(stmt, {"cid": content_id})).all()
        # (fork) 一部片可能有几档: 取最高的 (看不出档位的排在后面)
        return next(iter(best_first(row[0] for row in rows if row[0])), None)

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
