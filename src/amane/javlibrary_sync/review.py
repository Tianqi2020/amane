"""差异审批: 把账号快照与本地三种状态对出差异, 执行用户的决定 (用户 12-28). 不联网.

本地状态:

- 拥有: 有在库视频, 或有资料且 115 上有云端数据 (``LibraryFilm.owned``)
- 看过: ``watch_marks`` 里任一来源 (Emby / JavLibrary)
- 想要: 下载列表里进行中的请求

本地动作当场做; 账号上的「已拥有」「看过了」排进待办由 JAVLIBRARY_SYNC 写, 「想要」走加入下载的单部写入状态机.
"""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import structlog

from ..db.repos.downloads import (
    JL_NONE,
    JL_PENDING_ADD,
    JL_PENDING_REMOVE,
    JL_PREEXISTING,
    JL_REMOVED,
    JL_WRITING,
    STATUS_ACTIVE,
    STATUS_CANCELED,
    DownloadRow,
)
from ..db.repos.javlibrary_diff import DECISION_DONE, DECISION_FAILED, DECISION_PENDING, DECISION_SKIPPED
from .codes import fold_key, number_key
from .diffs import ALLOWED, CLOUD_WRITES, DiffAction, DiffCategory, DiffSubject, Marks, categories
from .evidence import DeletedArchive
from .plan import StateKind

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Sequence

    from ..db.repos import DecisionRow, RemoteRow
    from ..db.repository import Repository
    from ..downloads.service import DownloadService
    from .plan import LibraryFilm

logger = structlog.get_logger()

SOURCE = "javlibrary"
"""从差异里加进下载列表的请求来源."""

NOTE_METADATA_ONLY = "metadata_only"
NOTE_DISCARDED = "discarded"
NOTE_PACK_UPLOADED = "pack_uploaded"
NOTE_DELETED_MARKED = "deleted_marked"
NOTE_LEDGER_WRITTEN = "ledger_written"
NOTE_WATCHED_EMBY = "watched_from_emby"
"""本地的看过来自 Emby 的观看记录: 随 Emby 变, 这里清不掉."""


@dataclass(frozen=True, slots=True)
class DiffRow:
    number: str
    category: DiffCategory
    local: Marks
    cloud: Marks
    title: str | None = None
    video_code: str | None = None
    notes: tuple[str, ...] = ()
    skipped: bool = False
    request_number: str | None = None
    """下载请求行自己的番号 (写法可能和影片番号差一个短横线); 改请求用它, 没有请求行为 ``None``."""
    watched_from_emby: bool = False


@dataclass(slots=True)
class Review:
    read_at: datetime | None
    """账号清单最后一次完整读完的时间; ``None`` = 还没读过, 没有差异可比."""
    rows: list[DiffRow] = field(default_factory=list)
    local: LocalState | None = None
    """补片名与辅助信息用 (``with_details``)."""


@dataclass(slots=True)
class LocalState:
    films: dict[str, LibraryFilm]
    """键是 ``fold_key``."""
    watched: dict[str, str]
    """看过的番号: ``fold_key`` -> 番号."""
    requests: dict[str, DownloadRow]
    """全部下载请求 (不论状态): ``fold_key`` -> 行; 同一键优先进行中的."""
    watched_emby: frozenset[str] = frozenset()

    def marks(self, folded: str) -> Marks:
        film = self.films.get(folded)
        request = self.requests.get(folded)
        return Marks(
            owned=film is not None and film.owned,
            watched=folded in self.watched,
            wanted=request is not None and request.status == STATUS_ACTIVE,
        )


async def local_state(repo: Repository) -> LocalState:
    view = await repo.javlibrary_library_view()
    films = {fold_key(key): film for key, film in view.films.items()}
    marks = await repo.watch_marks()
    watched = {fold_key(m.number): m.number for m in marks if m.from_emby or m.javlibrary_at}
    emby = frozenset(fold_key(m.number) for m in marks if m.from_emby)
    requests: dict[str, DownloadRow] = {}
    for row in await repo.download_list():
        folded = fold_key(row.number)
        if folded not in requests or row.status == STATUS_ACTIVE:
            requests[folded] = row
    return LocalState(films=films, watched=watched, requests=requests, watched_emby=emby)


