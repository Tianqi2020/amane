"""CLOUD115_SCAN / CLOUD115_APPLY (fork): 115 网盘的盘点与整理. 只经 ``/api/cloud115`` 的路由提交.

逻辑在 ``amane.cloud115`` (``scan`` / ``plan`` / ``apply``); 这里只做装配: 读登录信息、按当前设置建接口, 把报告翻成任务结果.
登录失效时, 设置里存了账号密码就先自动重新登录一次 (``password_login.relogin``); 仍不行才删掉会话文件, 界面随即提示重新登录.
"""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
from dataclasses import replace
from functools import partial
from typing import TYPE_CHECKING

import structlog

from ..cloud115 import retry_notice  # (fork)
from ..cloud115.api import StopReason
from ..cloud115.apply import Applier, ApplyReport
from ..cloud115.classify import Classifier, derive
from ..cloud115.guard import GuardedApi, read_only
from ..cloud115.layout import ArchiveLayout, film_facts
from ..cloud115.password_login import has_credentials, relogin
from ..cloud115.plan import FILM_CATEGORIES, LocatedFile, MovedAway, Plan, build_plan, locate, step_key, unseen_steps
from ..cloud115.restore import moved_away
from ..cloud115.rules import ensure_rules
from ..cloud115.scan import Scanner, ScanReport
from ..cloud115.scope import Scope
from ..cloud115.session_store import clear_session, load_session
from ..cloud115.versions import Versions
from ..cloud115.web_api import RETRY_WAITS, WebApi
from ..compilation.kinds import CompilationKind
from ..db.repos.cloud115 import library_key, with_folder_parts  # (fork)
from ..observability import get_task_id
from .models import Cloud115ApplyPayload, Cloud115ApplyResult, Cloud115ScanPayload, Cloud115ScanResult
from .protocol import TaskHandler, TaskResult

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping, Sequence
    from contextlib import AbstractAsyncContextManager
    from pathlib import Path

    from ..cloud115.api import Cloud115Api, Session
    from ..cloud115.plan import MoveStep
    from ..config import HotSettings
    from ..config.manager import Cloud115Config
    from ..db.repos.cloud115 import FileRow, LibraryFilm
    from ..db.repository import Repository
    from .hot_source import HotSource

logger = structlog.get_logger()

__all__ = [
    "Cloud115ApplyHandler",
    "Cloud115ApplyPayload",
    "Cloud115ApplyResult",
    "Cloud115ScanHandler",
    "Cloud115ScanPayload",
    "Cloud115ScanResult",
]

type Quiet = Callable[[], AbstractAsyncContextManager[None]]
"""请所有 115 传输先停下, 出来再接着做 (``cloud115.connection.ConnectionHub.quiet``)."""
type ApiFactory = Callable[[Session, Cloud115Config, Path], Cloud115Api]

STOP_TEXT: dict[StopReason, str] = {
    StopReason.NOT_LOGGED_IN: "还没登录 115: 请到「115 网盘」页登录",
    StopReason.LOGIN_LOST: "115 登录已失效 (被挤下线或过期): 请到「115 网盘」页重新登录, 之后接着做",
    StopReason.THROTTLED: "115 拒绝了请求 (风控或操作太频繁), 已停下: 过一段时间再来, 会接着做",
    StopReason.UNREACHABLE: "连不上 115, 已停下: 网络恢复后再来, 会接着做",
    StopReason.OUTSIDE_ARCHIVE: "想动归档外的东西, 已停 (请求没有发出)",
    StopReason.TOO_MANY_REJECTED: "连续多项被 115 拒绝, 已停下: 多半是接口或登录出了问题, 详见结果里的说明",
}
"""停下的原因给用户看的说明; 步数用完 (``LIMIT``) 不算失败, 不在这里."""

NO_SCOPE_TEXT = "还没选要整理的文件夹: 先在「115 网盘」页选好, 再盘点"


def build_web_api(
    session: Session,
    cfg: Cloud115Config,
    data_dir: Path,
    *,
    retry_waits: tuple[float, ...] = RETRY_WAITS,
    auto_relogin: bool = True,  # (fork, Q606) 读请求里不自动重新登录: 那会写 session.json
) -> Cloud115Api:
    async def again() -> Session:
        return await relogin(cfg, data_dir, session)

    return WebApi(
        session,
        list_api=cfg.list_api,
        gap=(cfg.request_gap_min_s, cfg.request_gap_max_s),
        proxy=cfg.proxy,
        relogin=again if auto_relogin and has_credentials(cfg) else None,
        retry_waits=retry_waits,
    )


