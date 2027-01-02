"""合并或改名后同步 NFO: 受影响影片的 NFO 里, 旧名按比对键换成新名.

只改名字文本 (片商 / 发行商 / 系列 / 演员 / 导演 / 标签), 删掉的分类连元素删掉, 撤销删除时加回, 不联网、不改 Metadata、不动图片. NFO 的定位与「更新文件标记」一致:
绑定条目优先按整理模板算出的路径找, 找不到退回视频旁; 设置了链接模板的库位置不确定, 跳过.
设了整理去向的库 (源库, 影片尚未整理) 不改 NFO、也不退回视频旁的 NFO, 只计入结果的「跳过: 源库未整理」: 整理时会写新 NFO.
勾选「同时按模板整理」时, 补丁之后对视频模板用到相关占位符的库提交整理 (会挪动文件夹).
"""

from collections.abc import Mapping, Sequence
from contextlib import AsyncExitStack
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ..config import HotSettings, NfoConfig
from ..db.models import FacetKind, Library, MediaFile, Metadata, TaskType
from ..db.repo_types import FacetRename, MetadataFacetChange
from ..enums import ActorGender, NfoTagCategory
from ..library.outputs import media_arg, output_owner, owned_by
from ..localized_names.nfo import nfo_renames, nfo_view  # (fork)
from ..media.nfo import basis_field_values, hash_value, render_nfo_text
from ..media.nfo_marks import FileMarksNfoOutcome, FileMarksNfoResult, patch_nfo_facet_renames
from ..organize import normalize_link_template, resolve_companion_paths
from ..organize.template import PathEngine
from ..parsing import is_protected_vr_spelling, media_file_info
from ..utils.settle import settle_before_cancel
from ._common import (
    LibraryTaskLocks,
    stalled_postpone,  # (fork, Q425)
)
from .models import NfoFieldSyncPayload, NfoFieldSyncResult, OrganizePayload
from .protocol import FollowupTask, RetryPlan, TaskHandler, TaskResult

if TYPE_CHECKING:
    from ..db.repository import Repository

logger = structlog.get_logger()


def _basis_patch(
    metadata: Metadata, renames: Sequence[FacetRename], genders: Mapping[str, ActorGender], options: NfoConfig
) -> dict[str, tuple[str | tuple[str, ...], str]]:
    """分类改名补丁的依据更新: 字段 -> (改前哈希, 改后哈希). 改前取值 = 现在的取值把改名倒回去 (新名换回旧名, 去掉随新名带出的其余名字);
    上一行记的哈希不等于改前哈希 (补丁前就已过期, 或多个旧名合并成一个新名无法倒推) 时不更新, 该字段仍按过期算.
    删掉的名字 (新名为空) 原来排在哪认不出, 改前哈希给出它插在每个位置的几种, 对上任一种都算.
    补丁不动的 VR 标签不倒推: NFO 里它还在, 带着它的依据对不上, 照过期算."""
    renames = [r for r in renames if not _vr_kept(r)]
    after = basis_field_values(metadata, actor_genders=genders, options=options)
    out: dict[str, tuple[str | tuple[str, ...], str]] = {}
    for name in {_BASIS_FIELD[r.kind] for r in renames if r.kind in _BASIS_FIELD}:
        current = after[name]
        deleted = [r.old for r in renames if _BASIS_FIELD.get(r.kind) == name and r.old and not r.new]
        if isinstance(current, list):
            undone = list(current)
            for r in renames:
                if _BASIS_FIELD.get(r.kind) != name:
                    continue
                undone = [item for item in undone if item not in r.extra]
                undone = [r.old if item == r.new else item for item in undone if r.old or item != r.new]
        else:
            undone = current
            for r in renames:
                if _BASIS_FIELD.get(r.kind) == name and undone == r.new:
                    undone = r.old or None
        if not deleted:
            before: str | tuple[str, ...] = hash_value(undone)
        elif isinstance(undone, list):
            before = tuple(hash_value(value) for value in _with_deleted(undone, deleted))
        else:
            earlier = [undone, *deleted] if undone is None else [undone]
            before = tuple(hash_value(value) for value in earlier)
        out[name] = (before, hash_value(current))
    return out


