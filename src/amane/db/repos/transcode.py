"""(fork) 视频转码 (``transcode_jobs`` / ``transcode_state``) 的数据访问. 业务见 ``amane.transcode``."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, TypedDict, Unpack

from sqlalchemy import case, func, or_
from sqlalchemy import select as sa_select
from sqlmodel import col, select

from ..models import MediaFile, Metadata, SortOrder, Task, TaskType, metadata_number_predicate
from ..transcode_models import (
    REPLACEABLE,
    ReplaceRule,
    TranscodeJob,
    TranscodeOrigin,
    TranscodeProblem,
    TranscodeState,
    TranscodeStatus,
    TranscodeStep,
    TranscodeVerdict,
    Turn,
    TurnStage,
)
from ..transcode_sort import TranscodeSortField, job_order
from .base import RepositoryMixinBase, acquire_write_lock, chunks
from .tasks import _insert_tasks, _PendingTask, _resolve_group_id

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

    from pydantic import BaseModel
    from sqlalchemy import ColumnElement

    from ..transcode_models import Archived, SavedFile

LIVE = (TranscodeStatus.PENDING, TranscodeStatus.WORKING, TranscodeStatus.WAITING, TranscodeStatus.PROBLEM)
"""还没结束的."""


class TranscodeChanges(TypedDict, total=False):
    status: TranscodeStatus
    step: TranscodeStep
    source_size: int
    source_mtime_ns: int
    source_sha1: str | None
    version: str | None
    urgent: int
    plan: dict[str, object]
    problem: TranscodeProblem | None
    detail: str | None
    wait_until: datetime | None
    output: str | None
    output_size: int | None
    output_sha1: str | None
    verdict: TranscodeVerdict | None
    media_file_id: int | None
    replaced_at: datetime | None
    uploaded_at: datetime | None
    finished_at: datetime | None


class TurnChanges(TypedDict, total=False):
    stage: TurnStage | None
    folder: str
    files: list[SavedFile]
    old: Archived | None
    new: Archived | None
    back: bool
    problem: str
    task_id: int | None
    tries: int
    moved_at: datetime | None
    asked_at: datetime | None
    writing: bool
    owed: bool
    written: list[tuple[str, int, int]]
    verified: list[int]
    copied_at: datetime | None
    stale: list[tuple[str, int]]


def _stage() -> ColumnElement[str]:
    """替换走到哪一步 (``plan.turn.stage``), 没有在换的为 NULL."""
    return func.json_extract(col(TranscodeJob.plan), "$.turn.stage")


def _turning() -> ColumnElement[bool]:
    """点过替换、还没做完的."""
    return _stage().is_not(None) & (_stage() != TurnStage.CLEARED)


def _unfinished(*, back: bool) -> ColumnElement[bool]:
    """换到一半的 (``plan.swap``). ``back``: 在换回旧文件."""
    return func.json_extract(col(TranscodeJob.plan), "$.swap.back") == int(back)


def _replaceable(rule: ReplaceRule) -> ColumnElement[bool]:
    """转好了、可以换进片库、还没换的, 与换到一半的. 结论的判断同 ``ReplaceRule.allows``."""
    profile = func.coalesce(func.json_extract(col(TranscodeJob.plan), "$.profile"), "")
    loose = profile.in_(rule.loose)
    if rule.otherwise:
        loose |= profile.not_in(rule.known)
    verdict = col(TranscodeJob.verdict)
    ready = (
        (col(TranscodeJob.status) == TranscodeStatus.DONE)
        & (verdict.in_(REPLACEABLE) | ((verdict == TranscodeVerdict.WORSE) & loose))
        & col(TranscodeJob.replaced_at).is_(None)
        & func.json_extract(col(TranscodeJob.plan), "$.swap").is_(None)
        & _stage().is_(None)
    )
    return ready | (_unfinished(back=False) & _stage().is_(None))


def _restorable() -> ColumnElement[bool]:
    """换进了片库、可以把旧文件换回去的, 与换回到一半的."""
    ready = col(TranscodeJob.replaced_at).is_not(None) & func.json_extract(col(TranscodeJob.plan), "$.kept").is_not(
        None
    )
    return (ready & func.coalesce(_stage(), "").not_in((TurnStage.CLEARING, TurnStage.CLEARED))) | _unfinished(
        back=True
    )


def _unsent() -> ColumnElement[bool]:
    """换进了片库、还没传到 115、转好的文件还在的."""
    return (
        col(TranscodeJob.replaced_at).is_not(None)
        & col(TranscodeJob.uploaded_at).is_(None)
        & col(TranscodeJob.output).is_not(None)
        & (col(TranscodeJob.match_key) != "")
    )


def _to_send() -> ColumnElement[bool]:
    """有东西要传到 115 或还没在 115 上核对过的: 旧做法换进片库还没传的, 旧的存好了的, 新刮削内容写好了的."""
    legacy = _unsent() & _stage().is_(None)
    owed = (_stage() == TurnStage.SWAPPED) & (func.json_extract(col(TranscodeJob.plan), "$.turn.owed") == 1)
    turning = (_stage().in_((TurnStage.SAVED, TurnStage.WRITTEN)) | owed) & (col(TranscodeJob.match_key) != "")
    return legacy | turning


def _turn(job: TranscodeJob) -> Turn:
    return Turn.model_validate(job.plan.get("turn") or {})


def _generations(job: TranscodeJob) -> dict[str, int]:
    given = job.plan.get("generations")
    return {str(k): v for k, v in given.items() if isinstance(v, int)} if isinstance(given, dict) else {}


class TranscodeRepoMixin(RepositoryMixinBase):
    async def add_transcode_jobs(self, jobs: Sequence[TranscodeJob]) -> list[TranscodeJob]:
        """排队. 同一个文件还没结束的不重复排, 返回新排上的."""
        async with self._write_session() as session:
            taken: set[str] = set()
            for chunk in chunks([job.source for job in jobs]):
                stmt = select(TranscodeJob.source).where(
                    col(TranscodeJob.source).in_(chunk), col(TranscodeJob.status).in_(LIVE)
                )
                taken |= set((await session.exec(stmt)).all())
            added: list[TranscodeJob] = []
            for job in jobs:
                if job.source not in taken:
                    taken.add(job.source)
                    added.append(job)
            session.add_all(added)
            await session.commit()
            for job in added:
                await session.refresh(job)
            return added

    async def transcode_job(self, job_id: int) -> TranscodeJob | None:
        async with self._session() as session:
            return await session.get(TranscodeJob, job_id)

    async def transcode_swapping(self, media_file_id: int, *, besides: int) -> int | None:
        """除 ``besides`` 以外, 把这个文件换到一半的一件."""
        stmt = select(TranscodeJob.id).where(
            col(TranscodeJob.media_file_id) == media_file_id,
            col(TranscodeJob.id) != besides,
            func.json_extract(col(TranscodeJob.plan), "$.swap").is_not(None),
        )
        async with self._session() as session:
            return (await session.exec(stmt)).first()

    async def change_transcode_job(self, job_id: int, **changes: Unpack[TranscodeChanges]) -> TranscodeJob:
        row = await self._change_transcode(job_id, None, changes)
        assert row is not None
        return row

    async def move_transcode_job(
        self, job_id: int, *, frm: Collection[TranscodeStatus], **changes: Unpack[TranscodeChanges]
    ) -> TranscodeJob | None:
        """现在的状态在 ``frm`` 里才改 (同一次写事务里读改写), 否则不改, 返回空.

        取消与服务自己写状态会交错, 改 ``status`` 都走这里, 免得用读到的旧状态盖掉对方刚写的.
        """
        return await self._change_transcode(job_id, frm, changes)

    async def _change_transcode(
        self, job_id: int, frm: Collection[TranscodeStatus] | None, changes: TranscodeChanges
    ) -> TranscodeJob | None:
        async with self._write_session() as session:
            row = await session.get(TranscodeJob, job_id)
            if row is None:
                raise LookupError(f"没有这件转码 {job_id}")
            if frm is not None and row.status not in frm:
                return None
            merged = {**changes}
            if "plan" in changes:
                plan = dict(changes["plan"])
                if given := _generations(row):  # 读出计划以后才给的号不能被整份覆盖掉
                    new = plan.get("generations")
                    plan["generations"] = {**given, **(new if isinstance(new, dict) else {})}
                plan["turn"] = row.plan.get("turn")  # 替换的进度只经 change_transcode_turn 改
                merged["plan"] = plan
            row.sqlmodel_update({**merged, "updated_at": datetime.now(UTC)})
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return row

    async def change_transcode_turn(
        self,
        job_id: int,
        *,
        frm: Collection[TurnStage | None] | None,
        only_back: bool | None = None,
        only_task: Collection[int | None] | None = None,
        **changes: Unpack[TurnChanges],
    ) -> TranscodeJob | None:
        """一次写事务里读、改、写 ``plan.turn``. 现在的阶段不在 ``frm`` 里 (``None`` = 不看),
        ``back`` 不是 ``only_back``、或 ``task_id`` 不在 ``only_task`` 里时不改, 返回空. 阶段变了同时记下时间, 清掉问题与次数.
        给 ``copied_at`` 时会调成单调递增.
        """
        async with self._write_session() as session:
            row = await session.get(TranscodeJob, job_id)
            if row is None:
                return None
            turn = _turn(row)
            if (frm is not None and turn.stage not in frm) or (only_back is not None and turn.back != only_back):
                return None
            if only_task is not None and turn.task_id not in only_task:
                return None
            given: dict[str, object] = dict(changes)
            if "stage" in changes and changes["stage"] != turn.stage:
                given = {"moved_at": datetime.now(UTC), "problem": "", "tries": 0} | given
            if isinstance(stamp := given.get("copied_at"), datetime):
                # 同片几碟换回的先后看它: 取「现在」与正在换的各件里最大的加 1 微秒中较大的, 系统时间往回调也不排反
                rows = (await session.exec(select(TranscodeJob).where(_turning()))).all()
                latest = max((t for r in rows if (t := _turn(r).copied_at) is not None), default=None)
                if latest is not None and latest >= stamp:
                    given["copied_at"] = latest + timedelta(microseconds=1)
            changed = Turn.model_validate(dict(turn) | given)
            row.plan = {**row.plan, "turn": changed.model_dump(mode="json")}
            row.updated_at = datetime.now(UTC)
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return row

    async def create_transcode_replace_task(
        self, payload: BaseModel, priority: int, *, job_ids: Sequence[int], restore: bool
    ) -> Task:
        """建替换 / 换回任务, 同一写事务里给接着做的件记上任务号、清掉问题与次数 (换回以外的还重新排传输).

        分两次写时处理器可能已经开跑, 迟到的那一次会把它刚记下的问题清掉."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            group = await _resolve_group_id(session, None)
            pending = _PendingTask(TaskType.TRANSCODE_REPLACE, payload.model_dump(mode="json"), priority, None, group)
            (task,) = await _insert_tasks(session, [pending])
            now = datetime.now(UTC)
            changes: dict[str, object] = {"task_id": task.id, "tries": 0, "problem": ""}
            if not restore:  # 换回不重新排传输
                changes["moved_at"] = now
            for job_id in dict.fromkeys(job_ids):
                row = await session.get(TranscodeJob, job_id)
                if row is None or (turn := _turn(row)).stage is None:
                    continue
                changed = Turn.model_validate(dict(turn) | changes)
                row.plan = {**row.plan, "turn": changed.model_dump(mode="json")}
                row.updated_at = now
                session.add(row)
            await session.commit()
        self._notify_groups([group])
        return task

    async def transcodes_turning(self) -> list[TranscodeJob]:
        """点过替换、还没做完的."""
        async with self._session() as session:
            stmt = select(TranscodeJob).where(_turning()).order_by(col(TranscodeJob.id))
            return list((await session.exec(stmt)).all())

    async def transcode_turn_folders(self, *, besides: int) -> set[str]:
        """别的件占着的本机存放文件夹."""
        folder = func.json_extract(col(TranscodeJob.plan), "$.turn.folder")
        async with self._session() as session:
            stmt = select(folder).where(folder != "", col(TranscodeJob.id) != besides)
            return {str(item) for item in (await session.exec(stmt)).all() if item}

    async def transcodes_using(self, source: str, *, besides: int) -> list[TranscodeJob]:
        """用同一个原档的别的件."""
        async with self._session() as session:
            stmt = select(TranscodeJob).where(col(TranscodeJob.source) == source, col(TranscodeJob.id) != besides)
            return list((await session.exec(stmt)).all())

    async def transcodes_written(self, *, besides: int) -> list[TranscodeJob]:
        """写过新刮削内容的别的件."""
        written = func.json_array_length(col(TranscodeJob.plan), "$.turn.written")
        async with self._session() as session:
            stmt = select(TranscodeJob).where(written > 0, col(TranscodeJob.id) != besides)
            return list((await session.exec(stmt)).all())

    async def move_transcode_source(self, old: str, new: str) -> None:
        """原档搬了位置: 指着旧位置的都跟着改."""
        async with self._write_session() as session:
            stmt = select(TranscodeJob).where(col(TranscodeJob.source) == old)
            for row in (await session.exec(stmt)).all():
                row.source, row.updated_at = new, datetime.now(UTC)
                session.add(row)
            await session.commit()

    async def next_transcode_job(self, now: datetime) -> TranscodeJob | None:
        """接下来做哪一件: 用户要求先做的在前, 再是做了一半的, 重新打包留下的 (占着地方), 最后按先来后到."""
        async with self._session() as session:
            stmt = (
                select(TranscodeJob)
                .where(
                    or_(
                        col(TranscodeJob.status).in_((TranscodeStatus.PENDING, TranscodeStatus.WORKING)),
                        (col(TranscodeJob.status) == TranscodeStatus.WAITING) & (col(TranscodeJob.wait_until) <= now),
                    )
                )
                .order_by(
                    col(TranscodeJob.urgent).desc(),
                    case((col(TranscodeJob.status) == TranscodeStatus.WORKING, 0), else_=1),
                    case((col(TranscodeJob.origin) == TranscodeOrigin.REPACK, 0), else_=1),
                    col(TranscodeJob.id),
                )
                .limit(1)
            )
            return (await session.exec(stmt)).first()

    async def top_transcode_job(self, job_id: int) -> None:
        """排到最前面."""
        async with self._write_session() as session:
            row = await session.get(TranscodeJob, job_id)
            if row is None:
                raise LookupError(f"没有这件转码 {job_id}")
            most = (await session.exec(select(func.max(col(TranscodeJob.urgent))))).one()
            row.urgent = (most or 0) + 1
            session.add(row)
            await session.commit()

    async def query_transcode_jobs(
        self,
        statuses: Collection[TranscodeStatus],
        *,
        replaceable: ReplaceRule | None = None,
        unsent: bool = False,
        restorable: bool = False,
        turning: bool = False,
        match_key: str | None = None,
        offset: int = 0,
        limit: int = 50,
        sort: TranscodeSortField | None = None,
        order: SortOrder | None = None,
    ) -> tuple[list[TranscodeJob], int]:
        """``replaceable``: 只要按它可以替换的; ``unsent``: 只要换进了片库还没传的; ``restorable``: 只要可以换回旧文件的;
        ``turning``: 只要点过替换还没做完的.

        默认等着做的按次序, 其余新的在前.
        """
        if replaceable is not None:
            chosen = _replaceable(replaceable)
        elif unsent:
            chosen = _unsent()
        elif restorable:
            chosen = _restorable()
        elif turning:
            chosen = _turning()
        else:
            chosen = col(TranscodeJob.status).in_(list(statuses))
        if match_key is not None:
            chosen &= col(TranscodeJob.match_key) == match_key
        async with self._session() as session:
            total = (await session.exec(select(func.count()).select_from(TranscodeJob).where(chosen))).one()
            stmt = select(TranscodeJob).where(chosen).order_by(*job_order(sort, order)).offset(offset).limit(limit)
            return list((await session.exec(stmt)).all()), int(total)

    async def transcode_counts(self) -> dict[TranscodeStatus, int]:
        async with self._session() as session:
            stmt = sa_select(col(TranscodeJob.status), func.count()).group_by(col(TranscodeJob.status))
            rows = (await (await session.connection()).execute(stmt)).all()
        return {TranscodeStatus(status): int(count) for status, count in rows}

    async def transcode_replaceable_count(self, rule: ReplaceRule) -> int:
        async with self._session() as session:
            stmt = select(func.count()).select_from(TranscodeJob).where(_replaceable(rule))
            return int((await session.exec(stmt)).one())

    async def transcode_near_source_count(self, percent: int) -> int:
        """转好了、还没换进片库、大于原档 ``percent``% 的件数. 判断同 ``near_source``."""
        async with self._session() as session:
            stmt = (
                select(func.count())
                .select_from(TranscodeJob)
                .where(
                    col(TranscodeJob.status) == TranscodeStatus.DONE,
                    col(TranscodeJob.replaced_at).is_(None),
                    col(TranscodeJob.output_size) * 100 > col(TranscodeJob.source_size) * percent,
                )
            )
            return int((await session.exec(stmt)).one())

    async def transcode_restorable_count(self) -> int:
        async with self._session() as session:
            stmt = select(func.count()).select_from(TranscodeJob).where(_restorable())
            return int((await session.exec(stmt)).one())

    async def transcode_saved(self) -> tuple[int, int]:
        """转好的那些, 原档一共多大、转后一共多大."""
        async with self._session() as session:
            stmt = sa_select(
                func.coalesce(func.sum(col(TranscodeJob.source_size)), 0),
                func.coalesce(func.sum(col(TranscodeJob.output_size)), 0),
            ).where(col(TranscodeJob.status) == TranscodeStatus.DONE)
            before, after = (await (await session.connection()).execute(stmt)).one()
        return int(before or 0), int(after or 0)

    async def last_transcodes(self, sources: Collection[str]) -> dict[str, TranscodeJob]:
        """这些文件各自最近一次没取消的转码."""
        found: dict[str, TranscodeJob] = {}
        async with self._session() as session:
            for chunk in chunks(sorted(sources)):
                stmt = select(TranscodeJob).where(
                    col(TranscodeJob.source).in_(chunk), col(TranscodeJob.status) != TranscodeStatus.CANCELED
                )
                rows = (await session.exec(stmt.order_by(col(TranscodeJob.id)))).all()
                found |= {row.source: row for row in rows}
        return found

    async def transcoded_sources(self, sources: Collection[str]) -> set[str]:
        """这些文件里排过转码的, 不论结果, 取消了的也算."""
        found: set[str] = set()
        async with self._session() as session:
            for chunk in chunks(sorted(sources)):
                stmt = select(TranscodeJob.source).where(col(TranscodeJob.source).in_(chunk))
                found |= set((await session.exec(stmt)).all())
        return found

    async def transcodes_made(self, match_key: str) -> list[TranscodeJob]:
        """这个番号转好的, 新的在前."""
        async with self._session() as session:
            stmt = select(TranscodeJob).where(
                col(TranscodeJob.match_key) == match_key, col(TranscodeJob.output_sha1).is_not(None)
            )
            return list((await session.exec(stmt.order_by(col(TranscodeJob.id).desc()))).all())

    async def transcode_generation(self, job_id: int) -> int:
        """这件的成品传到 115 是第几版 (从 1 起). 给过的记在 ``plan.generations``, 同一份成品以后照用.

        同番号、区分值、光盘里, 排在前面、换进过片库或传过 115 的各算一版. 换回旧文件会清掉 ``replaced_at``,
        重做会换掉成品, 因此新号还要大于给过的全部号.
        """
        async with self._write_session() as session:
            row = await session.get(TranscodeJob, job_id)
            if row is None or row.output_sha1 is None:
                raise LookupError(f"没有这件转好的转码 {job_id}")
            if (given := _generations(row).get(row.output_sha1)) is not None:
                return given
            stmt = select(TranscodeJob).where(
                col(TranscodeJob.match_key) == row.match_key,
                col(TranscodeJob.variant) == row.variant,
                col(TranscodeJob.cd) == row.cd,
            )
            films = (await session.exec(stmt)).all()
            earlier = sum(
                (other.id or 0) < job_id and (other.replaced_at is not None or other.uploaded_at is not None)
                for other in films
            )
            highest = max((number for other in films for number in _generations(other).values()), default=0)
            given = max(earlier, highest) + 1
            row.plan = {**row.plan, "generations": {**_generations(row), row.output_sha1: given}}
            session.add(row)
            await session.commit()
            return given

    async def transcodes_unsent(self, match_key: str | None = None) -> list[TranscodeJob]:
        """换进了片库、还没传到 115、转好的文件还在的. ``match_key``: 只要这个番号的."""
        stmt = select(TranscodeJob).where(_unsent())
        if match_key is not None:
            stmt = stmt.where(col(TranscodeJob.match_key) == match_key)
        async with self._session() as session:
            return list((await session.exec(stmt.order_by(col(TranscodeJob.id)))).all())

    async def transcodes_to_send(self, match_key: str | None = None) -> list[TranscodeJob]:
        """有东西要传到 115 的 (``_to_send``)."""
        stmt = select(TranscodeJob).where(_to_send())
        if match_key is not None:
            stmt = stmt.where(col(TranscodeJob.match_key) == match_key)
        async with self._session() as session:
            return list((await session.exec(stmt.order_by(col(TranscodeJob.id)))).all())

    async def transcodes_sent(self) -> list[TranscodeJob]:
        """旧做法换进了片库也传到了 115、输出文件夹里还留着一份的."""
        async with self._session() as session:
            stmt = select(TranscodeJob).where(
                _stage().is_(None),
                col(TranscodeJob.replaced_at).is_not(None),
                col(TranscodeJob.uploaded_at).is_not(None),
                col(TranscodeJob.output).is_not(None),
            )
            return list((await session.exec(stmt.order_by(col(TranscodeJob.id)))).all())

    async def transcodes_from(self, origin: TranscodeOrigin) -> list[TranscodeJob]:
        """这一来源还没结束的."""
        async with self._session() as session:
            stmt = select(TranscodeJob).where(col(TranscodeJob.origin) == origin, col(TranscodeJob.status).in_(LIVE))
            return list((await session.exec(stmt.order_by(col(TranscodeJob.id)))).all())

    async def transcode_state(self) -> TranscodeState:
        async with self._session() as session:
            return await session.get(TranscodeState, 1) or TranscodeState()

    async def set_transcode_state(self, *, paused: bool, stopped: str | None = None, error: str | None = None) -> None:
        async with self._write_session() as session:
            state = await session.get(TranscodeState, 1) or TranscodeState()
            state.paused, state.stopped, state.error = paused, stopped, error
            state.updated_at = datetime.now(UTC)
            session.add(state)
            await session.commit()

    async def library_copies(self, number: str, variant: str) -> list[MediaFile]:
        """片库里这部片的全部视频."""
        async with self._session() as session:
            film = select(Metadata.id).where(metadata_number_predicate(number), col(Metadata.variant) == variant)
            stmt = select(MediaFile).where(col(MediaFile.metadata_id).in_(film)).order_by(col(MediaFile.path))
            return list((await session.exec(stmt)).all())