def _scan_result(report: ScanReport) -> Cloud115ScanResult:
    return Cloud115ScanResult(
        scan_id=report.scan_id,
        finished=report.finished,
        dirs_listed=report.dirs_listed,
        entries_seen=report.entries_seen,
        vanished_dirs=report.vanished_dirs,
        removed=report.removed,
        stopped=report.stopped.value if report.stopped is not None else None,
    )


def _apply_result(report: ApplyReport, undo_batch: int | None) -> Cloud115ApplyResult:
    return Cloud115ApplyResult(
        batch=report.batch,
        undo_batch=undo_batch,
        total=report.total,
        steps=report.steps,
        deleted=report.deleted,
        moved=report.moved,
        copied=report.copied,
        renamed=report.renamed,
        dirs_created=report.dirs_created,
        dirs_removed=report.dirs_removed,
        restored=report.restored,
        skipped=report.skipped,
        failed=report.failed,
        remaining=report.remaining,
        stopped=report.stopped.value if report.stopped is not None else None,
        problems=list(report.problems),
        unseen=report.unseen,
        unseen_paths=list(report.unseen_paths),
    )


def _failure_text(stopped: StopReason | None, error: str | None) -> str | None:
    if stopped is None or stopped is StopReason.LIMIT:
        return None
    text = STOP_TEXT[stopped]
    return f"{text} ({error})" if error else text


class _Context:
    """两个处理器共用的装配: 存储、当前设置、登录信息所在的数据目录、接口工厂."""

    def __init__(
        self, repo: Repository, hot: HotSettings, data_dir: Path, hot_source: HotSource | None, api_factory: ApiFactory
    ) -> None:
        self.repo = repo
        self._hot = hot
        self.data_dir = data_dir
        self._hot_source = hot_source
        self.api_factory = api_factory

    def cfg(self) -> Cloud115Config:
        return self.hot().cloud115

    def hot(self) -> HotSettings:
        return self._hot_source.hot() if self._hot_source is not None else self._hot

    def forget_login(self, stopped: StopReason | None) -> None:
        if stopped is StopReason.LOGIN_LOST:
            clear_session(self.data_dir)
            logger.warning("cloud115 login lost, session cleared")


class Cloud115ScanHandler(TaskHandler[Cloud115ScanPayload, Cloud115ScanResult]):
    def __init__(
        self,
        repo: Repository,
        hot: HotSettings,
        *,
        data_dir: Path,
        hot_source: HotSource | None = None,
        api_factory: ApiFactory = build_web_api,
        quiet: Quiet = nullcontext,
    ) -> None:
        super().__init__(payload_t=Cloud115ScanPayload, result_t=Cloud115ScanResult)
        self._quiet = quiet
        self._ctx = _Context(repo, hot, data_dir, hot_source, api_factory)
        self._report: ScanReport | None = None

    async def handle(self, payload: Cloud115ScanPayload) -> TaskResult[Cloud115ScanResult]:
        async with self._quiet():
            return await self._scan()

    async def _scan(self) -> TaskResult[Cloud115ScanResult]:
        self._report = None
        session = load_session(self._ctx.data_dir)
        if session is None:
            result = Cloud115ScanResult(stopped=StopReason.NOT_LOGGED_IN.value)
            return TaskResult(False, result=result, error=STOP_TEXT[StopReason.NOT_LOGGED_IN])
        cfg = self._ctx.cfg()
        if not cfg.include_paths:
            return TaskResult(False, error=NO_SCOPE_TEXT)
        api = self._ctx.api_factory(session, cfg, self._ctx.data_dir)
        try:
            scanner = Scanner(
                api,
                self._ctx.repo,
                Classifier.from_config(cfg),
                scope=Scope.from_config(cfg),
                page_size=cfg.page_size,
                progress=self.report_progress,
            )
            self._report = scanner.report
            with retry_notice.reporting(self.report_progress):  # (fork)
                report = await scanner.run()
        finally:
            await api.close()
        self._ctx.forget_login(report.stopped)
        error = _failure_text(report.stopped, report.error)
        return TaskResult(error is None, result=_scan_result(report), error=error)

    def failure_result(self, payload: Cloud115ScanPayload) -> Cloud115ScanResult | None:
        """取消或崩溃时留下已列的部分 (每列完一个目录就已落库, 下次接着列)."""
        return _scan_result(self._report) if self._report is not None else None


