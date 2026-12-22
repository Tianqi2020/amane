"""(fork) 弃置片的 ``.data`` 包 (见 ``library/discard_pack.py``) 的材料组装, 以及给存量弃置片补写的任务.

弃置时 (``DiscardHandler``) 与补写任务共用 ``build_pack_material``: 字段与来源、演员与别名、分类、弃置原因与评价与时间、项目版本、
项目生成的 NFO、封面和海报. ``DISCARD_DATA_PACK`` 只经 ``POST /metadata/discard/data-pack/backfill`` 由用户提交, 提交时该类型进
``worker.held_types``, 用户在任务页放行才跑. 只补记录里没有 ``.data`` 而压缩包还在原位置的; 已有的不动; 不联网, 不动视频与 rar.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import UTC
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog
from pydantic import ValidationError

from ..build_info import code_version
from ..config.manager import DiscardPackKind
from ..db.discard import DiscardedArchive, DiscardRecord, PackFile
from ..db.holds import ProcessingHeld
from ..db.models import Metadata, MetadataSortField, SortOrder
from ..library.discard_pack import (
    METADATA_NAME,
    PackImage,
    build_payload,
    data_members,
    data_path_for,
    image_entry_name,
    pack_tool,
)
from ..library.pack_io import extract_pack, measure_pack
from ..library.rar import RarError, password_fingerprint
from ..media.discard_internal import pack_internal
from ..media.nfo import render_nfo_text
from ..media.packs import Packed, PackJob, pack_files, withdraw_packs
from ..utils.path import path_is_under, resolved_path
from ..version import get_version
from ._common import LibraryTaskLocks
from .models import DiscardDataPackItem, DiscardDataPackPayload, DiscardDataPackResult
from .protocol import TaskHandler, TaskResult

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from datetime import datetime

    from ..config import DiscardConfig, HotSettings
    from ..db.repository import Repository
    from ..media.resource_store import ResourceStore

logger = structlog.get_logger()

__all__ = ["DiscardDataPackHandler", "PackMaterial", "build_pack_material", "data_job", "project_version"]

_PAGE = 500
DISCARD_DATA_PACK_ITEM_LIMIT = 500
MOVED_AWAY = "之前打过、现在不在本机 (可能已传到 115), 没有重写"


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


def data_job(film: Metadata, target: Path, material: PackMaterial) -> PackJob:
    """``target`` (``.data``) 这个包该怎么打."""
    members = data_members(material.payload, material.nfo_text, material.images)
    return PackJob(
        kind=DiscardPackKind.DATA, path=target, members=tuple(members), number=film.number, variant=film.variant
    )


class DiscardDataPackHandler(TaskHandler[DiscardDataPackPayload, DiscardDataPackResult]):
    def __init__(
        self,
        repo: Repository,
        hot: HotSettings,
        *,
        resource_store: ResourceStore | None = None,
        library_locks: LibraryTaskLocks | None = None,
        rehold: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(payload_t=DiscardDataPackPayload, result_t=DiscardDataPackResult)
        self._repo = repo
        self._hot = hot
        self._store = resource_store
        self._locks = library_locks if library_locks is not None else LibraryTaskLocks()
        self._rehold = rehold

    async def handle(self, payload: DiscardDataPackPayload) -> TaskResult[DiscardDataPackResult]:
        del payload
        # 用户放行的是这一次: 开跑就重新挡上, 之后排进来的 (含重试) 仍要用户放行
        if self._rehold is not None:
            self._rehold()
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
            if await self._repo.is_held(film.number):  # (fork) 暂停处理
                result.held += 1
                continue
            await self._one(film, result)
        await self.report_progress(total, total, "")
        logger.info(
            "discard packs backfilled",
            written=result.written,
            internal=result.internal_written,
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
        async with AsyncExitStack() as stack:
            for library_id in sorted({a.library_id for a in record.archives}):
                await stack.enter_async_context(await self._locks.get(library_id))
            # 锁内重读: 排队期间可能已撤销弃置
            fresh = await self._repo.get_metadata(film.id)
            if fresh is None or fresh.discarded_at is None:
                return
            record = DiscardRecord.model_validate(fresh.discard or {})
            if await self._data_packs(fresh, record, result):
                await self._internal_pack(fresh, record, result)

    async def _data_packs(self, film: Metadata, record: DiscardRecord, result: DiscardDataPackResult) -> bool:
        """补缺的 ``.data``; 返回压缩包是否都在当前待上传目录里 (不在就不打 ``.internal``)."""
        assert film.id is not None and film.discarded_at is not None
        config = self._hot.discard
        all_present = True
        todo: list[DiscardedArchive] = []
        for archive in record.archives:
            if not await asyncio.to_thread(_in_place, Path(archive.archive_path), config.archive_root):
                all_present = False
                result.skipped += 1
                self._note(
                    result,
                    film,
                    archive.archive_path,
                    "压缩包不在弃置时的位置, 或不在当前等待上传文件夹里 (也可能连不上), 没有补写",
                )
            elif archive.data_path:
                if await asyncio.to_thread(Path(archive.data_path).is_file):
                    result.already += 1
                else:  # 记录过、本机没有了: 多半传走了, 同名再写一个会盖掉 115 上的
                    result.skipped += 1
                    self._note(result, film, archive.archive_path, f".data {MOVED_AWAY}: {archive.data_path}")
            else:
                todo.append(archive)
        if not todo:
            return all_present
        material = await build_pack_material(
            self._repo,
            self._hot,
            self._store,
            film,
            reasons=record.reasons,
            comment=record.comment,
            discarded_at=film.discarded_at.replace(tzinfo=film.discarded_at.tzinfo or UTC),
        )
        packs: dict[str, PackFile] = {}
        written: list[Packed] = []
        for archive in todo:
            target = data_path_for(Path(archive.archive_path))
            try:
                if await asyncio.to_thread(target.exists):
                    if adopted := await asyncio.to_thread(_adoptable, config, target, film):
                        archive.data_password_id, archive.data_key_id = adopted
                        archive.data_path = str(target)
                        packs[str(target)] = await asyncio.to_thread(measure_pack, target)
                        result.already += 1
                        continue
                    result.skipped += 1
                    self._note(result, film, archive.archive_path, ".data 的位置已被别的文件占着, 没有覆盖")
                    continue
                [pack] = await pack_files(self._repo, config, [data_job(film, target, material)], register=False)
            except ProcessingHeld:
                result.held += 1
                break
            except (OSError, RarError) as exc:
                result.failed += 1
                self._note(result, film, archive.archive_path, f"写入失败: {exc}")
                continue
            written.append(pack)
            archive.data_password_id, archive.data_key_id = pack.password_id, pack.key_id
            archive.data_path = str(target)
            packs[str(target)] = pack.file
            result.written += 1
        if packs:
            await self._save(film.id, record, packs, written)
        return all_present

    async def _save(
        self, metadata_id: int, record: DiscardRecord, packs: dict[str, PackFile], written: list[Packed]
    ) -> None:
        """补写的包记进弃置记录; 记不成就把它们撤掉, 不留没有记录指向的包."""
        try:
            saved = await self._repo.set_discard_record(metadata_id, record, packs)
        except BaseException:
            await withdraw_packs(self._repo, written)
            raise
        if saved is None:
            await withdraw_packs(self._repo, written)

    async def _internal_pack(self, film: Metadata, record: DiscardRecord, result: DiscardDataPackResult) -> None:
        if self._store is None:
            return
        try:
            outcome = await pack_internal(self._repo, self._store, self._hot.discard, film, record, transit_only=True)
        except ProcessingHeld:
            result.held += 1
            return
        except (OSError, RarError, ValueError, KeyError) as exc:
            result.failed += 1
            self._note(result, film, "", f".internal 打包失败, 本机文件没有删: {exc}")
            return
        result.internal_written += len(outcome.packs)
        for path in outcome.moved_away:
            result.skipped += 1
            self._note(result, film, "", f".internal {MOVED_AWAY}, 本机剩下的缓存文件留着: {path}")
        if outcome.failures:
            self._note(result, film, "", f"{outcome.failures} 条缓存文件打包后没删掉, 下次再跑会清")


def _adoptable(config: DiscardConfig, pack: Path, film: Metadata) -> tuple[str | None, str | None] | None:
    """(同步) 记录里没有、位置上已有的 ``.data`` 是不是这部片上次中断留下的: 用当前钥匙能打开且番号版本一致时返回指纹与钥匙编号."""
    try:
        tool = pack_tool(config, DiscardPackKind.DATA)
        with tempfile.TemporaryDirectory(prefix="amane-adopt-") as temp:
            extract_pack(pack, Path(temp), tool, require_sums=True)
            payload = json.loads((Path(temp) / METADATA_NAME).read_text(encoding="utf-8"))
        if (payload.get("number"), payload.get("variant")) != (film.number, film.variant):
            return None
    except OSError, RarError, ValueError, KeyError, AttributeError:
        return None
    return password_fingerprint(tool.password), config.key_id_for(tool.password)


def _in_place(rar: Path, root: str) -> bool:
    """``rar`` 还在弃置时的位置, 解析后 (链接、``..``) 也在当前等待上传文件夹里."""
    try:
        return bool(root) and rar.is_file() and path_is_under(resolved_path(rar), resolved_path(Path(root)))
    except OSError:
        return False
