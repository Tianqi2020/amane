"""(fork) 存量按本机镜像库补项 (不联网): 查询改了而第一层存的是旧查询的结果, 重新解析那一行补不出来.

只做两件事, 都追加新快照 (旧行按取代链留着), 之后由离线重算比对采用:

- 现有 r18dev 快照里导演 / 系列 / 厂牌为空的, 按快照记的 content_id 重查, 只填空着的项 (取值规则见 ``crawlers/r18dev/sibling_fill``);
  判成另一部片 / 身份待审 (``_identity``) 的快照不动.
- 没有 r18dev 快照、且镜像里只能靠补到 6 位的品番找到的片 (旧查询看不见), 查一次补上快照. 同号有多个条目的不补 (分不清是哪一部).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import structlog

from ..aggregate.engine import _normalize_source_text
from ..aggregate.models import SiteObservation
from ..crawlers.r18dev import (
    R18Repository,
    R18Unavailable,
    content_id_candidates,
    report_read_failure,
    to_metadata,
)
from ..enums import Language

if TYPE_CHECKING:
    from ..crawlers.r18dev import R18Database
    from ..crawlers.r18dev.models import R18VideoDetail
    from ..db.repository import Repository
    from ..sources.store import SourcesStore

logger = structlog.get_logger()

_FIELDS = ("directors", "series", "series_id", "publisher", "label_id")
_LANGUAGES = {"r18dev:jp": Language.JP, "r18dev:zh_cn": Language.ZH_CN, "r18dev:en": Language.EN, "r18dev": None}


def _payload(detail: R18VideoDetail, number: str, language: Language | None) -> dict[str, Any]:
    return _normalize_source_text(to_metadata(detail, number, language), "r18dev").source_dump()


def _merge(current: Mapping[str, Any], new: Mapping[str, Any]) -> dict[str, Any] | None:
    merged = {**new, **{k: v for k, v in current.items() if k.startswith("_")}}
    return None if merged == dict(current) else merged


async def _filled(
    mirror: R18Repository, number: str, stored: Mapping[str, Mapping[str, Any]]
) -> dict[str, dict[str, Any]]:
    """现有快照里能补出东西的那些: ``{站键: 补好的内容}``."""
    out: dict[str, dict[str, Any]] = {}
    details: dict[str, R18VideoDetail | None] = {}
    for key, snapshot in stored.items():
        content_id = snapshot.get("external_id")
        if not content_id or key not in _LANGUAGES or "_identity" in snapshot:
            continue
        if all(snapshot.get(name) for name in ("directors", "series", "publisher")):
            continue
        if content_id not in details:
            details[content_id] = await mirror.get_detail_by_content_id(str(content_id), number)
        if (detail := details[content_id]) is None:
            continue
        fresh = _payload(detail, number, _LANGUAGES[key])
        added = {name: fresh[name] for name in _FIELDS if fresh.get(name) and not snapshot.get(name)}
        if added:
            out[key] = {**{k: v for k, v in snapshot.items() if not k.startswith("_")}, **added}
    return out


async def _newly_found(mirror: R18Repository, number: str) -> dict[str, dict[str, Any]]:
    """旧查询 (品番原样、content_id 零填充变体) 一行都看不见、现在找得到的片."""
    rows = await mirror.find_video_rows(number)
    cids = set(content_id_candidates(number))
    if not rows or any(
        str(r.get("dvd_id") or "").upper() == number.upper() or r.get("content_id") in cids for r in rows
    ):
        return {}
    if (detail := await mirror.get_detail(number)) is None:
        return {}
    return {key: _payload(detail, number, _LANGUAGES[key]) for key in ("r18dev:jp", "r18dev:zh_cn")}


async def fill_from_mirror(
    repo: Repository,
    sources: SourcesStore,
    r18: R18Database,
    metadata_ids: Sequence[int],
    *,
    task_id: int | None = None,
    progress: Callable[[int, int], Awaitable[None]] | None = None,
) -> int:
    """返回写了新快照的影片数; 单部查询失败记任务警告, 库连不上抛 ``R18Unavailable``."""
    changed = 0
    for index, metadata_id in enumerate(metadata_ids):
        if progress is not None and index % 200 == 0:
            await progress(index, len(metadata_ids))
        meta = await repo.get_metadata(metadata_id)
        if meta is None:
            continue
        single = len(await repo.list_metadata_by_number(meta.number)) < 2
        current = await sources.current_movie_raw(metadata_id, meta.number, by_number=single)
        raw = meta.raw or {}
        stored: dict[str, Mapping[str, Any]] = {}
        for key in {*raw, *current}:
            if key.split(":", 1)[0] != "r18dev":
                continue
            marks = {k: v for k, v in (raw.get(key) or {}).items() if k.startswith("_")}
            stored[key] = {**(current.get(key) or raw[key]), **marks}
        try:
            async with r18.session() as session:
                mirror = R18Repository(session)
                if stored:
                    payloads = await _filled(mirror, meta.number, stored)
                else:
                    payloads = await _newly_found(mirror, meta.number) if single else {}
        except Exception as exc:
            logger.warning("mirror fill query failed", metadata_id=metadata_id, exc_info=True)
            error = report_read_failure("按 r18 镜像库补项", meta.number, exc)
            if isinstance(error, R18Unavailable):  # 连不上: 任务失败, 不能「成功但什么都没补」
                raise error from exc
            continue
        if not payloads:
            continue
        now = datetime.now(UTC)
        await sources.record_observations(
            subject_kind="movie",
            subject_key=meta.number,
            observations=[
                SiteObservation(key=key, payload=payload, detail_url=payload.get("source_url"), fetched_at=now)
                for key, payload in payloads.items()
            ],
            metadata_id=metadata_id,
            task_id=task_id,
            source="mirror_fill",
            note="离线按本机镜像库补项",
        )
        await repo.replace_raw_snapshots({metadata_id: payloads}, _merge)
        changed += 1
    logger.info("mirror fill done", checked=len(metadata_ids), changed=changed)
    return changed