@dataclass(frozen=True, slots=True)
class _Decided:
    pending: frozenset[tuple[str, str]]
    skipped: frozenset[tuple[str, str]]
    wanted_here: frozenset[str]
    """选过「加进本地想要」(云端拥有不动) 的番号."""


def _decided(decisions: Sequence[DecisionRow]) -> _Decided:
    pending: set[tuple[str, str]] = set()
    skipped: set[tuple[str, str]] = set()
    wanted: set[str] = set()
    for item in decisions:
        key = (fold_key(item.number), item.category)
        if item.status == DECISION_PENDING:
            pending.add(key)
        elif item.status == DECISION_SKIPPED:
            skipped.add(key)
        elif item.status == DECISION_DONE and item.action == DiffAction.WANT:
            wanted.add(key[0])
    return _Decided(frozenset(pending), frozenset(skipped), frozenset(wanted))


async def review(
    repo: Repository,
    *,
    include_skipped: bool = False,
    details: bool = True,
    archive: DeletedArchive | None = None,
) -> Review:
    """当前的差异 (按类别、番号排序). 待执行的不列; 忽略过的只在 ``include_skipped`` 时列出并标记.

    ``details`` 为假时不取片名与辅助信息 (只要条数或先分页的调用方, 之后对要显示的行调 ``with_details``)."""
    read_at = await repo.javlibrary_remote_read_at()
    if read_at is None:
        return Review(read_at=None)
    remote: dict[str, RemoteRow] = {fold_key(r.number): r for r in await repo.javlibrary_remote_rows()}
    local = await local_state(repo)
    decided = _decided(await repo.javlibrary_decisions())
    owned = {folded for folded, film in local.films.items() if film.owned}
    active = {folded for folded, row in local.requests.items() if row.status == STATUS_ACTIVE}
    found: list[tuple[str, DiffCategory, DiffSubject, bool]] = []
    for folded in owned | set(remote) | set(local.watched) | active:
        cloud_row = remote.get(folded)
        request = local.requests.get(folded)
        film = local.films.get(folded)
        number = (
            film.number
            if film is not None
            else cloud_row.number
            if cloud_row is not None
            else request.number
            if request is not None
            else local.watched[folded]
        )
        subject = DiffSubject(
            number=number,
            local=local.marks(folded),
            cloud=Marks(cloud_row.owned, cloud_row.watched, cloud_row.wanted) if cloud_row else Marks(),
            request_active=folded in active,
            jl_state=request.jl_state if request is not None else None,
        )
        for category in categories(subject):
            key = (folded, category.value)
            if key in decided.pending:
                continue
            # 选过「加进本地想要、云端拥有不动」且还在想要里: 这两类是用户自己定的结果, 不再问
            if (
                folded in decided.wanted_here
                and folded in active
                and category in {DiffCategory.OWNED_CLOUD_ONLY, DiffCategory.WANTED_LOCAL_ONLY}
            ):
                continue
            skipped = key in decided.skipped
            if skipped and not include_skipped:
                continue
            found.append((folded, category, subject, skipped))
    order = {category: index for index, category in enumerate(DiffCategory)}
    found.sort(key=lambda item: (order[item[1]], item[2].number))
    rows: list[DiffRow] = []
    for folded, category, subject, skipped in found:
        film = local.films.get(folded)
        cloud_row = remote.get(folded)
        request = local.requests.get(folded)
        rows.append(
            DiffRow(
                number=subject.number,
                category=category,
                local=subject.local,
                cloud=subject.cloud,
                video_code=(cloud_row.video_code if cloud_row else None) or (film.video_code if film else None),
                skipped=skipped,
                watched_from_emby=folded in local.watched_emby,
                request_number=request.number if request is not None else None,
            )
        )
    result = Review(read_at=read_at, rows=rows, local=local)
    if details:
        result.rows = await with_details(repo, local, rows, archive=archive)
    return result