def _vr_kept(rename: FacetRename) -> bool:
    """这条改名、删除对 NFO 里的标签不起作用: VR 的固定写法补丁不动 (见 ``media.nfo_marks``)."""
    return (
        rename.kind == FacetKind.TAG
        and is_protected_vr_spelling(rename.old)
        and not is_protected_vr_spelling(rename.new)
    )


_MAX_CANDIDATES = 2000


def _with_deleted(names: list, deleted: Sequence[str]) -> list[list]:
    """``names`` 里插回删掉的名字的各种可能 (这部片本来没有某个名字也算一种). 删掉的在新旧名单里相对次序不变,
    所以任一种对得上, 补丁删掉它之后都正好是现在的名单. 种类过多时不再展开 (只会多标过期)."""
    found = {tuple(names): None}
    for name in dict.fromkeys(deleted):
        for base in list(found):
            if name in base or len(found) >= _MAX_CANDIDATES:
                continue
            for at in range(len(base) + 1):
                found[(*base[:at], name, *base[at:])] = None
    return [list(value) for value in found]


_BASIS_FIELD: dict[FacetKind, str] = {
    FacetKind.ACTOR: "actors",
    FacetKind.DIRECTOR: "directors",
    FacetKind.TAG: "tags",
    FacetKind.STUDIO: "studio",
    FacetKind.PUBLISHER: "publisher",
    FacetKind.SERIES: "series",
}
"""分类改名涉及的 NFO 依据字段 (成果清单里补丁写出的 NFO 把这些字段的哈希更新为当前值)."""

__all__ = ["NFO_SYNC_KINDS", "NfoFieldSyncHandler", "nfo_sync_payload", "reverse_sync_payloads"]

NFO_SYNC_KINDS: frozenset[FacetKind] = frozenset(
    {FacetKind.STUDIO, FacetKind.PUBLISHER, FacetKind.SERIES, FacetKind.ACTOR, FacetKind.DIRECTOR, FacetKind.TAG}
)
"""NFO 里存有名字文本的分类."""

_TEMPLATE_PLACEHOLDERS: dict[FacetKind, tuple[str, ...]] = {
    FacetKind.STUDIO: ("studio",),
    FacetKind.PUBLISHER: ("publisher",),
    FacetKind.SERIES: ("series",),
    FacetKind.ACTOR: ("actor", "actors", "actress", "actresses"),
    FacetKind.TAG: (),
    FacetKind.DIRECTOR: (),
}
_ORGANIZE_CHUNK = 500
_PROBLEMS_KEPT = 200
_PROBLEM_TEXT: dict[FileMarksNfoOutcome, str] = {
    FileMarksNfoOutcome.NO_NFO: "找不到 NFO",
    FileMarksNfoOutcome.AMBIGUOUS: "目录里有几个视频, 认不出是哪一份 NFO",
    FileMarksNfoOutcome.SKIPPED_LINK: "库设置了链接模板, NFO 位置不确定, 跳过",
    FileMarksNfoOutcome.FAILED: "写不进",
}


def nfo_sync_payload(
    renames: Sequence[FacetRename], metadata_ids: Sequence[int], *, reorganize: bool = False
) -> NfoFieldSyncPayload | None:
    """去掉 NFO 里没有名字文本的分类与无变化的改名; 没有可同步的内容返回 ``None``."""
    kept = [r for r in renames if r.kind in NFO_SYNC_KINDS and r.old != r.new]
    ids = list(dict.fromkeys(metadata_ids))
    if not kept or not ids:
        return None
    return NfoFieldSyncPayload(renames=kept, metadata_ids=ids, reorganize=reorganize)


