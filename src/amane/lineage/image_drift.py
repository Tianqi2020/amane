"""(fork) 图片现值是否还跟得上当前规则: 库里正在用的海报 / 封面 / 预告片 / 剧照, 已不在按当前规则与快照算出的候选里.

离线重算 (``lineage/recompute.py::compare``) 与离线采用 (``handlers/scrape.py``) 共用这一个判据: 重算据此把图片字段算进差异,
采用据此排一次「只重做图片」的刮削 (先用缓存, 联网只为下载图片). 只看现值在不在候选里, 不看排第几: 物化按能否下载与清晰度在候选里再挑,
现值不排第一不一定是错.

物化还会用上候选之外的图 (封面不规范时借剧照首张当海报、按图床规律探测的 DVD 封面、候选都下不到时兜底站补的封面 / 剧照),
离线算不出来. 只有图床根地址、没有路径的网址 (``aggregate/media_urls.is_bare_host``) 指不到任何文件, 库里任一图片字段含它 (不限正在用的那张)
都算差异. 所以联网物化成功后在第二层记下这次物化的输入 (聚合给的候选地址) 与写进库的结果 (表 ``image_materializations``,
只追加, 键 ``(number, variant)``, 第一次用到时建表): 候选与库里的图都还和记录一样时, 重做只会挑出同样的图, 不算差异.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection, Iterable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from ..aggregate.media_urls import is_bare_host
from ..enums import MetadataField
from ..media.cover_orient import HD_COMPARE_VERSION, is_dmm_digital, is_dmm_dvd, is_dmm_normal, is_hd_host
from ..media.duga_cover import COMPARE_NOTES, COMPARE_VERSION, RULE_SENSITIVE_RESULTS, USED_NOTE, cover_identity
from . import append_only as ao

if TYPE_CHECKING:
    import aiosqlite

    from ..aggregate.models import AggregatedMetadata
    from ..db.models import Metadata
    from .store import LineageStore

LIST_FIELDS: tuple[MetadataField, ...] = (
    MetadataField.THUMB_URLS,
    MetadataField.POSTER_URLS,
    MetadataField.TRAILER_URLS,
)
"""现值是列表第一项的字段 (封面 / 海报 / 预告片)."""

MATERIALIZED = "image_materializations"
MATERIALIZED_COLUMNS = (
    "metadata_id INTEGER, number TEXT NOT NULL, variant TEXT NOT NULL DEFAULT '', task_id INTEGER, "
    "inputs_digest TEXT NOT NULL, outputs_digest TEXT NOT NULL"
)
MATERIALIZED_INDEXES = (f"CREATE INDEX IF NOT EXISTS ix_{MATERIALIZED}_number ON {MATERIALIZED}(number, variant)",)

COVER_CHECKS = "duga_cover_checks"
COVER_CHECK_COLUMNS = (
    "metadata_id INTEGER, number TEXT NOT NULL, variant TEXT NOT NULL DEFAULT '', task_id INTEGER, "
    "covers_digest TEXT NOT NULL"
)
COVER_CHECK_INDEXES = (f"CREATE INDEX IF NOT EXISTS ix_{COVER_CHECKS}_number ON {COVER_CHECKS}(number, variant)",)

HD_CHECKS = "hd_cover_checks"
HD_CHECK_COLUMNS = (
    "metadata_id INTEGER, number TEXT NOT NULL, variant TEXT NOT NULL DEFAULT '', task_id INTEGER, "
    "hd_digest TEXT NOT NULL"
)
HD_CHECK_INDEXES = (f"CREATE INDEX IF NOT EXISTS ix_{HD_CHECKS}_number ON {HD_CHECKS}(number, variant)",)


@dataclass(frozen=True)
class Materialized:
    """最近一次联网物化: 输入是聚合给的候选地址 (``inputs_digest``), 结果是写进库的图片字段 (``outputs_digest``)."""

    inputs: str
    outputs: str
    covers: str | None = None
    """最近一次拿 DUGA 封面比对时的输入 (``covers_digest``); 没比过为 ``None``."""
    covers_rule_sensitive: bool = False
    """现行封面的比对结论里有随比对规则可能改变的 (``duga_cover.RULE_SENSITIVE_RESULTS``)."""
    hd: str | None = None
    """最近一次做过高清大图取舍时的输入 (``hd_digest``); 没做过为 ``None``."""


def _remote(url: str) -> bool:
    """来源站地址; 本地资源 (裁切出的海报、手动导入的图) 不是哪个站给的, 不拿来比."""
    return url.startswith(("http://", "https://"))


def _first_remote(urls: Iterable[str]) -> str | None:
    first = next(iter(urls), None)
    return first if first is not None and _remote(first) else None


def _first_group(urls: dict[str, list[str]]) -> list[str]:
    """剧照首组 (显示与 NFO 用的那组) 的来源站地址; 空组跳过."""
    for items in urls.values():
        if remote := [url for url in items if _remote(url)]:
            return remote
    return []


def _digest(value: Any) -> str:
    """保序的摘要: 候选的先后与剧照分组的先后都影响物化挑哪张."""
    return hashlib.sha256(json.dumps(value, ensure_ascii=False).encode("utf-8")).hexdigest()


def inputs_digest(candidate: AggregatedMetadata) -> str:
    """物化的输入: 聚合给的封面 / 海报 / 预告片 / 剧照候选与降级站海报 (``poster_fallback``), 物化前算 (探测封面之前)."""
    value: list[Any] = [
        list(candidate.thumb_urls or []),
        list(candidate.poster_urls or []),
        list(candidate.trailer_urls or []),
        [[site, list(urls)] for site, urls in (candidate.extrafanart_urls or {}).items()],
        list(candidate.poster_fallback),
    ]
    if candidate.stills_other_edition:  # 版次不同的剧照组要让位: 以前的记录没有这一项, 照现行候选重新核对一次
        value.append(list(candidate.stills_other_edition))
        value.append(list(candidate.stills_redrawn))
    return _digest(value)


def covers_digest(candidate: AggregatedMetadata) -> str:
    """拿 DUGA / 版次官网封面与挑出的封面比对时的输入: 比对规则版本、封面候选与这两类封面 (及官网海报).
    与别的图片候选分开算, 它们变了不必重比. 没有版次官网封面时与只有 DUGA 时的值相同."""
    return _covers_digest(candidate, COMPARE_VERSION)


def _covers_digest(candidate: AggregatedMetadata, version: int | None) -> str:
    """``version`` 是比对规则版本; ``None`` 是还没有版本号时记下的写法."""
    value: list[Any] = [list(candidate.thumb_urls or []), list(candidate.duga_covers)]
    if version is not None:
        value.insert(0, version)
    if candidate.edition_covers:
        value.append([[url, candidate.edition_posters.get(url)] for url in candidate.edition_covers])
    return _digest(value)


def _made_under_older_rules(digest: str, candidate: AggregatedMetadata) -> bool:
    """``digest`` 是同样的输入在旧版比对规则下记的."""
    older: list[int | None] = [None, *range(2, COMPARE_VERSION)]
    return any(digest == _covers_digest(candidate, version) for version in older)


def hd_digest(candidate: AggregatedMetadata) -> str:
    """高清大图取舍的输入: 比对规则版本, 封面候选里高清图床与 DMM DVD 商品图的地址."""
    urls = {url for url in candidate.thumb_urls or [] if is_hd_host(url) or is_dmm_dvd(url)}
    return _digest([HD_COMPARE_VERSION, sorted(urls)])


def outputs_digest(meta: Metadata) -> str:
    """库里的图片字段."""
    return _digest(
        [
            list(meta.thumb_urls or []),
            list(meta.poster_urls or []),
            list(meta.trailer_urls or []),
            [[site, list(urls)] for site, urls in (meta.extrafanart_urls or {}).items()],
        ]
    )


async def _has_table(conn: aiosqlite.Connection, table: str) -> bool:
    async with conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)) as cur:
        return await cur.fetchone() is not None


async def record_materialized(
    store: LineageStore,
    meta: Metadata,
    inputs: str,
    *,
    task_id: int | None,
    covers: str | None = None,
    hd: str | None = None,
) -> None:
    """联网物化写库之后记一行; ``meta`` 是写库后的库值. ``covers`` 是这次比对过的 DUGA 封面 (``covers_digest``), 没比或没下到为 ``None``;
    ``hd`` 同理是高清大图取舍 (``hd_digest``)."""
    conn = await store.connection()
    await ao.ensure_table(conn, MATERIALIZED, MATERIALIZED_COLUMNS, indexes=MATERIALIZED_INDEXES)
    await ao.append_rows(
        conn,
        MATERIALIZED,
        [
            {
                "metadata_id": meta.id,
                "number": meta.number,
                "variant": meta.variant or "",
                "task_id": task_id,
                "inputs_digest": inputs,
                "outputs_digest": outputs_digest(meta),
            }
        ],
        key_columns=("number", "variant"),
        source="scrape",
    )
    if covers is not None:
        await _record_covers(conn, meta, covers, task_id)
    if hd is not None:
        await ao.ensure_table(conn, HD_CHECKS, HD_CHECK_COLUMNS, indexes=HD_CHECK_INDEXES)
        await ao.append_rows(
            conn,
            HD_CHECKS,
            [
                {
                    "metadata_id": meta.id,
                    "number": meta.number,
                    "variant": meta.variant or "",
                    "task_id": task_id,
                    "hd_digest": hd,
                }
            ],
            key_columns=("number", "variant"),
            source="scrape",
        )


async def _record_covers(conn: aiosqlite.Connection, meta: Metadata, covers: str, task_id: int | None) -> None:
    await ao.ensure_table(conn, COVER_CHECKS, COVER_CHECK_COLUMNS, indexes=COVER_CHECK_INDEXES)
    await ao.append_rows(
        conn,
        COVER_CHECKS,
        [
            {
                "metadata_id": meta.id,
                "number": meta.number,
                "variant": meta.variant or "",
                "task_id": task_id,
                "covers_digest": covers,
            }
        ],
        key_columns=("number", "variant"),
        source="scrape",
    )


async def _rule_sensitive(conn: aiosqlite.Connection, number: str, variant: str) -> bool:
    """现行封面的取值记录里, 比对结论有没有随规则可能改变的.

    只在有比对记录时用: 比对留痕随这些行的 ``steps`` 保存, 行里一条比对留痕都没有 (改写时没带过来) 就当可能受影响."""
    from .store import VALUES  # 延迟导入: store 经 recompute 反过来依赖本模块

    if not await _has_table(conn, VALUES):
        return True
    async with conn.execute(
        f"SELECT steps FROM {VALUES} WHERE superseded_by IS NULL AND number = ? AND variant = ? AND field = 'thumb_urls'",
        (number, variant),
    ) as cursor:
        steps = [str(row[0] or "") for row in await cursor.fetchall()]
    if not any(prefix in text for text in steps for prefix in COMPARE_NOTES):
        return True
    return any(
        prefix.rstrip(":") + result in text
        for text in steps
        for prefix in COMPARE_NOTES
        for result in RULE_SENSITIVE_RESULTS
    )


async def duga_was_compared(store: LineageStore | None, metadata_id: int | None, url: str) -> bool:
    """(fork, Q550) 这张 DUGA 主选是否和原封面比对过、换上来的: 第二层这部片的封面取值记录里有没有带 ``duga_cover:used`` 的一行 (含旧行).

    比对只在换上那一次做, 之后的重刮 (按部分重取图片、离线采用) 不再比也不再留这个记号, 所以要看记录, 不能只看这一次."""
    if store is None or metadata_id is None:
        return False
    conn = await store.connection()
    if not await _has_table(conn, "field_values"):
        return False
    async with conn.execute(
        "SELECT 1 FROM field_values WHERE metadata_id = ? AND field = ? AND value = ? AND steps LIKE ? LIMIT 1",
        (metadata_id, str(MetadataField.THUMB_URLS), json.dumps(url, ensure_ascii=False), f"%{USED_NOTE}%"),
    ) as cursor:
        return await cursor.fetchone() is not None


async def last_materialized(store: LineageStore | None, number: str, variant: str) -> Materialized | None:
    """这部片最近一次联网物化的记录; 没启用第二层、没建表 (只读打开时不建)、没有记录都是 ``None``."""
    if store is None:
        return None
    conn = await store.connection()
    key = {"number": number, "variant": variant}
    if not await _has_table(conn, MATERIALIZED):
        return None
    rows = await ao.current_rows(conn, MATERIALIZED, key)
    if not rows:
        return None
    row = rows[-1]
    checks = await ao.current_rows(conn, COVER_CHECKS, key) if await _has_table(conn, COVER_CHECKS) else []
    hd_rows = await ao.current_rows(conn, HD_CHECKS, key) if await _has_table(conn, HD_CHECKS) else []
    return Materialized(
        inputs=str(row["inputs_digest"]),
        outputs=str(row["outputs_digest"]),
        covers=str(checks[-1]["covers_digest"]) if checks else None,
        covers_rule_sensitive=bool(checks) and await _rule_sensitive(conn, number, variant),
        hd=str(hd_rows[-1]["hd_digest"]) if hd_rows else None,
    )


def _only_trailers_changed(materialized: Materialized, stored: Metadata, candidate: AggregatedMetadata) -> bool:
    """(fork) 把预告片候选换回上次物化时可能的样子 (没有, 或就是库里这些) 后, 输入与记录一致."""
    return any(
        inputs_digest(replace(candidate, trailer_urls=before)) == materialized.inputs
        for before in ([], list(stored.trailer_urls or []))
    )


def image_drift(
    stored: Metadata,
    candidate: AggregatedMetadata,
    locked: Collection[str] = (),
    *,
    materialized: Materialized | None = None,
    settled_hd: Collection[str] = (),
) -> dict[str, dict[str, Any]]:
    """图片字段 -> ``{stored, candidate}``: 库里的现值已不在当前候选里的字段.

    封面 / 海报 / 预告片看列表第一项 (正在用的那张), 现值是本地资源 (海报由封面裁切等) 时不比; 剧照看首组 (正在用的那组)
    的第一张在不在候选首组里. 候选为空的不算 (离线算不出候选, 不等于现值不对); 锁着的字段 (``locked``, 用户选定过的图) 不动.
    ``materialized`` (``last_materialized``) 的输入与结果都和这次的候选、库值相同时整个不算: 上次就是按这些候选物化出的这些图.
    有 DUGA / 版次官网封面 (``duga_covers`` / ``edition_covers``) 而还没拿它们与现在的封面候选比过 (``Materialized.covers``) 时封面算差异:
    能不能换上要下载比对才知道. 结论与比对规则无关的旧记录 (没换上是因为不够大、取不到) 只是规则版本变了不算没比过.
    高清图床的候选 (现用是配信版时连同 DMM DVD 商品图) 没做过取舍 (``Materialized.hd``) 时同理; ``settled_hd``
    (``cover_orient.settled_hd_covers``: 缓存里就能断定不会换的) 不算. 只因为它而没短路、物化记录的输入输出又都对得上时只报封面.
    正在用的就是 DUGA 图、又没有版次官网封面时只在留有比对记录、且记录对不上时算 (重比可能换回原封面);
    没比对过的维持现状.
    例外是只有图床根地址的网址: 图片字段里任一项是它就算 (备用的也算, 候选为空也算, ``candidate`` 为 ``None``); 锁着的仍不动.
    """
    thumbs = str(MetadataField.THUMB_URLS)
    current_cover = _first_remote(stored.thumb_urls or [])
    extra_covers = [*candidate.edition_covers, *candidate.duga_covers]
    on_extra = current_cover in extra_covers
    compared = materialized.covers if materialized is not None else None
    untried = bool(
        extra_covers
        and candidate.thumb_urls
        and thumbs not in locked
        and current_cover is not None
        and (compared is not None or not on_extra or candidate.edition_covers)
        and compared != covers_digest(candidate)
        and not (
            compared is not None
            and materialized is not None
            and not materialized.covers_rule_sensitive
            and _made_under_older_rules(compared, candidate)
        )
    )
    # (fork, Q550) 现用的就是最优先的版次官网 / DUGA 封面, 而且上次就是按这些候选物化出它并留用的: 不比也不记新的比对
    # 记录, 再算差异只会反复重做同一件事. 比对规则升版仍照常重比; 出现更优先的官网封面时现用的不再排第一, 也照常比.
    if (
        untried
        and materialized is not None
        and current_cover == extra_covers[0]
        and materialized.inputs == inputs_digest(candidate)
        and materialized.outputs == outputs_digest(stored)
        and not (compared is not None and _made_under_older_rules(compared, candidate))
    ):
        untried = False
    # 高清大图 (``cover_orient.hd_first``) 还没拿现在的候选取舍过: 能不能换上要下载比对才知道
    hd_covers: list[str] = []
    if current_cover is not None:
        has_normal = any(map(is_dmm_normal, candidate.thumb_urls or []))
        digital = is_dmm_digital(current_cover)
        hd_covers = [
            u
            for u in candidate.thumb_urls or []
            if u != current_cover
            and u not in settled_hd
            and ((has_normal and is_hd_host(u)) or (digital and is_dmm_dvd(u)))
        ]
    hd_untried = bool(
        hd_covers and thumbs not in locked and (materialized is None or materialized.hd != hd_digest(candidate))
    )
    untouched = materialized is not None and materialized.outputs == outputs_digest(stored)
    matched = untouched and materialized is not None and materialized.inputs == inputs_digest(candidate)
    # (fork) 只有预告片候选变了 (重新解析补上 / 换了地址): 封面、海报、剧照的候选和上次物化时一样, 现有的图就是按它们挑出的
    # (含候选之外补来的、前面几组下不到才轮到的), 按「现值在不在候选里」比会把它们误报成过时.
    trailers_only = (
        untouched
        and not matched
        and materialized is not None
        and _only_trailers_changed(materialized, stored, candidate)
    )
    if trailers_only and not untried and not hd_untried:
        locked = {*locked, thumbs, str(MetadataField.POSTER_URLS), str(MetadataField.EXTRAFANART)}
    if matched and not untried and not hd_untried:
        return {}
    out: dict[str, dict[str, Any]] = {}
    if untried:
        against = cover_identity(candidate.thumb_urls) if on_extra else extra_covers[0]
        out[thumbs] = {"stored": current_cover, "candidate": against}
    elif hd_untried:
        out[thumbs] = {"stored": current_cover, "candidate": hd_covers[0]}
    if matched and hd_untried:  # 上次就是按这些候选物化出的: 别的图不会变
        return out
    for field in LIST_FIELDS:
        name = str(field)
        if name in locked or name in out:
            continue
        current = _first_remote(getattr(stored, name) or [])
        options: list[str] = list(getattr(candidate, name) or [])
        if current is None or not options:
            continue
        if name == str(MetadataField.POSTER_URLS) and current in candidate.edition_posters.values():
            continue
        if current in options or (name == thumbs and current in extra_covers):
            continue
        out[name] = {"stored": current, "candidate": options[0]}
    if str(MetadataField.EXTRAFANART) not in locked:
        current_stills = _first_group(stored.extrafanart_urls or {})
        option_stills = _first_group(candidate.extrafanart_urls or {})
        if current_stills and option_stills and current_stills[0] not in option_stills:
            out["extrafanart_urls"] = {"stored": current_stills[0], "candidate": option_stills[0]}
    # 只有图床根地址的网址: 备用的也不能留, 有没有候选都一样
    for field in LIST_FIELDS:
        name = str(field)
        if name in locked or name in out:
            continue
        if bad := next((url for url in getattr(stored, name) or [] if is_bare_host(url)), None):
            options = list(getattr(candidate, name) or [])
            out[name] = {"stored": bad, "candidate": options[0] if options else None}
    if str(MetadataField.EXTRAFANART) not in locked and "extrafanart_urls" not in out:
        groups = (stored.extrafanart_urls or {}).values()
        if bad := next((url for group in groups for url in group if is_bare_host(url)), None):
            option_stills = _first_group(candidate.extrafanart_urls or {})
            out["extrafanart_urls"] = {"stored": bad, "candidate": option_stills[0] if option_stills else None}
    return out