async def with_details(
    repo: Repository, local: LocalState, rows: Sequence[DiffRow], *, archive: DeletedArchive | None = None
) -> list[DiffRow]:
    """给这些行补片名与辅助信息."""
    if not rows:
        return []
    folded = [fold_key(row.number) for row in rows]
    notes = await _Notes.load(repo, local, folded, archive or DeletedArchive())
    titles = await repo.download_titles([row.number for row in rows])
    out: list[DiffRow] = []
    for key, row in zip(folded, rows, strict=True):
        film = local.films.get(key)
        title = (film.title if film is not None else None) or titles.get(number_key(row.number))
        out.append(replace(row, title=title, notes=notes.of(key)))
    return out


@dataclass(slots=True)
class _Notes:
    local: LocalState
    packs: set[str]
    ledger_owned: set[str]
    ledger_written: set[str]
    deleted: set[str]

    @classmethod
    async def load(cls, repo: Repository, local: LocalState, keys: Collection[str], archive: DeletedArchive) -> _Notes:
        ledger = await repo.javlibrary_ledger()
        owned = {fold_key(k) for k, row in ledger.items() if row.owned}
        written = {fold_key(k) for k, row in ledger.items() if row.owned is not None or row.watched is not None}
        # 删除归档只在确有「账本里标过已拥有、片库里没了」的候选时才读
        candidates = any(k in owned and k not in local.films for k in keys)
        deleted = {fold_key(n) for n in await asyncio.to_thread(archive.numbers)} if candidates else set()
        packs = {fold_key(n) for n in await repo.javlibrary_uploaded_pack_numbers()}
        return cls(local, packs, owned, written, deleted)

    def of(self, folded: str) -> tuple[str, ...]:
        film = self.local.films.get(folded)
        notes: list[str] = []
        if film is not None and not film.owned:
            notes.append(NOTE_METADATA_ONLY)
        if film is not None and film.discarded:
            notes.append(NOTE_DISCARDED)
        if folded in self.packs:
            notes.append(NOTE_PACK_UPLOADED)
        if film is None and folded in self.ledger_owned and folded in self.deleted:
            notes.append(NOTE_DELETED_MARKED)
        if folded in self.ledger_written:
            notes.append(NOTE_LEDGER_WRITTEN)
        if folded in self.local.watched_emby:
            notes.append(NOTE_WATCHED_EMBY)
        return tuple(notes)


# --- 决定 ---


class StaleDiffs(Exception):
    """(fork) 整类 / 全部决定时, 这个范围里的差异和用户看到的那份不一样了."""


def snapshot(rows: Iterable[DiffRow], category: DiffCategory | None = None) -> str:
    """(fork) 批量决定的清单版本: ``category`` (空 = 全部) 里没忽略过的差异是哪些 (类别 + 番号), 以及各自能选的动作
    有没有因来源变少 (Emby 来源的看过清不掉, 来源变了清单也算变了)."""
    keys = sorted(
        f"{row.category.value}\t{fold_key(row.number)}\t{int(actions_for(row) == ALLOWED[row.category])}"
        for row in rows
        if not row.skipped and (category is None or row.category is category)
    )
    return hashlib.sha256("\n".join(keys).encode()).hexdigest()[:16]


@dataclass(frozen=True, slots=True)
class AccountWrites:
    """「全部 + 同步到账号」会在账号上加、撤的部数 (界面二次确认用). 账号上的「已拥有」只会加, 不会撤."""

    owned_add: int = 0
    watched_add: int = 0
    wanted_add: int = 0
    watched_remove: int = 0
    wanted_remove: int = 0


def actions_for(row: DiffRow) -> frozenset[DiffAction]:
    """这一行能选的动作."""
    if row.category is DiffCategory.WATCHED_LOCAL_ONLY and row.watched_from_emby:
        return ALLOWED[row.category] - {DiffAction.TO_LOCAL}
    return ALLOWED[row.category]


def _in_everything(row: DiffRow, action: DiffAction) -> bool:
    """「全部」带不带这一行: 撤账号的「已拥有」要逐条或整类明确选."""
    return not (action is DiffAction.TO_CLOUD and row.category is DiffCategory.OWNED_CLOUD_ONLY)