class Cloud115ApplyHandler(TaskHandler[Cloud115ApplyPayload, Cloud115ApplyResult]):
    def __init__(
        self,
        repo: Repository,
        hot: HotSettings,
        *,
        data_dir: Path,
        hot_source: HotSource | None = None,
        api_factory: ApiFactory = build_web_api,
        batch_id: Callable[[], int | None] = get_task_id,
        quiet: Quiet = nullcontext,
    ) -> None:
        super().__init__(payload_t=Cloud115ApplyPayload, result_t=Cloud115ApplyResult)
        self._quiet = quiet
        self._ctx = _Context(repo, hot, data_dir, hot_source, api_factory)
        self._batch_id = batch_id
        self._report: ApplyReport | None = None
        self._undo_batch: int | None = None

    async def handle(self, payload: Cloud115ApplyPayload) -> TaskResult[Cloud115ApplyResult]:
        async with self._quiet():
            with retry_notice.reporting(self.report_progress):  # (fork)
                return await self._apply(payload)

    async def _apply(self, payload: Cloud115ApplyPayload) -> TaskResult[Cloud115ApplyResult]:
        self._report = None
        self._undo_batch = payload.undo_batch
        batch = self._batch_id()
        if batch is None:
            return TaskResult(False, error="整理必须作为任务运行 (批次号取任务 id)")
        session = load_session(self._ctx.data_dir)
        if session is None:
            result = Cloud115ApplyResult(batch=batch, stopped=StopReason.NOT_LOGGED_IN.value)
            return TaskResult(False, result=result, error=STOP_TEXT[StopReason.NOT_LOGGED_IN])
        latest = await self._ctx.repo.cloud115_latest_scan()
        if latest is None or latest.id is None:
            return TaskResult(False, error="还没盘点过 115: 先点「盘点」把网盘列一遍")
        if payload.undo_batch is None and not latest.completed:
            return TaskResult(False, error="盘点还没做完: 先把盘点做完再整理 (清单按盘点结果算)")
        cfg = self._ctx.cfg()
        if payload.undo_batch is None and payload.archive_mode != cfg.archive_mode:
            return TaskResult(False, error="提交这个任务以后归档方式改过 (或任务里没记), 没有执行: 请看过清单重新提交")
        if payload.undo_batch is None and payload.seen is None:
            return TaskResult(False, error="任务里没记提交时看到的清单, 没有执行: 请看过清单重新提交")
        classifier = Classifier.from_config(cfg)
        scope = Scope.from_config(cfg)
        inner = self._ctx.api_factory(session, cfg, self._ctx.data_dir)
        api = GuardedApi(inner, self._ctx.repo, self._ctx.cfg)
        try:
            applier = Applier(
                api,
                self._ctx.repo,
                classifier,
                batch=batch,
                scan_id=latest.id,
                scope=scope,
                step_limit=None if payload.until_done else cfg.ops_per_run,  # 重跑时打断之前的步数也在内
                page_size=cfg.page_size,
                progress=self.report_progress,
                read_only=partial(read_only, cfg),
            )
            self._report = applier.report
            if payload.undo_batch is not None:
                task = await self._ctx.repo.get_task(batch)
                report = await applier.undo(payload.undo_batch, since=task.created_at if task else None)
            elif not await applier.recover():
                report = applier.report
            else:
                await ensure_rules(self._ctx.repo, classifier, latest.rules_fp)
                plan = await current_plan(
                    self._ctx.repo,
                    cfg,
                    await self._ctx.repo.cloud115_library_films(),
                    self._ctx.hot().compilation.folder_kinds,
                )
                deletes, moves = plan.selected(set(payload.kinds))
                seen = set(payload.seen or ())
                deletes, new_deletes = unseen_steps(deletes, seen)
                _, new_moves = unseen_steps(moves, seen)
                unfinished = {id(step) for step in await _seen_copies(self._ctx.repo, new_moves, seen)}
                new_moves = [step for step in new_moves if id(step) not in unfinished]
                extra = {id(step) for step in new_moves}
                moves = [step for step in moves if id(step) not in extra]
                applier.report.left_unseen([step.file.path for step in [*new_deletes, *new_moves]])
                report = await applier.run(deletes, moves)
        finally:
            await api.close()
        self._ctx.forget_login(report.stopped)
        error = report.refused or _failure_text(report.stopped, report.error)
        if error is None and report.unreturned:
            first = next((text for text in report.problems if "没搬回" in text), "")
            error = f"撤销没做完: {report.unreturned} 步没搬回. {first}".strip()
        return TaskResult(error is None, result=_apply_result(report, payload.undo_batch), error=error)

    def failure_result(self, payload: Cloud115ApplyPayload) -> Cloud115ApplyResult | None:
        """取消或崩溃时留下已做的部分 (每一步都已记进操作记录, 可撤销)."""
        return _apply_result(self._report, self._undo_batch) if self._report is not None else None