def _template_uses(library: Library, kinds: set[FacetKind]) -> bool:
    engine = PathEngine(library.video_template)
    return any(engine.uses(name) for kind in kinds for name in _TEMPLATE_PLACEHOLDERS[kind])


class NfoFieldSyncHandler(TaskHandler[NfoFieldSyncPayload, NfoFieldSyncResult]):
    def __init__(
        self,
        repo: Repository,
        hot: HotSettings,
        *,
        safe_dirs: Sequence[Path] | None = (),
        library_locks: LibraryTaskLocks | None = None,
    ) -> None:
        super().__init__(payload_t=NfoFieldSyncPayload, result_t=NfoFieldSyncResult)
        self._repo = repo
        self._hot = hot
        self._safe_dirs = safe_dirs
        self._locks = library_locks if library_locks is not None else LibraryTaskLocks()

    async def handle(self, payload: NfoFieldSyncPayload) -> TaskResult[NfoFieldSyncResult]:
        failed_ids: list[int] = []  # (fork) 「重做失败项」只改这几部
        failed_files: list[int] = []  # (fork, Q395) 里的这几个文件
        renames = [r for r in payload.renames if r.kind in NFO_SYNC_KINDS and r.old != r.new]
        result = NfoFieldSyncResult()
        libraries = {lib.id: lib for lib in await self._repo.list_libraries() if lib.id is not None}

        done = 0
        if waiting := await stalled_postpone(self._repo, libraries):  # (fork, Q425) 下面要拿全部库锁
            return waiting
        async with AsyncExitStack() as stack:
            # (fork) 先上锁再读影片与文件清单: 等锁期间名字和路径都可能变. 全部库按 id 升序取 (与整理同序).
            for library_id in sorted(libraries):
                await stack.enter_async_context(await self._locks.get(library_id))
            metadata = {m.id: m for m in await self._repo.get_metadata_by_ids(payload.metadata_ids) if m.id is not None}
            files = await self._repo.list_media_files(metadata_ids=sorted(metadata), limit=None)
            if payload.media_file_ids is not None:
                only = set(payload.media_file_ids)
                files = [media for media in files if media.id in only]
            by_library: dict[int, list[MediaFile]] = {}
            for media in files:
                by_library.setdefault(media.library_id, []).append(media)
            for library_id, group in sorted(by_library.items()):
                library = libraries.get(library_id)
                for media in group:
                    if library is not None and library.organize_target_id is not None:
                        result.skipped_unorganized += 1
                    else:
                        film = metadata.get(media.metadata_id or 0)
                        why: list[str] = []  # (fork, Q395)
                        outcome = await self._patch_one(media, film, library, renames, why)
                        self._count(result, outcome)
                        if reason := _PROBLEM_TEXT.get(outcome):
                            reason = why[0] if why else reason
                            number = film.number if film is not None else ""
                            logger.warning("nfo not synced", number=number, path=media.path, reason=reason)
                            if len(result.problems) < _PROBLEMS_KEPT:
                                result.problems.append(f"{number} {media.path}: {reason}".strip())
                        # (fork) 只有写不进的能重做成功: 链接模板库、没有 NFO、多份对不上的, 原样再跑还是一样.
                        if outcome is FileMarksNfoOutcome.FAILED:
                            failed_ids.append(media.metadata_id or 0)
                            failed_files.append(media.id or 0)
                    done += 1
                    await self.report_progress(done, len(files), f"{done}/{len(files)}")

        followups = self._organize_followups(payload, renames, by_library, libraries)
        result.reorganize_tasks = len(followups)
        again = None
        if ids := sorted({i for i in failed_ids if i}):  # (fork)
            retry_payload = payload.model_copy(update={"metadata_ids": ids, "media_file_ids": failed_files}).model_dump(
                mode="json"
            )
            again = RetryPlan("NFO 写不进", retry_payload, len(ids), network=False)
        return TaskResult(success=True, result=result, followups=followups, retry=again)

    @staticmethod
    def _count(result: NfoFieldSyncResult, outcome: FileMarksNfoOutcome) -> None:
        match outcome:
            case FileMarksNfoOutcome.CHANGED:
                result.patched += 1
            case FileMarksNfoOutcome.UNCHANGED:
                result.unchanged += 1
            case FileMarksNfoOutcome.FAILED:
                result.failed += 1
            case _:
                result.not_found += 1

    async def _nfo_path(self, media: MediaFile, metadata: Metadata, library: Library) -> Path | None:
        """按整理模板算出的 NFO 路径; 渲染失败时退回视频旁的口径."""
        video = Path(media.path)
        file_info = media_file_info(
            media.path, has_subtitle=media.has_subtitle, mosaic=media.mosaic, content_type=metadata.content_type
        )
        try:
            genders = await self._repo.get_film_actor_genders(metadata)
            return resolve_companion_paths(
                library, metadata, video, file_info=file_info, safe_dirs=self._safe_dirs, actor_genders=genders
            ).nfo
        except ValueError as exc:
            logger.warning("nfo path render failed", path=media.path, error=str(exc))
            return None

    @owned_by(media_arg())
    async def _patch_one(
        self,
        media: MediaFile,
        metadata: Metadata | None,
        library: Library | None,
        renames: Sequence[FacetRename],
        why: list[str],
    ) -> FileMarksNfoOutcome:
        if library is None:
            return FileMarksNfoOutcome.NO_NFO
        if normalize_link_template(library.link_template) is not None:
            return FileMarksNfoOutcome.SKIPPED_LINK
        nfo_path = await self._nfo_path(media, metadata, library) if metadata is not None else None
        # 就地补丁只改分类改名涉及的元素: 这份 NFO 的依据继承原来的, 涉及的字段更新为当前值 (标 partial).
        patch: Mapping[str, tuple[str | tuple[str, ...] | None, str]] | None = None
        renames = await nfo_renames(
            self._repo, self._hot.name_zh, list(renames)
        )  # (fork) NFO 里写的是中文版时按中文版补丁
        keep: dict[FacetKind, set[str]] = {}
        rendered = ""  # (fork) 加回元素时照它的样子写
        if metadata is not None:
            view = await nfo_view(  # (fork)
                self._repo, self._hot.name_zh, metadata, await self._repo.get_film_actor_genders(metadata)
            )
            rendered = render_nfo_text(
                view.metadata, self._hot.nfo, has_subtitle=media.has_subtitle, actor_genders=view.actor_genders
            )
            keep = _held_names(view.metadata, media, self._hot.nfo)
            # 这部片新旧两个名字现在都有 (或删掉的是字幕标记那个字面), 这一条改名不归它.
            renames = [
                r for r in renames if not r.old or r.old not in keep[r.kind] or (r.new and r.new not in keep[r.kind])
            ]
            patch = _basis_patch(view.metadata, renames, dict(view.actor_genders or {}), self._hot.nfo)
        try:
            with output_owner(basis_patch=patch):
                found: FileMarksNfoResult = await settle_before_cancel(
                    patch_nfo_facet_renames(
                        Path(media.path),
                        renames=renames,
                        options=self._hot.nfo,
                        nfo_path=nfo_path,
                        trailer_pattern=library.trailer_pattern,
                        library_root=Path(library.root_for(media.path)),
                        keep=keep,
                        rendered=rendered,
                    )
                )
        except Exception as exc:  # 一个文件出错不能中断整批
            logger.exception("nfo field sync failed", media_id=media.id, path=media.path)
            why.append(f"写不进 ({type(exc).__name__})")
            return FileMarksNfoOutcome.FAILED
        if found.outcome is FileMarksNfoOutcome.FAILED and found.reason:
            why.append(f"写不进: {found.reason}")
        return found.outcome

    @staticmethod
    def _organize_followups(
        payload: NfoFieldSyncPayload,
        renames: Sequence[FacetRename],
        by_library: dict[int, list[MediaFile]],
        libraries: dict[int, Library],
    ) -> list[FollowupTask]:
        if not payload.reorganize:
            return []
        kinds = {r.kind for r in renames}
        followups: list[FollowupTask] = []
        for library_id, group in sorted(by_library.items()):
            library = libraries.get(library_id)
            if library is None or library.organize_target_id is not None or not _template_uses(library, kinds):
                continue
            ids = sorted(m.id for m in group if m.id is not None)
            for start in range(0, len(ids), _ORGANIZE_CHUNK):
                part = OrganizePayload(library_id=library_id, media_file_ids=ids[start : start + _ORGANIZE_CHUNK])
                followups.append(
                    FollowupTask(
                        key=f"organize:{library_id}:{start // _ORGANIZE_CHUNK}",
                        task_type=TaskType.ORGANIZE,
                        payload=part.model_dump(mode="json"),
                        priority=-1,
                    )
                )
        return followups