def sync_all_writes(rows: Iterable[DiffRow]) -> AccountWrites:
    """``rows`` 是当前差异; 忽略过的不算 (「全部」不带它们). 按番号计, 同一部落在两类里只数一次."""
    found: dict[tuple[StateKind, bool], set[str]] = {}
    for row in rows:
        if (
            row.skipped
            or DiffAction.TO_CLOUD not in ALLOWED[row.category]
            or not _in_everything(row, DiffAction.TO_CLOUD)
        ):
            continue
        writes: list[tuple[StateKind, bool]] = []
        write = CLOUD_WRITES.get((row.category, DiffAction.TO_CLOUD))
        if write is not None and not (row.category is DiffCategory.WANTED_CLOUD_OWNED and row.cloud.owned):
            writes.append(write)
        if row.category in {DiffCategory.WANTED_CLOUD_ONLY, DiffCategory.WANTED_CLOUD_OWNED}:
            writes.append((StateKind.WANTED, False))
        elif row.category is DiffCategory.WANTED_LOCAL_ONLY:
            writes.append((StateKind.WANTED, True))
        for key in writes:
            found.setdefault(key, set()).add(fold_key(row.number))

    def size(kind: StateKind, add: bool) -> int:
        return len(found.get((kind, add), ()))

    return AccountWrites(
        owned_add=size(StateKind.OWNED, True),
        watched_add=size(StateKind.WATCHED, True),
        wanted_add=size(StateKind.WANTED, True),
        watched_remove=size(StateKind.WATCHED, False),
        wanted_remove=size(StateKind.WANTED, False),
    )


@dataclass(frozen=True, slots=True)
class DecisionResult:
    batch_id: str | None = None
    recorded: int = 0
    pending: int = 0
    """排进待办、等同步任务写账号的条数."""
    not_applicable: int = 0
    """选中的里这个动作用不上、或现在已经不是差异的条数."""


async def decide(
    repo: Repository,
    downloads: DownloadService,
    action: DiffAction,
    *,
    items: Sequence[tuple[str, DiffCategory]] | None = None,
    category: DiffCategory | None = None,
    seen: str | None = None,
) -> DecisionResult:
    """``items`` (逐条) / ``category`` (整类) / 都不给 (全部). 同一批记同一个 ``batch_id``.

    (fork) 整类与全部要带 ``seen`` (``snapshot``): 范围里的差异和用户看到的不一样时抛 ``StaleDiffs``, 什么都不做.

    「全部 + 同步到账号」不带上 ``owned_cloud_only``: 撤账号的「已拥有」要逐条或整类明确选."""
    current = (await review(repo, details=False)).rows
    if items is None and seen != snapshot(current, category):
        raise StaleDiffs
    missing = 0
    if items is not None:
        wanted_keys = {(fold_key(number), kind) for number, kind in items}
        current = [r for r in current if (fold_key(r.number), r.category) in wanted_keys]
        missing = len(wanted_keys) - len(current)
    elif category is not None:
        current = [r for r in current if r.category is category]
    everything = items is None and category is None
    chosen = [r for r in current if action in actions_for(r) and (not everything or _in_everything(r, action))]
    not_applicable = missing + len(current) - len(chosen)
    if not chosen:
        return DecisionResult(not_applicable=not_applicable)
    now = datetime.now(UTC)
    batch_id = uuid.uuid4().hex
    outcomes = await _apply(repo, downloads, action, chosen, now)
    await repo.javlibrary_decisions_add(
        batch_id,
        [
            (row.number, row.category.value, action.value, status)
            for row, (status, _) in zip(chosen, outcomes, strict=True)
        ],
        now,
        errors={
            (row.number, row.category.value): error for row, (_, error) in zip(chosen, outcomes, strict=True) if error
        },
    )
    pending = sum(1 for status, _ in outcomes if status == DECISION_PENDING)
    logger.info("javlibrary decisions", action=action.value, count=len(chosen), pending=pending)
    return DecisionResult(batch_id, len(chosen), pending, not_applicable)


NO_REQUEST = "no_request"
"""要改的下载请求行不在了, 或正在写账号: 什么都没做, 决定记失败."""


def _request_key(row: DiffRow) -> str:
    return row.request_number or row.number


