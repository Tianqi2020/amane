"""(fork) 弃置片的 ``.data`` 包 (见 ``library/discard_pack.py``) 的材料组装, 以及给存量弃置片补写的任务.

弃置时 (``DiscardHandler``) 与补写任务共用 ``build_pack_material``: 字段与来源、演员与别名、分类、弃置原因与评价与时间、项目版本、
项目生成的 NFO、封面和海报. ``DISCARD_DATA_PACK`` 只经 ``POST /metadata/discard/data-pack/backfill`` 由用户提交, 提交时该类型进
``worker.held_types``, 用户在任务页放行才跑. 只补记录里没有 ``.data`` 而压缩包还在原位置的; 已有的不动; 不联网, 不动视频与 rar.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog
from pydantic import ValidationError

from ..build_info import code_version
from ..db.discard import DiscardedArchive, DiscardRecord
from ..db.models import Metadata, MetadataSortField, SortOrder
from ..library.discard_pack import PackImage, build_payload, data_path_for, image_entry_name, write_data_pack
from ..media.nfo import render_nfo_text
from ..version import get_version
from .models import DiscardDataPackItem, DiscardDataPackPayload, DiscardDataPackResult
from .protocol import TaskHandler, TaskResult

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime

    from ..config import HotSettings
    from ..db.repository import Repository
    from ..media.resource_store import ResourceStore

logger = structlog.get_logger()

__all__ = ["DiscardDataPackHandler", "PackMaterial", "build_pack_material", "project_version"]

_PAGE = 500
DISCARD_DATA_PACK_ITEM_LIMIT = 500


def project_version() -> str:
    """项目版本 (包版本); 没装成包时退回构建标识."""
    try:
        return get_version()
    except PackageNotFoundError:
        return code_version()


@dataclass(frozen=True, slots=True)
class PackMaterial:
    """写一个 ``.data`` 包要用的内容 (同一部片的各个 rar 旁包内容相同)."""

    payload: dict[str, Any]
    nfo_text: str
    images: list[PackImage]


async def pack_images(store: ResourceStore | None, metadata: Metadata) -> list[PackImage]:
    """封面与海报各取库里第一张本机还在的 (有超分成品用成品); 没有资源库或文件不在就不放."""
    if store is None:
        return []
    images: list[PackImage] = []
    for base, refs in (("cover", metadata.thumb_urls), ("poster", metadata.poster_urls)):
        for ref in refs or []:
            row = await store.row_for_ref(ref)
            if row is None:
                continue
            source = store.served(row)[0]
            if await asyncio.to_thread(source.is_file):
                images.append(PackImage(image_entry_name(base, source), source))
                break
    return images


async def build_pack_material(
    repo: Repository,
    hot: HotSettings,
    store: ResourceStore | None,
    metadata: Metadata,
    *,
    reasons: Sequence[str],
    comment: str,
    discarded_at: datetime,
) -> PackMaterial:
    names = list(metadata.actors or [])
    found = await repo.get_actors_by_names(names)
    alias_map = await repo.get_actor_aliases_map([a.id for a in found if a.id is not None])
    by_name = {a.name: alias_map.get(a.id, []) for a in found if a.id is not None}
    payload = build_payload(
        metadata,
        actors=[(name, by_name.get(name, [])) for name in names],
        reasons=reasons,
        comment=comment,
        discarded_at=discarded_at,
        project_version=project_version(),
        project_build=code_version(),
    )
    genders = await repo.get_film_actor_genders(metadata)
    nfo_text = render_nfo_text(metadata, hot.nfo, actor_genders=genders)
    return PackMaterial(payload, nfo_text, await pack_images(store, metadata))


class DiscardDataPackHandler(TaskHandler[DiscardDataPackPayload, DiscardDataPackResult]):
    def __init__(self, repo: Repository, hot: HotSettings, *, resource_store: ResourceStore | None = None) -> None:
        super().__init__(payload_t=DiscardDataPackPayload, result_t=DiscardDataPackResult)
        self._repo = repo
        self._hot = hot
        self._store = resource_store

    async def handle(self, payload: DiscardDataPackPayload) -> TaskResult[DiscardDataPackResult]:
        del payload
        result = DiscardDataPackResult()
        # 先一次取全部弃置片再逐个处理: 运行中别的任务改了更新时间也不会让分页漏掉或重复.
        films: list[Metadata] = []
        while True:
            page, _total = await self._repo.list_metadata(
                discarded=True,
                offset=len(films),
                limit=_PAGE,
                sort_by=MetadataSortField.CREATED_AT,
                order=SortOrder.ASC,
            )
            films.extend(page)
            if len(page) < _PAGE:
                break
        total = len(films)
        for index, film in enumerate(films):
            await self.report_progress(index, total, film.number)
            await self._one(film, result)
        await self.report_progress(total, total, "")
        logger.info(
            "discard data packs backfilled",
            written=result.written,
            already=result.already,
            skipped=result.skipped,
            failed=result.failed,
        )
        return TaskResult(True, result=result)

    @staticmethod
    def _note(result: DiscardDataPackResult, film: Metadata, archive: str, reason: str) -> None:
        assert film.id is not None
        if len(result.items) < DISCARD_DATA_PACK_ITEM_LIMIT:
            result.items.append(
                DiscardDataPackItem(metadata_id=film.id, number=film.number, archive=archive, reason=reason)
            )
        else:
            result.truncated = True

    async def _one(self, film: Metadata, result: DiscardDataPackResult) -> None:
        assert film.id is not None
        try:
            record = DiscardRecord.model_validate(film.discard or {})
        except ValidationError:
            result.failed += 1
            self._note(result, film, "", "弃置记录已损坏")
            return
        todo: list[DiscardedArchive] = []
        for archive in record.archives:
            if archive.data_path:
                result.already += 1
            else:
                todo.append(archive)
        if not todo or film.discarded_at is None:
            return
        material = await build_pack_material(
            self._repo,
            self._hot,
            self._store,
            film,
            reasons=record.reasons,
            comment=record.comment,
            discarded_at=film.discarded_at,
        )
        changed = False
        for archive in todo:
            rar = Path(archive.archive_path)
            target = data_path_for(rar)
            try:
                if not await asyncio.to_thread(rar.is_file):
                    result.skipped += 1
                    self._note(result, film, archive.archive_path, "压缩包不在原位置 (或所在位置连不上), 没有补写")
                    continue
                if await asyncio.to_thread(target.exists):
                    result.skipped += 1
                    self._note(result, film, archive.archive_path, ".data 的位置已被别的文件占着, 没有覆盖")
                    continue
                await asyncio.to_thread(write_data_pack, target, material.payload, material.nfo_text, material.images)
            except OSError as exc:
                result.failed += 1
                self._note(result, film, archive.archive_path, f"写入失败: {exc}")
                continue
            archive.data_path = str(target)
            result.written += 1
            changed = True
        if changed:
            await self._repo.set_discard_record(film.id, record)