def _held_names(metadata: Metadata, media: MediaFile, options: NfoConfig) -> dict[FacetKind, set[str]]:
    """(fork) 这部片现在就叫这些名字: NFO 里字面相同的元素属于它们, 不能因为比对键相同 (另一个实体、繁简写法) 被改掉;
    有字幕时「中文字幕」那个标签是字幕标记, 改同名标签也不动它."""
    held = {
        FacetKind.ACTOR: set(metadata.actors or []),
        FacetKind.TAG: set(metadata.tags or []),
        FacetKind.DIRECTOR: set(metadata.directors or []),
        FacetKind.STUDIO: {metadata.studio or ""},
        FacetKind.PUBLISHER: {metadata.publisher or ""},
        FacetKind.SERIES: {metadata.series or ""},
    }
    rule = options.tags.get(NfoTagCategory.SUBTITLE)
    if media.has_subtitle and rule is not None and rule.template and "{" not in rule.template:
        held[FacetKind.TAG].add(rule.template)
    return held


def reverse_sync_payloads(kind: FacetKind, changes: Sequence[MetadataFacetChange]) -> list[NfoFieldSyncPayload]:
    """撤销合并后的反向同步: 影片真值从含新名改回含旧名的, 按「新名到旧名」分组, 每组一份同步载荷.

    只少了名字的影片 (合并时本来就几个名字都有) 把它们加回去 (fork). 换掉恰好一个名字的影片按改名还原; 要拆回
    几个名字时标签一次改齐, 别的分类第一个按改名还原、其余加回 (fork).
    """
    if kind not in NFO_SYNC_KINDS:
        return []
    groups: dict[tuple[str, tuple[str, ...]], list[int]] = {}
    folded: dict[str, list[int]] = {}
    for change in changes:
        gone = [name for name in change.after if name not in change.before]
        back = [name for name in change.before if name not in change.after]
        if not gone:  # (fork) 合并时本来就两个名字都有的片, 撤销要把那个名字加回去
            for name in back:
                folded.setdefault(name, []).append(change.metadata_id)
        if len(gone) == 1 and back:
            if kind is not FacetKind.TAG:  # (fork) 一个元素只能改成一个名字
                for name in back[1:]:
                    folded.setdefault(name, []).append(change.metadata_id)
                back = back[:1]
            groups.setdefault((gone[0], tuple(back)), []).append(change.metadata_id)
    payloads: list[NfoFieldSyncPayload] = []
    for (new, (old, *more)), ids in sorted(groups.items()):
        payload = nfo_sync_payload([FacetRename(kind=kind, old=new, new=old, extra=more)], ids)
        if payload is not None:
            payloads.append(payload)
    for name, ids in sorted(folded.items()):
        if added := nfo_sync_payload([FacetRename(kind=kind, old="", new=name)], ids):
            payloads.append(added)
    return payloads