async def _seen_copies(repo: Repository, steps: Sequence[MoveStep], seen: Collection[str]) -> list[MoveStep]:
    """看过的复制做完了、还没改名就被打断的: 给那一份复制品改名是把看过的那一项做完, 不算多出来的.

    要有做成的复制记录指向这个文件和同一个目标, 而且按记录拼回的原来那一步在 ``seen`` 里.
    """
    if not steps:
        return []
    files = {(row.parent_id, row.name): row for row in await repo.cloud115_files()}
    found: list[MoveStep] = []
    for step in steps:
        for op in await repo.cloud115_done_copies(step.file.id):
            if (op.reason, op.path_after, op.size, op.sha1) != (
                step.kind.value,
                step.target_path,
                step.file.size,
                step.file.sha1,
            ):
                continue
            source = files.get((op.parent_before or "", op.name_before or ""))
            if source is None:
                continue
            original = replace(step, file=source, copy=True)
            if step_key(original) in seen:
                found.append(step)
                break
    return found


async def current_plan(
    repo: Repository,
    cfg: Cloud115Config,
    films: Mapping[str, Sequence[LibraryFilm]],
    compilation_kinds: Collection[CompilationKind] = tuple(CompilationKind),
) -> Plan:
    """按当时的索引、设置与片库算整理清单 (预览与执行共用; 文件多时要算几秒, 放到线程里)."""
    classifier = Classifier.from_config(cfg)
    rows = indexed = await repo.cloud115_files()
    latest = await repo.cloud115_latest_scan()
    if latest is not None and latest.rules_fp != classifier.fingerprint:
        rows = await asyncio.to_thread(_reclassified, rows, classifier)  # (fork) 索引还没按新规则写回: 只在内存里算
    scope = Scope.from_config(cfg)
    away = await moved_away(repo, scope, indexed) if cfg.archive_mode == "copy" else MovedAway({}, {})
    return await asyncio.to_thread(
        build_plan,
        rows,
        classifier,
        scope=scope,
        copying=cfg.archive_mode == "copy",
        only_copy=away.only_copy,
        restoring=away.restoring,
        replaced=await repo.cloud115_replaced_contents(),
        layout=ArchiveLayout.from_config(cfg),
        versions=Versions.from_config(cfg),
        marks=await repo.cloud115_marks(),
        packed=await repo.cloud115_packed_copies(),
        films=film_facts(
            films,
            await repo.cloud115_vr_films(),
            await repo.cloud115_listed_works(compilation_kinds),
            await repo.compilations_apart(compilation_kinds),
            set(await repo.discard_candidates()),
        ),
    )


def _reclassified(rows: Sequence[FileRow], classifier: Classifier) -> list[FileRow]:
    """(fork) 按新规则重算分类与番号, 返回副本 (口径同 ``cloud115_reclassify``)."""
    out: list[FileRow] = []
    for row in rows:
        folders = [part for part in row.path.split("/")[1:-1] if part]
        found = derive(classifier, row.name, row.size, is_dir=row.is_dir, folders=folders)
        number = row.manual_number if row.manual_number is not None else found.number
        out.append(
            replace(
                row,
                category=found.category,
                number=found.number,
                number_from=found.number_from,
                cd=found.cd,
                match_key=library_key(number) if number else None,
            )
        )
    return with_folder_parts(out)


async def located_films(repo: Repository, cfg: Cloud115Config) -> list[LocatedFile]:
    """范围里的视频与压缩包, 连同归档前的位置与认出的版本."""
    scope, versions, marks = Scope.from_config(cfg), Versions.from_config(cfg), await repo.cloud115_marks()
    rows = await repo.cloud115_files()

    def located() -> list[LocatedFile]:
        return [
            locate(row, marks.get(row.id), scope, versions)
            for row in rows
            if row.category in FILM_CATEGORIES and scope.covers(row.path)
        ]

    return await asyncio.to_thread(located)