async def _apply(
    repo: Repository, downloads: DownloadService, action: DiffAction, rows: list[DiffRow], now: datetime
) -> list[tuple[str, str | None]]:
    """当场做本地动作与想要的排队; 返回每行决定的 (状态, 失败原因)."""
    if action is DiffAction.IGNORE:
        return [(DECISION_SKIPPED, None)] * len(rows)
    if action is DiffAction.WANT:
        # 只加本地想要并预先刮削, 账号上什么都不写
        await downloads.add([_request_key(r) for r in rows], SOURCE, jl_override=JL_NONE)
        return [(DECISION_DONE, None)] * len(rows)
    by_category: dict[DiffCategory, list[DiffRow]] = {}
    for row in rows:
        by_category.setdefault(row.category, []).append(row)
    failed: set[tuple[str, DiffCategory]] = set()
    for category, group in by_category.items():
        match category, action:
            case DiffCategory.WATCHED_LOCAL_ONLY, DiffAction.TO_LOCAL:
                await repo.watch_marks_clear_javlibrary([r.number for r in group])
            case DiffCategory.WATCHED_CLOUD_ONLY, DiffAction.TO_LOCAL:
                await repo.watch_marks_set_javlibrary([r.number for r in group])
            case DiffCategory.WANTED_CLOUD_ONLY, DiffAction.TO_LOCAL:
                # 账号上本来就想要: 记 preexisting, 不重写
                await downloads.add([_request_key(r) for r in group], SOURCE, jl_override=JL_PREEXISTING)
            case ((DiffCategory.WANTED_CLOUD_ONLY | DiffCategory.WANTED_CLOUD_OWNED), DiffAction.TO_CLOUD):
                for row in group:
                    if not await _queue_want_removal(repo, row, now):
                        failed.add((row.number, category))
            case DiffCategory.WANTED_LOCAL_ONLY, DiffAction.TO_CLOUD:
                for row in group:
                    updated = await repo.download_update(
                        _request_key(row),
                        now,
                        expect_jl=_NOT_WRITING,
                        jl_state=JL_PENDING_ADD,
                        jl_intent=None,
                        jl_attempts=0,
                        jl_error=None,
                        jl_next_at=None,
                    )
                    if updated is None:
                        failed.add((row.number, category))
            case DiffCategory.WANTED_LOCAL_ONLY, DiffAction.TO_LOCAL:
                # 账号上本来就没有: 先把状态置成已撤, 取消时就不会再排账号写入
                cancel: list[str] = []
                for row in group:
                    key = _request_key(row)
                    if await repo.download_update(key, now, expect_jl=_NOT_WRITING, jl_state=JL_REMOVED) is None:
                        failed.add((row.number, category))
                    else:
                        cancel.append(key)
                await downloads.cancel(cancel)
            case _:
                pass
    out: list[tuple[str, str | None]] = []
    for r in rows:
        if (r.number, r.category) in failed:
            out.append((DECISION_FAILED, NO_REQUEST))
        elif (r.category, action) in CLOUD_WRITES and not (
            r.category is DiffCategory.WANTED_CLOUD_OWNED and r.cloud.owned
        ):
            out.append((DECISION_PENDING, None))
        else:
            out.append((DECISION_DONE, None))
    return out


_NOT_WRITING = frozenset(
    {"none", "pending_add", "added", "preexisting", "pending_remove", "removed", "not_on_site", "failed"}
)


async def _queue_want_removal(repo: Repository, row: DiffRow, now: datetime) -> bool:
    """排一次「撤掉账号上的想要」(走加入下载的单部写入). 没有请求行就建一个已取消的. 排不上 (正在写) 返回假."""
    key = _request_key(row)
    existing = await repo.download_get(key)
    if existing is None:
        return await repo.download_replace(
            DownloadRow(
                number=number_key(key),
                status=STATUS_CANCELED,
                source=SOURCE,
                jl_state=JL_PENDING_REMOVE,
                jl_video_code=row.video_code,
                created_at=now,
                canceled_at=now,
            ),
            now,
            None,
        )
    if existing.jl_state == JL_WRITING:
        return False
    updated = await repo.download_update(
        key,
        now,
        expect_jl=_NOT_WRITING,
        jl_state=JL_PENDING_REMOVE,
        jl_intent=None,
        jl_attempts=0,
        jl_error=None,
        jl_next_at=None,
    )
    return updated is not None
