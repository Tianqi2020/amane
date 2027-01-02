"""115 网盘整理 (fork): 账号密码与扫码登录、盘点、文件索引、整理清单预览、执行与撤销、影片详情的「115 原档」.

登录不经任务: 账号密码取自设置 (请求与应答都不带它们); 扫码由前端轮询 ``/login/status``. 得到的 cookie 写进数据目录的会话文件. 盘点与整理都是任务 (CLOUD115_SCAN / CLOUD115_APPLY).
清单预览与执行用同一个 ``handlers.cloud115.current_plan``; 执行时按当时的索引重算, 只做提交时用户看到过的项.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated

import structlog
from fastapi import APIRouter, HTTPException, Query, Response

from ...cloud115.api import (
    Cloud115Error,
    Cloud115QrStatus,
    LoginLost,
    QrToken,
    Rejected,
    Session,
    TwoStepNeeded,
)
from ...cloud115.classify import Cloud115Category, JunkRule, match_key
from ...cloud115.jobs.copies import one_of_each
from ...cloud115.password_login import has_credentials, password_login, send_sms, sms_login
from ...cloud115.plan import FILM_CATEGORIES, Cloud115PlanKind, DeleteStep, Plan, locate, seen_digest
from ...cloud115.scan import list_all
from ...cloud115.scope import Scope
from ...cloud115.session_store import clear_session, load_session, save_session
from ...cloud115.source_folders import source_folders
from ...cloud115.staging import delete_staging_orphans, staging_orphans
from ...cloud115.versions import Versions
from ...cloud115.web_api import new_http, qr_image, qr_login, qr_status, qr_token
from ...db import TaskStatus
from ...db.cloud115_models import SCAN_PAUSED, Cloud115OpKind, Cloud115OpReason, Cloud115OpStatus
from ...db.cloud115_sort import (
    Cloud115BatchSortField,
    Cloud115FileSortField,
    Cloud115PlanSortField,
    Cloud115SourceSortField,
)
from ...db.models import SortOrder, TaskType
from ...db.repos.cloud115 import ROOT_ID, BatchSummary, FileMark, FileQuery, FileRow, LibraryFilm, child_path
from ...handlers import Cloud115ApplyPayload, Cloud115ApplyResult, Cloud115ScanPayload, Cloud115ScanResult
from ...handlers.cloud115 import NO_SCOPE_TEXT, build_web_api, current_plan, located_films
from ...handlers.cloud115_stale import STALE_APPLY_ALERT
from ...scheduler.interactive import interactive_priority  # (fork) 交互任务提档
from ..cloud115_table_sort import sort_plan, sort_sources
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..models.cloud115 import (
    Cloud115Account,
    Cloud115ApplyRequest,
    Cloud115BatchDetail,
    Cloud115BatchItem,
    Cloud115BatchPage,
    Cloud115CategoryTotal,
    Cloud115FileAnnotation,
    Cloud115FileItem,
    Cloud115FilePage,
    Cloud115Folder,
    Cloud115LastApply,
    Cloud115LastScan,
    Cloud115Login,
    Cloud115MovieOriginals,
    Cloud115NumberOriginals,
    Cloud115OpItem,
    Cloud115OriginalsRequest,
    Cloud115PasswordLogin,
    Cloud115PasswordState,
    Cloud115PlanItem,
    Cloud115PlanPreview,
    Cloud115PlanReason,
    Cloud115PlanView,
    Cloud115QrConfirm,
    Cloud115QrState,
    Cloud115QrToken,
    Cloud115ScanInfo,
    Cloud115ScanRequest,
    Cloud115ScanStopRequest,
    Cloud115SmsRequest,
    Cloud115SourceFolder,
    Cloud115Sources,
    Cloud115StagingDeleted,
    Cloud115StagingDeleteRequest,
    Cloud115StagingOrphan,
    Cloud115StagingOrphans,
    Cloud115Status,
    Cloud115TaskSubmitted,
    Cloud115VersionChoice,
)
from ..models.tasks import TaskBatchAction
from ..support.queued_held import queued_held
from ..support.task_batch import execute_task_batch

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from ...app.runtime import AppRuntime
    from ...cloud115.api import Cloud115Api
    from ...config import ConfigManager
    from ...db import Repository

logger = structlog.get_logger()

router = APIRouter(prefix="/cloud115", tags=["cloud115"])

_ACTIVE = (TaskStatus.QUEUED, TaskStatus.RUNNING)


_STOP_WAIT_S = 20.0
"""停盘点时等正在列的那个文件夹收尾的上限; 一次请求的间隔加应答通常几秒."""
_STOP_POLL_S = 0.1
_FOLDER_URL = "https://115.com/?cid={cid}&offset=0&mode=wangpan"


def folder_url(folder_id: str) -> str:
    """在 115 网页上打开这个文件夹."""
    return _FOLDER_URL.format(cid=folder_id)


def _login(config: ConfigDep) -> Cloud115Login | None:
    session = load_session(config.cold.data_dir)
    if session is None:
        return None
    return Cloud115Login(
        user_id=session.user_id, user_name=session.user_name, app=session.app, logged_in_at=session.logged_in_at
    )


@dataclass(frozen=True, slots=True)
class _Lookup:
    """把索引里的行翻成界面条目要查的."""

    films: dict[str, list[LibraryFilm]]
    scope: Scope
    versions: Versions
    marks: dict[str, FileMark]
    checked: set[str]
    """重新打包时核实过内容的新包."""


async def _lookup(repo: RepoDep, config: ConfigDep, rows: list[FileRow] | None = None) -> _Lookup:
    """``rows`` 是要翻的行; 不传时按全部准备."""
    cfg = config.hot.cloud115
    return _Lookup(
        films=await repo.cloud115_library_films(),
        scope=Scope.from_config(cfg),
        versions=Versions.from_config(cfg),
        marks=await repo.cloud115_marks({row.id for row in rows} if rows is not None else None),
        checked=await repo.cloud115_checked_packs({row.id for row in rows}) if rows is not None else set(),
    )


def _item(row: FileRow, lookup: _Lookup) -> Cloud115FileItem:
    mark = lookup.marks.get(row.id)
    located = locate(row, mark, lookup.scope, lookup.versions)
    is_film = row.category in FILM_CATEGORIES
    return Cloud115FileItem(
        id=row.id,
        parent_id=row.parent_id,
        name=row.name,
        path=row.path,
        is_dir=row.is_dir,
        size=row.size,
        sha1=row.sha1,
        duration_s=row.duration_s,
        definition=row.definition,
        uploaded_at=row.uploaded_at,
        category=Cloud115Category(row.category),
        number=row.effective_number,
        recognized=row.number,
        number_from=row.number_from,
        manual=row.manual_number is not None,
        not_film=row.manual_number == "",
        cd=row.cd,
        hold=row.hold,
        verified=located.verified,
        checked=row.id in lookup.checked,
        version=located.version.folder if is_film and located.version is not None else None,
        picked_version=mark.version if mark is not None else None,
        origin=located.origin if located.origin != row.path else None,
        metadata_ids=[film.metadata_id for film in lookup.films.get(row.match_key or "", [])],
        folder_url=folder_url(row.parent_id),
    )


def _trust(item: Cloud115FileItem) -> int:
    """排序用: 已核实的在最前, 来源可信的其次."""
    return 0 if item.checked else 1 if item.verified else 2


@router.get("/status")
async def cloud115_status(repo: RepoDep, config: ConfigDep, runtime: RuntimeDep) -> Cloud115Status:
    return await runtime.cloud115_status.run(lambda: _status(repo, config, runtime))


async def _status(repo: Repository, config: ConfigManager, runtime: AppRuntime) -> Cloud115Status:
    cfg = config.hot.cloud115
    latest = await repo.cloud115_latest_scan()
    finished = await repo.cloud115_latest_scan(finished=True)
    active = await repo.find_tasks(statuses=_ACTIVE, task_types=[TaskType.CLOUD115_SCAN, TaskType.CLOUD115_APPLY])
    once = Scope.from_config(cfg).archive if cfg.archive_mode == "copy" else None
    totals = await repo.cloud115_category_totals(once_under=once)
    video_keys = await repo.cloud115_keys(Cloud115Category.VIDEO.value, once_under=once)
    packed_keys = await repo.cloud115_keys(Cloud115Category.ARCHIVE.value)
    unrecognized = video_keys.pop(None, 0)
    films = await repo.cloud115_library_films()
    in_library = {key: count for key, count in video_keys.items() if key in films}
    last_scan = await repo.list_tasks(task_types=[TaskType.CLOUD115_SCAN], limit=1)
    last_apply = await repo.list_tasks(task_types=[TaskType.CLOUD115_APPLY], limit=1)
    scan_task = last_scan[0] if last_scan else None
    apply_task = last_apply[0] if last_apply else None
    return Cloud115Status(
        login=_login(config),
        login_app=cfg.login_app,
        password_saved=has_credentials(cfg),
        archive_root=cfg.archive_root,
        include_paths=cfg.include_paths,
        exclude_paths=cfg.exclude_paths,
        trusted_paths=cfg.trusted_paths,
        unlisted_paths=await repo.cloud115_unlisted_under(cfg.include_paths),
        scan=Cloud115ScanInfo(
            id=latest.id,
            started_at=latest.started_at,
            finished_at=latest.finished_at,
            dirs_listed=latest.dirs_listed,
            entries_seen=latest.entries_seen,
            stopped=latest.stopped,
        )
        if latest is not None and latest.id is not None
        else None,
        last_finished_scan_at=finished.finished_at if finished is not None else None,
        scanning=any(task.type == TaskType.CLOUD115_SCAN for task in active),
        applying=any(task.type == TaskType.CLOUD115_APPLY for task in active),
        apply_held=queued_held([t for t in active if t.type == TaskType.CLOUD115_APPLY], runtime, config),
        scan_held=queued_held([t for t in active if t.type == TaskType.CLOUD115_SCAN], runtime, config),
        last_scan=Cloud115LastScan(
            task_id=scan_task.id,
            status=scan_task.status,
            finished_at=scan_task.finished_at,
            error=scan_task.error,
            result=Cloud115ScanResult.model_validate(scan_task.result) if scan_task.result else None,
        )
        if scan_task is not None and scan_task.id is not None
        else None,
        last_apply=Cloud115LastApply(
            task_id=apply_task.id,
            status=apply_task.status,
            finished_at=apply_task.finished_at,
            error=apply_task.error,
            result=Cloud115ApplyResult.model_validate(apply_task.result) if apply_task.result else None,
        )
        if apply_task is not None and apply_task.id is not None
        else None,
        categories={name: Cloud115CategoryTotal(count=count, size=size) for name, (count, size) in totals.items()},
        videos_recognized=sum(video_keys.values()),
        videos_unrecognized=unrecognized,
        videos_in_library=sum(in_library.values()),
        library_films_with_original=len(films.keys() & (video_keys.keys() | packed_keys.keys())),
    )


# --- 账号密码登录 ---


def _logged_in(config: ConfigDep, session: Session, *, by: str) -> Cloud115Login | None:
    save_session(config.cold.data_dir, session)
    logger.info("cloud115 logged in", app=session.app.value, by=by)
    return _login(config)


def _login_failure(exc: Cloud115Error) -> HTTPException:
    """115 明确拒绝 (密码错、验证码错) 是用户能改的, 其余是上游问题."""
    return HTTPException(status_code=422 if isinstance(exc, Rejected) else 502, detail=f"登录 115 失败: {exc}")


@router.post("/login/password")
async def cloud115_password_login(config: ConfigDep) -> Cloud115PasswordLogin:
    """用设置里的账号密码登录. 115 要短信验证码时请它发一条, 随后用 ``/login/sms`` 提交; 重新调用本接口即重发."""
    cfg = config.hot.cloud115
    if not has_credentials(cfg):
        raise HTTPException(status_code=422, detail="还没填 115 的账号和密码")
    try:
        session = await password_login(cfg, config.cold.data_dir)
    except TwoStepNeeded as exc:
        if exc.user_id is None:
            raise HTTPException(status_code=502, detail=f"115 要短信验证码, 但没给出发送对象: {exc}") from None
        try:
            await send_sms(cfg, exc.user_id)
        except Cloud115Error as failure:
            raise HTTPException(status_code=502, detail=f"115 要短信验证码, 但没发出来: {failure}") from None
        return Cloud115PasswordLogin(state=Cloud115PasswordState.SMS_SENT)
    except Cloud115Error as exc:
        raise _login_failure(exc) from None
    return Cloud115PasswordLogin(state=Cloud115PasswordState.DONE, login=_logged_in(config, session, by="password"))


@router.post("/login/sms")
async def cloud115_sms_login(req: Cloud115SmsRequest, config: ConfigDep) -> Cloud115PasswordLogin:
    cfg = config.hot.cloud115
    if not has_credentials(cfg):
        raise HTTPException(status_code=422, detail="还没填 115 的账号和密码")
    try:
        session = await sms_login(cfg, config.cold.data_dir, req.code)
    except Cloud115Error as exc:
        raise _login_failure(exc) from None
    return Cloud115PasswordLogin(state=Cloud115PasswordState.DONE, login=_logged_in(config, session, by="sms"))


# --- 扫码登录 ---


@router.post("/login/qrcode")
async def cloud115_qrcode(config: ConfigDep) -> Cloud115QrToken:
    """取一个新的登录二维码 (约 5 分钟内有效)."""
    http = new_http(config.hot.cloud115.proxy)
    try:
        token = await qr_token(http)
    except Cloud115Error as exc:
        raise HTTPException(status_code=502, detail=f"从 115 取二维码失败: {exc}") from None
    finally:
        await http.close()
    return Cloud115QrToken(
        uid=token.uid,
        time=token.time,
        sign=token.sign,
        content=token.content,
        image_url=f"/api/cloud115/login/qrcode/{token.uid}.png",
    )


@router.get("/login/qrcode/{uid}.png")
async def cloud115_qrcode_image(uid: str, config: ConfigDep) -> Response:
    if not uid.isascii() or not uid.replace("-", "").replace("_", "").isalnum() or len(uid) > 64:
        raise HTTPException(status_code=422, detail="二维码编号不对")
    http = new_http(config.hot.cloud115.proxy)
    try:
        content = await qr_image(http, uid)
    except Cloud115Error as exc:
        raise HTTPException(status_code=502, detail=f"从 115 取二维码图片失败: {exc}") from None
    finally:
        await http.close()
    return Response(content=content, media_type="image/png", headers={"Cache-Control": "no-store"})


@router.get("/login/status")
async def cloud115_login_status(
    config: ConfigDep,
    uid: Annotated[str, Query(max_length=64)],
    time: Annotated[int, Query(ge=0)],
    sign: Annotated[str, Query(max_length=128)],
) -> Cloud115QrState:
    """二维码的状态 (115 会挂起到状态变化或约 30 秒). (fork, Q606) 只读: 确认后由页面另发 ``POST /login/qrcode/confirm`` 登录."""
    token = QrToken(uid=uid, time=time, sign=sign, content="")
    cfg = config.hot.cloud115
    http = new_http(cfg.proxy)
    try:
        return Cloud115QrState(status=await qr_status(http, token))
    except Cloud115Error as exc:
        raise HTTPException(status_code=502, detail=f"查询扫码状态失败: {exc}") from None
    finally:
        await http.close()


@router.post("/login/qrcode/confirm")
async def cloud115_qr_confirm(req: Cloud115QrConfirm, config: ConfigDep) -> Cloud115QrState:
    """(fork, Q606) 手机上确认后取登录信息并保存, 之后的任务都用它. 写请求: 过来源检查, 记进修改记录."""
    cfg = config.hot.cloud115
    http = new_http(cfg.proxy)
    try:
        session = await qr_login(http, req.uid, cfg.login_app)
    except Cloud115Error as exc:
        raise HTTPException(status_code=502, detail=f"扫码登录失败: {exc}") from None
    finally:
        await http.close()
    return Cloud115QrState(status=Cloud115QrStatus.CONFIRMED, login=_logged_in(config, session, by="qrcode"))


@router.delete("/login", status_code=204)
async def cloud115_logout(config: ConfigDep) -> None:
    """删掉本机保存的登录信息 (115 那边的登录位不受影响, 下次登录会替换它; 设置里的账号密码保留)."""
    clear_session(config.cold.data_dir)
    logger.info("cloud115 logged out")


async def _ask[T](
    config: ConfigDep, session: Session, label: str, call: Callable[[Cloud115Api], Awaitable[T]], *, write: bool = False
) -> T:
    """在请求里直接问一次 115 (连不上时不重发, 由用户再点).

    (fork, Q606) ``write`` 只给写请求: 登录失效时用保存的账号密码重新登录, 不成就清掉本机的登录信息. 读请求只报失效, 两样都不做.
    """
    api = build_web_api(session, config.hot.cloud115, config.cold.data_dir, retry_waits=(), auto_relogin=write)
    try:
        return await call(api)
    except LoginLost as exc:
        if write:
            clear_session(config.cold.data_dir)
            raise HTTPException(status_code=409, detail=f"115 登录已失效, 请重新登录 ({exc})") from None
        detail = f"115 登录已失效: 到 115 登录卡点「查看空间」或重新登录 ({exc})"
        raise HTTPException(status_code=409, detail=detail) from None
    except Cloud115Error as exc:
        raise HTTPException(status_code=502, detail=f"{label}失败: {exc}") from None
    finally:
        await api.close()


@router.get("/folders")
async def cloud115_folders(
    config: ConfigDep,
    parent_id: Annotated[str, Query(pattern=r"^\d+$")] = ROOT_ID,
    parent_path: Annotated[str, Query()] = "/",
) -> list[Cloud115Folder]:
    """现列一个 115 文件夹下的子文件夹 (选整理范围用; 只给名字, 不写索引)."""
    session = load_session(config.cold.data_dir)
    if session is None:
        raise HTTPException(status_code=409, detail="还没登录 115")
    page_size = config.hot.cloud115.page_size
    entries = await _ask(config, session, "列 115 文件夹", lambda api: list_all(api, parent_id, page_size))
    return [
        Cloud115Folder(id=entry.id, name=entry.name, path=child_path(parent_path, entry.name))
        for entry in sorted(entries, key=lambda e: e.name)
        if entry.is_dir
    ]


@router.get("/account")
async def cloud115_account(config: ConfigDep) -> Cloud115Account:
    """向 115 查一次账号与空间. (fork, Q606) 只读: 登录失效时只报, 不动本机的登录信息."""
    return await _account(config, write=False)


@router.post("/login/check")
async def cloud115_check_login(config: ConfigDep) -> Cloud115Account:
    """(fork, Q606) 检查登录还有没有效: 失效时用保存的账号密码重新登录, 不成就清掉本机的登录信息."""
    return await _account(config, write=True)


async def _account(config: ConfigDep, *, write: bool) -> Cloud115Account:
    session = load_session(config.cold.data_dir)
    if session is None:
        raise HTTPException(status_code=409, detail="还没登录 115")
    account = await _ask(config, session, "查询 115 账号", lambda api: api.account(), write=write)
    return Cloud115Account(
        user_id=account.user_id,
        user_name=account.user_name,
        vip=account.vip,
        space_total=account.space_total,
        space_used=account.space_used,
    )


# --- (fork, Q511) 打包暂存里没人认领的包 ---


def _require_session(config: ConfigDep) -> Session:
    if (session := load_session(config.cold.data_dir)) is None:
        raise HTTPException(status_code=409, detail="还没登录 115")
    return session


@router.get("/staging/orphans")
async def cloud115_staging_orphans(repo: RepoDep, config: ConfigDep) -> Cloud115StagingOrphans:
    """列出「打包暂存」里本程序留下、没有哪一件认领的包 (只读)."""
    session = _require_session(config)
    settings = config.hot.cloud115
    found = await _ask(
        config,
        session,
        "列打包暂存",
        lambda api: staging_orphans(api, repo, Scope.from_config(settings), settings.page_size),
    )
    return Cloud115StagingOrphans(items=[Cloud115StagingOrphan(id=e.id, name=e.name, size=e.size) for e in found])


@router.post("/staging/orphans/delete")
async def cloud115_delete_staging_orphans(
    req: Cloud115StagingDeleteRequest, repo: RepoDep, config: ConfigDep
) -> Cloud115StagingDeleted:
    """把确认过的孤立包删进 115 回收站."""
    session = _require_session(config)
    settings = config.hot.cloud115
    deleted = await _ask(
        config,
        session,
        "清打包暂存",
        lambda api: delete_staging_orphans(api, repo, Scope.from_config(settings), settings.page_size, req.ids),
        write=True,
    )
    return Cloud115StagingDeleted(deleted=deleted, kept=[i for i in req.ids if i not in set(deleted)])


# --- 盘点与整理 ---


async def require_idle(repo: RepoDep, config: ConfigDep) -> None:
    """盘点、整理、试传同一时间只能有一个, 且要先登录."""
    active = await repo.find_tasks(statuses=_ACTIVE, task_types=[TaskType.CLOUD115_SCAN, TaskType.CLOUD115_APPLY])
    if active:
        raise HTTPException(status_code=409, detail="已有盘点或整理任务在排队或运行")
    if load_session(config.cold.data_dir) is None:
        raise HTTPException(status_code=409, detail="还没登录 115: 先登录")


async def _stop_scan(repo: RepoDep, config: ConfigDep, runtime: RuntimeDep) -> None:
    """取消排队或在跑的盘点, 等它真正停下 (之后才能改盘点记录或重新提交). 取消过的任务重启后不会自己再跑."""
    await execute_task_batch(
        action=TaskBatchAction.CANCEL,
        repo=repo,
        cancel_task=runtime.cancel_task,
        log_dir=config.cold.log_dir,
        task_ids=None,
        statuses=_ACTIVE,
        task_types=[TaskType.CLOUD115_SCAN],
    )
    for _ in range(round(_STOP_WAIT_S / _STOP_POLL_S)):
        if not await repo.find_tasks(statuses=_ACTIVE, task_types=[TaskType.CLOUD115_SCAN]):
            return
        await asyncio.sleep(_STOP_POLL_S)
    raise HTTPException(status_code=409, detail="盘点还在收尾, 过几秒再试")


async def submit(
    repo: RepoDep, config: ConfigDep, task_type: TaskType, payload: Cloud115ScanPayload | Cloud115ApplyPayload
) -> Cloud115TaskSubmitted:
    await require_idle(repo, config)
    task = await repo.create_task_if_none_active(
        task_type,
        payload,
        priority=interactive_priority(config.hot, task_type),  # (fork) 交互任务提档
    )
    if task is None or task.id is None:
        raise HTTPException(status_code=409, detail="已有同类任务在排队或运行")
    logger.info("cloud115 task submitted", task_type=task_type.value, task_id=task.id)
    return Cloud115TaskSubmitted(task_id=task.id)


@router.post("/scan", status_code=202)
async def cloud115_scan(
    req: Cloud115ScanRequest, repo: RepoDep, config: ConfigDep, runtime: RuntimeDep
) -> Cloud115TaskSubmitted:
    """盘点设置里指定的文件夹 (只读). 默认接着上次没做完的; ``restart`` 从头来, 在跑的先停下; ``only_new`` / ``path`` 只列一部分."""
    if not config.hot.cloud115.include_paths:
        raise HTTPException(status_code=422, detail=NO_SCOPE_TEXT)
    if req.restart:
        await _stop_scan(repo, config, runtime)
        await require_idle(repo, config)
        await repo.cloud115_abandon_scan()
    elif req.only_new or req.path is not None:
        if req.path is not None and not Scope.from_config(config.hot.cloud115).covers(req.path):
            raise HTTPException(status_code=422, detail="这个文件夹不在整理范围里")
        await require_idle(repo, config)
        if not await repo.cloud115_partial_scan(req.path):
            raise HTTPException(status_code=409, detail="上次盘点还没做完: 先把它做完, 才能只列一部分")
    return await submit(repo, config, TaskType.CLOUD115_SCAN, Cloud115ScanPayload())


@router.post("/scan/stop", status_code=204)
async def cloud115_scan_stop(
    req: Cloud115ScanStopRequest, repo: RepoDep, config: ConfigDep, runtime: RuntimeDep
) -> None:
    """暂停盘点 (进度留着, 下次接着列) 或中止 (``abandon``: 下次从头列). 没在跑时也可以中止没做完的那次."""
    await _stop_scan(repo, config, runtime)
    if req.abandon:
        abandoned = await repo.cloud115_abandon_scan()
        logger.info("cloud115 scan abandoned", abandoned=abandoned)
        return
    latest = await repo.cloud115_latest_scan()
    if latest is not None and latest.id is not None:
        await repo.cloud115_mark_scan_stopped(latest.id, SCAN_PAUSED)
    logger.info("cloud115 scan paused")


@router.post("/apply", status_code=202)
async def cloud115_apply(
    req: Cloud115ApplyRequest, repo: RepoDep, config: ConfigDep, runtime: RuntimeDep
) -> Cloud115TaskSubmitted:
    """执行整理清单里选中的几类 (删除只进 115 回收站; 每一步记账, 可按批撤销).

    ``seen`` 是预览给的摘要: 看过以后清单变了就 409, 重新看过再提交. 提交后才多出来的项执行时不做, 在结果里列出.
    """
    latest = await repo.cloud115_latest_scan()
    if latest is None or not latest.completed:
        raise HTTPException(status_code=409, detail="盘点还没做完: 先把盘点做完再整理")
    await require_idle(repo, config)
    cfg = config.hot.cloud115
    kinds = list(dict.fromkeys(req.kinds))
    films = await repo.cloud115_library_films()
    plan = await current_plan(repo, cfg, films, config.hot.compilation.folder_kinds)
    seen: list[str] = []
    # 清单有几万项时算指纹要一阵, 不在事件循环里做.
    keys_of = await asyncio.to_thread(lambda: {kind: plan.seen({kind}) for kind in kinds})
    for kind, keys in keys_of.items():
        if seen_digest(keys) != req.seen[kind]:
            raise HTTPException(status_code=409, detail="清单和你看到的不一样了: 重新看过清单再执行")
        seen += keys
    payload = Cloud115ApplyPayload(kinds=kinds, until_done=req.until_done, archive_mode=cfg.archive_mode, seen=seen)
    submitted = await submit(repo, config, TaskType.CLOUD115_APPLY, payload)
    runtime.alerts.clear(STALE_APPLY_ALERT)  # (fork, R-94) 看过当前清单点了执行, 老任务的提醒可以撤了
    return submitted


@router.post("/batches/{batch}/undo", status_code=202)
async def cloud115_undo(batch: int, repo: RepoDep, config: ConfigDep) -> Cloud115TaskSubmitted:
    """把一批整理做回去 (倒序; 删掉的从 115 回收站还原)."""
    ops = await repo.cloud115_ops(batch)
    if not ops:
        raise HTTPException(status_code=404, detail="没有这一批整理")
    if all(op.status == Cloud115OpStatus.UNDONE for op in ops):
        raise HTTPException(status_code=409, detail="这一批已经全部撤销了")
    return await submit(repo, config, TaskType.CLOUD115_APPLY, Cloud115ApplyPayload(undo_batch=batch))


def _batch_item(summary: BatchSummary) -> Cloud115BatchItem:
    return Cloud115BatchItem(
        batch=summary.batch,
        created_at=summary.created_at,
        kinds=summary.kinds,
        reasons=summary.reasons,
        done=summary.done,
        undone=summary.undone,
        undo_failed=summary.undo_failed,
        pending=summary.pending,
    )


@router.get("/batches")
async def cloud115_batches(
    repo: RepoDep,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    sort: Annotated[Cloud115BatchSortField | None, Query()] = None,
    order: Annotated[SortOrder | None, Query()] = None,
) -> Cloud115BatchPage:
    summaries, total = await repo.cloud115_batches(limit=limit, offset=offset, sort=sort, order=order)
    return Cloud115BatchPage(items=[_batch_item(summary) for summary in summaries], total=total)


@router.get("/batches/{batch}")
async def cloud115_batch(batch: int, repo: RepoDep) -> Cloud115BatchDetail:
    summaries, _ = await repo.cloud115_batches(batch=batch)
    if not summaries:
        raise HTTPException(status_code=404, detail="没有这一批整理")
    ops = await repo.cloud115_ops(batch)
    return Cloud115BatchDetail(
        **_batch_item(summaries[0]).model_dump(),
        ops=[
            Cloud115OpItem(
                id=op.id,
                kind=Cloud115OpKind(op.kind),
                reason=Cloud115OpReason(op.reason),
                file_id=op.file_id,
                path_before=op.path_before,
                path_after=op.path_after,
                size=op.size,
                status=Cloud115OpStatus(op.status),
                error=op.error,
                created_at=op.created_at,
                undone_at=op.undone_at,
            )
            for op in ops
            if op.id is not None
        ],
    )


# --- 索引与清单 ---


@router.get("/files")
async def cloud115_files(
    repo: RepoDep,
    config: ConfigDep,
    category: Annotated[Cloud115Category | None, Query()] = None,
    number: Annotated[str | None, Query(max_length=64)] = None,
    text: Annotated[str | None, Query(max_length=200)] = None,
    path: Annotated[str | None, Query(max_length=1000, description="只看这个文件夹之下的")] = None,
    unrecognized: bool = False,
    held: bool | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
    sort: Annotated[Cloud115FileSortField | None, Query()] = None,
    order: Annotated[SortOrder | None, Query()] = None,
) -> Cloud115FilePage:
    query = FileQuery(
        category=category.value if category is not None else None,
        number=number.strip() or None if number is not None else None,
        path_prefix=path,
        text=text.strip() or None if text is not None else None,
        unrecognized=unrecognized,
        held=held,
    )
    rows, total = await repo.cloud115_query(query, offset=offset, limit=limit, sort=sort, order=order)
    lookup = await _lookup(repo, config, rows)
    return Cloud115FilePage(items=[_item(row, lookup) for row in rows], total=total)


@router.patch("/files/{file_id}")
async def cloud115_annotate(
    file_id: str, req: Cloud115FileAnnotation, repo: RepoDep, config: ConfigDep, runtime: RuntimeDep
) -> Cloud115FileItem:
    """手动认领番号 (空串 = 不是影片) / 撤销认领 / 标「不整理」 / 选来源."""
    if req.clear_manual and req.manual_number is not None:
        raise HTTPException(status_code=422, detail="撤销认领时不能同时填番号")
    manual = req.manual_number.strip() if req.manual_number is not None else None
    if manual and not match_key(manual):
        raise HTTPException(status_code=422, detail="番号不能只有符号")
    if req.version and Versions.from_config(config.hot.cloud115).named(req.version) is None:
        raise HTTPException(status_code=422, detail=f"登记表里没有「{req.version}」")
    row = await repo.cloud115_annotate(
        file_id, manual_number=manual, clear_manual=req.clear_manual, hold=req.hold, version=req.version
    )
    if row is None:
        raise HTTPException(status_code=404, detail="索引里没有这个文件 (重新盘点后再试)")
    if runtime.cloud115_repack is not None:  # 来源、番号定了新包的位置与名字
        runtime.cloud115_repack.touch()
    return _item(row, await _lookup(repo, config, [row]))


_JUNK_REASON = {
    JunkRule.EXTENSION: Cloud115PlanReason.JUNK_EXTENSION,
    JunkRule.KEYWORD: Cloud115PlanReason.JUNK_KEYWORD,
}


def _delete_item(step: DeleteStep, lookup: _Lookup) -> Cloud115PlanItem:
    if step.keeper is not None:
        return Cloud115PlanItem(
            file=_item(step.file, lookup),
            reason=Cloud115PlanReason.IN_PACK if step.in_pack else Cloud115PlanReason.IDENTICAL,
            keeper_path=step.keeper.path,
            kept=step.kept,
        )
    # 垃圾都是同一套规则分出来的 (规则变了会先重分类), 不会没有命中
    hit = step.junk
    return Cloud115PlanItem(
        file=_item(step.file, lookup),
        reason=_JUNK_REASON[hit.rule] if hit is not None else Cloud115PlanReason.JUNK_EXTENSION,
        rule_value=hit.value if hit is not None else None,
        kept=step.kept,
    )


def _plan_items(
    plan: Plan, view: Cloud115PlanView, lookup: _Lookup, offset: int, limit: int
) -> tuple[list[Cloud115PlanItem], int]:
    """(这一页的条目, 总数). 只翻这一页: 清单有上万行, 全部翻成界面条目要几秒."""
    if view is Cloud115PlanView.BLOCKED:
        return [
            Cloud115PlanItem(
                file=_item(entry.file, lookup), reason=Cloud115PlanReason.OCCUPIED, target_path=entry.target_path
            )
            for entry in plan.blocked[offset : offset + limit]
        ], len(plan.blocked)
    kind = Cloud115PlanKind(view.value)
    steps = [step for step in [*plan.deletes, *plan.moves] if step.kind is kind]
    reason = Cloud115PlanReason.RENAME if kind is Cloud115PlanKind.NUMBER_PACKS else Cloud115PlanReason.ORGANIZE
    return [
        _delete_item(step, lookup)
        if isinstance(step, DeleteStep)
        else Cloud115PlanItem(
            file=_item(step.file, lookup), reason=reason, target_path=step.target_path, copy_only=step.copy
        )
        for step in steps[offset : offset + limit]
    ], len(steps)


@router.get("/plan")
async def cloud115_plan(
    repo: RepoDep,
    config: ConfigDep,
    view: Annotated[Cloud115PlanView, Query()] = Cloud115PlanView.JUNK,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
    sort: Annotated[Cloud115PlanSortField | None, Query()] = None,
    order: Annotated[SortOrder | None, Query()] = None,
) -> Cloud115PlanPreview:
    """整理清单预览 (按当前索引与设置算). ``digests`` 在提交执行时带回; 执行时会再算一次, 只做看到过的项."""
    cfg = config.hot.cloud115
    finished = await repo.cloud115_latest_scan(finished=True)
    if finished is None:
        return Cloud115PlanPreview(ready=False, counts={}, sizes={}, view=view, items=[], total=0)
    lookup = await _lookup(repo, config)
    plan = sort_plan(await current_plan(repo, cfg, lookup.films, config.hot.compilation.folder_kinds), sort, order)
    counts = plan.counts()
    sizes = {kind.value: 0 for kind in Cloud115PlanKind}
    for step in [*(s for s in plan.deletes if not s.kept), *plan.moves]:
        sizes[step.kind.value] += step.file.size
    kept = sum(step.kept for step in plan.deletes)
    counts.update(blocked=len(plan.blocked), in_place=plan.in_place, copied=plan.copied, kept=kept)
    counts.update(unreturned=plan.unreturned, restore_held=plan.restore_held)
    counts["key_held"] = await repo.cloud115_count_key_held(  # (fork) 执行时会留着、要先导出钥匙或确认的
        [(s.file, s.keeper.id) for s in plan.deletes if s.in_pack and s.keeper is not None and not s.kept]
    )
    items, total = _plan_items(plan, view, lookup, offset, limit)
    copying = cfg.archive_mode == "copy"
    return Cloud115PlanPreview(
        ready=True,
        counts=counts,
        sizes=sizes,
        view=view,
        items=items,
        total=total,
        copying=copying,
        digests=await asyncio.to_thread(plan.digests),
    )


@router.get("/sources")
async def cloud115_sources(
    repo: RepoDep,
    config: ConfigDep,
    parent: Annotated[str | None, Query(max_length=1000, description="列它的下一级; 不传时列选中的文件夹")] = None,
    undecided_only: Annotated[bool, Query(description="只列里面有定不了来源的")] = False,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
    sort: Annotated[Cloud115SourceSortField | None, Query()] = None,
    order: Annotated[SortOrder | None, Query()] = None,
) -> Cloud115Sources:
    """按文件夹列出里面的片认成了什么来源, 供用户给文件夹定来源 (存在设置 ``cloud115.folder_rules``)."""
    cfg = config.hot.cloud115
    scope, versions = Scope.from_config(cfg), Versions.from_config(cfg)
    files = await located_films(repo, cfg)
    folders = source_folders(files, scope.archive, scope.include, parent)
    if undecided_only:
        folders = [folder for folder in folders if folder.undecided > 0]
    rules = {rule.path: rule for rule in cfg.folder_rules}
    folders = sort_sources(folders, parent, sort, order, rules)
    return Cloud115Sources(
        ready=await repo.cloud115_latest_scan() is not None,
        choices=[
            Cloud115VersionChoice(name=name, folder=version.folder)
            for name in versions.names
            if (version := versions.named(name)) is not None
        ],
        folders=[
            Cloud115SourceFolder(
                path=folder.path,
                name=folder.name,
                files=folder.files,
                versions=dict(folder.versions.most_common()),
                undecided=folder.undecided,
                expandable=folder.expandable,
                rule=rules.get(folder.path),
            )
            for folder in folders[offset : offset + limit]
        ],
        total=len(folders),
        undecided=sum(file.undecided for file in files),
        rules=cfg.folder_rules,
    )


@router.get("/movie/{metadata_id}")
async def cloud115_movie(metadata_id: int, repo: RepoDep, config: ConfigDep) -> Cloud115MovieOriginals:
    """影片详情的「115 原档」: 115 上同番号的文件, 核实过的排前面."""
    number = await repo.cloud115_metadata_number(metadata_id)
    if number is None:
        raise HTTPException(status_code=404, detail="没有这部影片")
    scanned = await repo.cloud115_latest_scan(finished=True) is not None
    rows = await repo.cloud115_for_keys([match_key(number)])
    rows = one_of_each(rows, Scope.from_config(config.hot.cloud115))
    lookup = await _lookup(repo, config, rows)
    files = [_item(row, lookup) for row in rows]
    return Cloud115MovieOriginals(
        number=number,
        logged_in=load_session(config.cold.data_dir) is not None,
        scanned=scanned,
        files=sorted(files, key=_trust),
    )


@router.post("/originals")
async def cloud115_originals(
    body: Cloud115OriginalsRequest, repo: RepoDep, config: ConfigDep
) -> list[Cloud115NumberOriginals]:
    """这些番号在 115 上已有的视频与压缩包 (加入下载前提示用, 只查索引); 没有的番号不列."""
    keys = {number: match_key(number) for number in dict.fromkeys(body.numbers)}
    films: dict[str | None, list[FileRow]] = {}
    for row in await repo.cloud115_for_keys(set(keys.values())):
        if row.category in (Cloud115Category.VIDEO, Cloud115Category.ARCHIVE):
            films.setdefault(row.match_key, []).append(row)
    if not films:
        return []
    lookup = await _lookup(repo, config, [row for rows in films.values() for row in rows])
    return [
        Cloud115NumberOriginals(
            number=number,
            files=sorted((_item(row, lookup) for row in one_of_each(films[key], lookup.scope)), key=_trust),
        )
        for number, key in keys.items()
        if key in films
    ]
