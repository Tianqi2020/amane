"""论坛下载 (fork): 登录窗口、状态、手动触发、追踪列表、链接清单与二维码图片.

账号密码只存设置里 (``forum.login_username`` / ``login_password``, 只写不回显); 登录态留在浏览器配置目录里, 这里的响应与日志都不含用户名、密码与 cookie 值.
"""

from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated
from urllib.parse import quote

import structlog
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse, RedirectResponse

from ...connections.notify import announce_connections_changed  # (fork)
from ...db import TaskStatus
from ...db.models import SortOrder, TaskType
from ...db.repos import LinkRow, TrackingRow
from ...db.review_sort import ForumTrackingSortField
from ...enums import ForumPostOrder, ForumQuality, ForumSource
from ...forum.auto import next_run_at
from ...forum.codes import content_disposition, number_key, subtitle_download_name
from ...forum.extract import SUBTITLE_SUFFIXES
from ...forum.hub import DOWNLOADS_SUBDIR, TARGET_KEY
from ...forum.login import FORUM_LOGIN_FORM, FORUM_LOGIN_PROBE, LOGIN_PATH, forum_logged_in
from ...forum.plan import ORIGIN_DOWNLOAD, ORIGIN_MANUAL, ORIGIN_WANTED, initial_schedule, select_links
from ...forum.qr_decode import DECODE_OK
from ...forum.qr_links import decode_pending
from ...forum.quality import parse_quality
from ...handlers import ForumSearchPayload, ForumSearchResult
from ...net.cookie_import import site_hosts
from ...net.login_window import LoginCookie, LoginWindowStatus
from ...scheduler.interactive import interactive_priority  # (fork) 交互任务提档
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..models.forum import (
    ForumLastRun,
    ForumLinkGroup,
    ForumLinkItem,
    ForumLinkPost,
    ForumLinksResponse,
    ForumLoginInfo,
    ForumRunResponse,
    ForumStatus,
    ForumTrackingAddRequest,
    ForumTrackingAddResponse,
    ForumTrackingCounts,
    ForumTrackingItem,
    ForumTrackingList,
)
from ..models.site_cookies import LoginWindowResponse

logger = structlog.get_logger()

router = APIRouter(prefix="/forum", tags=["forum"])

_ACTIVE = (TaskStatus.QUEUED, TaskStatus.RUNNING)
_IMAGE_SUFFIXES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}
_RECENT_TASKS = 10


def _window_response(status: LoginWindowStatus) -> LoginWindowResponse:
    return LoginWindowResponse(
        site=status.site,
        state=status.state,
        started_at=status.started_at,
        finished_at=status.finished_at,
        reason=status.reason,
        cookie_names=list(status.cookie_names),
    )


def _require_hub(runtime: RuntimeDep):
    if runtime.forum is None:
        raise HTTPException(status_code=503, detail="论坛下载未初始化")
    return runtime.forum


def _tracking_item(row: TrackingRow) -> ForumTrackingItem:
    return ForumTrackingItem(
        number=row.number,
        origin=row.origin,
        release_date=row.release_date.isoformat() if row.release_date else None,
        next_search_at=row.next_search_at,
        last_searched_at=row.last_searched_at,
        stop_after=row.stop_after,
        found=row.found,
        last_result=row.last_result,
    )


# -- 登录窗口 ------------------------------------------------------------------


@router.get("/login", response_model=LoginWindowResponse)
async def get_forum_login(runtime: RuntimeDep) -> LoginWindowResponse:
    """登录窗口的当前状态 (界面每 2 秒轮询)."""
    return _window_response(runtime.login_windows.status(TARGET_KEY))


@router.post("/login", response_model=LoginWindowResponse)
async def start_forum_login(config: ConfigDep, runtime: RuntimeDep) -> LoginWindowResponse:
    """弹出浏览器窗口, 用设置里的账号密码预填登录页; 人机验证与点登录都由用户自己做. 已有窗口在跑时返回它的状态.

    登录成功后只记录最近登录时间 (登录态留在论坛专属的浏览器配置目录里, 不存进设置). 只在用户点按钮时调用, 程序不会自动触发.
    """
    hub = _require_hub(runtime)
    cfg = config.hot.forum
    if not cfg.login_username or not cfg.login_password:
        raise HTTPException(status_code=422, detail="missing_credentials")
    if hub.lock.held and runtime.login_windows.status(TARGET_KEY).state.value != "running":
        raise HTTPException(status_code=409, detail="browser_busy")

    async def on_success(cookies: list[LoginCookie]) -> None:
        hub.mark_logged_in()
        await announce_connections_changed(runtime.event_bus)  # (fork) 状态页立即重新取
        logger.info("forum login window succeeded")

    status = runtime.login_windows.start(
        TARGET_KEY,
        login_url=cfg.base_url.rstrip("/") + LOGIN_PATH,
        form=FORUM_LOGIN_FORM,
        probe=FORUM_LOGIN_PROBE,
        username=cfg.login_username,
        password=cfg.login_password,
        hosts=site_hosts([cfg.base_url]),
        profile_dir=hub.profile_dir,
        proxy=cfg.proxy or None,
        on_success=on_success,
        launcher=hub.login_launcher(),
        login_check=forum_logged_in,
    )
    return _window_response(status)


@router.delete("/login", response_model=LoginWindowResponse)
async def cancel_forum_login(runtime: RuntimeDep) -> LoginWindowResponse:
    """关闭登录窗口 (没有在跑的窗口时什么也不做)."""
    return _window_response(await runtime.login_windows.cancel(TARGET_KEY))


# -- 状态与手动触发 ------------------------------------------------------------


async def _status(repo: RepoDep, config: ConfigDep, runtime: RuntimeDep) -> ForumStatus:
    hub = _require_hub(runtime)
    cfg = config.hot.forum
    active = await repo.find_tasks(statuses=_ACTIVE, task_types=[TaskType.FORUM_SEARCH])
    recent = await repo.list_tasks(task_types=[TaskType.FORUM_SEARCH], limit=_RECENT_TASKS)
    last_run: ForumLastRun | None = None
    boards_result: ForumSearchResult | None = None
    boards_at: datetime | None = None
    for index, task in enumerate(recent):
        if task.id is None:
            continue
        result = ForumSearchResult.model_validate(task.result) if task.result else None
        if index == 0:
            last_run = ForumLastRun(
                task_id=task.id, status=task.status, finished_at=task.finished_at, error=task.error, result=result
            )
        if boards_result is None and result is not None and result.boards:
            boards_result, boards_at = result, task.finished_at
    counts = await repo.forum_tracking_counts()
    state = hub.state.get()
    return ForumStatus(
        enabled=cfg.enabled,
        running=bool(active),
        browser_busy=hub.lock.held,
        login=ForumLoginInfo(
            state=state.status,
            last_login_at=state.last_login_at,
            window=_window_response(runtime.login_windows.status(TARGET_KEY)),
        ),
        boards=boards_result.boards if boards_result is not None else [],
        boards_read_at=boards_at,
        reset_at=boards_result.reset_at if boards_result is not None else None,
        next_auto_run=next_run_at(cfg.cron, datetime.now(UTC)) if cfg.enabled else None,
        retry_at=hub.retry_at if cfg.enabled else None,
        tracking=ForumTrackingCounts(**counts),
        last_run=last_run,
    )


@router.get("/status")
async def forum_status(repo: RepoDep, config: ConfigDep, runtime: RuntimeDep) -> ForumStatus:
    return await _status(repo, config, runtime)


@router.post("/run", status_code=202)
async def run_forum_search(repo: RepoDep, config: ConfigDep) -> ForumRunResponse:
    """立即处理全部到期的追踪项. 总开关关着 409; 已有论坛任务在排队或运行时 409."""
    if not config.hot.forum.enabled:
        raise HTTPException(status_code=409, detail="论坛下载未启用")
    task = await repo.create_task_if_none_active(
        TaskType.FORUM_SEARCH,
        ForumSearchPayload(),
        priority=interactive_priority(config.hot, TaskType.FORUM_SEARCH),
    )
    if task is None or task.id is None:
        raise HTTPException(status_code=409, detail="已有论坛任务在排队或运行")
    logger.info("forum search submitted", task_id=task.id)
    return ForumRunResponse(task_id=task.id)


# -- 追踪列表 ------------------------------------------------------------------


@router.get("/tracking")
async def list_forum_tracking(
    repo: RepoDep,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
    sort: ForumTrackingSortField | None = None,
    order: SortOrder | None = None,
) -> ForumTrackingList:
    """追踪列表: 默认还在找的 (按下次搜索时间) 在前, 找到 / 已结束的在后; 传 ``sort`` 时按所选列."""
    rows, total = await repo.forum_tracking_list(limit=limit, offset=offset, sort=sort, order=order)
    return ForumTrackingList(items=[_tracking_item(row) for row in rows], total=total)


@router.post("/tracking", status_code=202)
async def add_forum_tracking(
    req: ForumTrackingAddRequest, repo: RepoDep, config: ConfigDep
) -> ForumTrackingAddResponse:
    """手动添加要找的番号 (立即到期, 找到后自动停止追踪). ``search_now`` 且总开关开着时顺带排一个只搜这些番号的任务."""
    numbers = list(dict.fromkeys(number_key(n) for n in req.numbers if n.strip()))
    if not numbers:
        raise HTTPException(status_code=422, detail="numbers 不能为空")
    now = datetime.now(UTC)
    releases = await repo.forum_release_dates(numbers)
    schedule = initial_schedule(ORIGIN_MANUAL, None, now)
    existing = await repo.forum_tracking_get_many(numbers)
    for number in numbers:
        if (current := existing.get(number)) is not None and current.origin == ORIGIN_DOWNLOAD:
            # 下载列表接管的番号: 来源不能改成手动 (取消下载时要还原), 只让它立即到期
            await repo.forum_tracking_update(
                number, found=False, next_search_at=schedule.next_search_at, stop_after=schedule.stop_after
            )
    await repo.forum_tracking_save(
        [
            TrackingRow(
                number,
                ORIGIN_MANUAL,
                releases.get(number),
                now,
                schedule.next_search_at,
                stop_after=schedule.stop_after,
            )
            for number in numbers
            if number not in existing or existing[number].origin != ORIGIN_DOWNLOAD
        ]
    )
    task_id: int | None = None
    if req.search_now and config.hot.forum.enabled:
        task = await repo.create_task_if_none_active(
            TaskType.FORUM_SEARCH,
            ForumSearchPayload(numbers=numbers),
            priority=interactive_priority(config.hot, TaskType.FORUM_SEARCH),
        )
        task_id = task.id if task is not None else None
    logger.info("forum tracking added", count=len(numbers), task_id=task_id)
    return ForumTrackingAddResponse(added=len(numbers), task_id=task_id)


@router.delete("/tracking/{number}")
async def delete_forum_tracking(number: str, repo: RepoDep) -> dict[str, int]:
    """不再追踪这个番号 (已抽出的链接保留)."""
    row = await repo.forum_tracking_get(number_key(number))
    if row is not None and row.origin == ORIGIN_WANTED:
        # 想要来源的项每次任务都会从想要清单同步回来, 删了没用: 要在 JavLibrary 上取消想要
        raise HTTPException(
            status_code=409, detail="这个番号来自 JavLibrary 的「想要」清单, 请在 JavLibrary 上取消想要"
        )
    if row is not None and row.origin == ORIGIN_DOWNLOAD:
        raise HTTPException(status_code=409, detail="这个番号在下载列表里, 请在下载列表里取消下载")
    removed = await repo.forum_tracking_delete([number_key(number)])
    if not removed:
        raise HTTPException(status_code=404, detail="没有这个追踪项")
    return {"removed": removed}


# -- 链接清单 ------------------------------------------------------------------


def _order_group(
    items: list[LinkRow],
    with_subtitle: set[str],
    priority: list[ForumSource],
    *,
    first_only: bool,
    post_order: ForumPostOrder = ForumPostOrder.QUALITY_FIRST,
    quality_rank: Mapping[str, int] | None = None,
) -> list[LinkRow]:
    """一个番号的链接排序: 先排帖子, 帖子内再按 ``source_priority``.

    - 帖子顺序 (``forum.post_order``): ``subtitle_first`` = (有外挂字幕, 清晰度名次) (用户 12-16: 有外挂字幕的版本优先); ``quality_first`` = (清晰度名次, 有外挂字幕).
      ``quality_rank`` 是帖子 id -> 清晰度名次 (越小越靠前, 缺省按同名次); 两项都相同时, 帖子里非字幕链接的来源名次高的在前 (``source_priority``), 再相同按入库顺序 (稳定排序).
    - ``first_only``: 字幕文件一律保留 (它是文件, 不是备选的「源」), 按帖子顺序排在前面; 其余来源只取排在最前、且有非字幕链接的那个帖子里
      按优先级第一个有结果的源 (排第一的帖子没有别的来源就顺延下一个帖子).
    """
    ranks = quality_rank or {}
    subtitle = ForumSource.SUBTITLE.value
    ranked = [ForumSource.SUBTITLE, *(source for source in priority if source is not ForumSource.SUBTITLE)]
    posts: dict[str, list[LinkRow]] = {}
    for link in items:
        posts.setdefault(link.resource_id, []).append(link)

    source_rank = {source.value: index for index, source in enumerate(ranked)}

    def best_source(resource_id: str) -> int:
        """帖子里非字幕链接的最高来源名次 (越小越靠前); 没有非字幕链接排在最后."""
        return min(
            (source_rank.get(link.source, len(ranked)) for link in posts[resource_id] if link.source != subtitle),
            default=len(ranked),
        )

    def key(resource_id: str) -> tuple[int, int, int]:
        no_subtitle = resource_id not in with_subtitle
        rank = ranks.get(resource_id, len(ForumQuality))
        first, second = (no_subtitle, rank) if post_order is ForumPostOrder.SUBTITLE_FIRST else (rank, no_subtitle)
        return first, second, best_source(resource_id)  # 同分时来源好的帖子在前, 再按入库顺序 (稳定排序)

    ordered_posts = [posts[resource_id] for resource_id in sorted(posts, key=key)]
    if not first_only:
        return [link for post in ordered_posts for link in select_links(post, lambda link: link.source, ranked)]
    files = [link for post in ordered_posts for link in post if link.source == subtitle]
    for post in ordered_posts:
        pool = [link for link in post if link.source != subtitle]
        if pool:
            return [*files, *select_links(pool, lambda link: link.source, ranked, first_only=True)]
    return files


@router.get("/links")
async def list_forum_links(
    repo: RepoDep,
    config: ConfigDep,
    number: str | None = None,
    source: Annotated[list[ForumSource] | None, Query()] = None,
    first_only: bool = False,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ForumLinksResponse:
    """链接清单, 按番号分组 (新抽出的番号在前). ``source`` 可重复, 只留这些来源; ``first_only`` 每个番号只留优先级最高且有结果的那个来源 (顺序见设置 ``forum.source_priority``)."""
    forum_cfg = config.hot.forum

    priority = forum_cfg.ordered_sources()
    quality_order = {quality: index for index, quality in enumerate(forum_cfg.ordered_qualities())}
    rows, total = await repo.forum_links_page(
        number=number, sources=[s.value for s in source] if source else None, limit=limit, offset=offset
    )
    rows = await decode_pending(repo, rows, config.cold.data_dir)  # 存量二维码行补解码 (只读本地图片, 解过的不再解)
    resources = await repo.forum_resources_by_ids({row.resource_id for row in rows})
    with_subtitle = await repo.forum_subtitle_resource_ids({row.resource_id for row in rows})
    stems = await repo.forum_library_video_stems({row.number for row in rows})
    qualities = {rid: parse_quality(res.title) for rid, res in resources.items()}
    quality_rank = {rid: quality_order[quality] for rid, quality in qualities.items()}
    by_number: dict[str, list[LinkRow]] = {}
    for row in rows:  # 先按原顺序分组: 番号的先后顺序不变
        by_number.setdefault(row.number, []).append(row)
    groups: list[ForumLinkGroup] = []
    for key, rows_of_number in by_number.items():
        # 同一条链接在字幕帖与普通帖里都有时, 字幕帖那条做主条目 (只在番号组内部稳定排序)
        rows_of_number = sorted(rows_of_number, key=lambda r: r.resource_id not in with_subtitle)
        # 同番号不同帖子里的同一条链接 (来源与内容都相同) 只留一条, 别的帖子记在 also_in 里
        merged: dict[tuple[str, str], LinkRow] = {}
        also: dict[tuple[str, str], list[ForumLinkPost]] = {}
        for link in rows_of_number:
            dup_key = (link.source, link.value)
            if dup_key not in merged:
                merged[dup_key] = link
            else:
                post = resources.get(link.resource_id)
                also.setdefault(dup_key, []).append(
                    ForumLinkPost(
                        resource_id=link.resource_id,
                        title=post.title if post else None,
                    )
                )
        chosen = _order_group(
            list(merged.values()),
            with_subtitle,
            priority,
            first_only=first_only,
            post_order=forum_cfg.post_order,
            quality_rank=quality_rank,
        )
        groups.append(
            ForumLinkGroup(
                number=key,
                has_subtitle=any(link.resource_id in with_subtitle for link in rows_of_number),
                links=[
                    ForumLinkItem(
                        id=link.id or 0,
                        source=ForumSource(link.source),
                        value=link.value,
                        extract_code=link.extract_code,
                        unzip_password=link.unzip_password,
                        decoded_url=link.decoded_url if link.decode_status == DECODE_OK else None,
                        decoded_code=link.decoded_code if link.decode_status == DECODE_OK else None,
                        resource_id=link.resource_id,
                        title=resources[link.resource_id].title if link.resource_id in resources else None,
                        board_name=resources[link.resource_id].board_name if link.resource_id in resources else None,
                        created_at=link.created_at,
                        has_subtitle=link.resource_id in with_subtitle,
                        quality=qualities.get(link.resource_id, ForumQuality.UNKNOWN),
                        suggested_filename=(
                            subtitle_download_name(key, link.value, stems.get(key))
                            if link.source == ForumSource.SUBTITLE.value
                            else None
                        ),
                        also_in=also.get((link.source, link.value), []),
                    )
                    for link in chosen
                ],
            )
        )
    return ForumLinksResponse(items=groups, total=total, priority=priority, post_order=forum_cfg.post_order)


@router.get("/resources/{resource_id}/open")
async def open_forum_post(resource_id: str, repo: RepoDep, config: ConfigDep) -> RedirectResponse:
    """302 跳到原帖 (``forum.base_url`` + ``/resources/<id>``). 论坛地址是 x-secret 字段, 链接列表与状态都不返回它, 界面只拿这个地址在新标签页打开.
    库里没有这个帖子 404; ``base_url`` 为空 409."""
    if await repo.forum_resource_get(resource_id) is None:
        raise HTTPException(status_code=404, detail="没有这个帖子")
    base = config.hot.forum.base_url.strip().rstrip("/")
    if not base:
        raise HTTPException(status_code=409, detail="未设置论坛地址")
    return RedirectResponse(f"{base}/resources/{quote(resource_id, safe='')}", status_code=302)


@router.get("/links/{link_id}/image")
async def forum_link_image(link_id: int, repo: RepoDep, config: ConfigDep) -> FileResponse:
    """百度二维码图片. 只读 ``forum-downloads`` 目录下的图片文件, 路径解析后不在该目录内一律 404 (防路径穿越)."""
    link = await repo.forum_link_get(link_id)
    if link is None or link.source != ForumSource.BAIDU_QR.value:
        raise HTTPException(status_code=404, detail="没有这张图片")
    data_dir = config.cold.data_dir
    root = (data_dir / DOWNLOADS_SUBDIR).resolve()
    try:
        path = (data_dir / link.value).resolve()
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=404, detail="没有这张图片") from exc
    media_type = _IMAGE_SUFFIXES.get(path.suffix.casefold())
    if media_type is None or not path.is_relative_to(root) or not path.is_file():
        raise HTTPException(status_code=404, detail="没有这张图片")
    return FileResponse(Path(path), media_type=media_type, headers={"X-Content-Type-Options": "nosniff"})


@router.get("/links/{link_id}/file")
async def forum_link_file(link_id: int, repo: RepoDep, config: ConfigDep) -> FileResponse:
    """外挂字幕文件下载 (``attachment``). 只读 ``forum-downloads`` 目录下的文件, 路径解析后不在该目录内一律 404 (防路径穿越).

    建议文件名: 片库里有这个番号的影片就用它的视频文件名 + 字幕后缀, 否则用规范番号 + 后缀; 非 ASCII 字符写在 RFC 5987 的 ``filename*`` 里.
    """
    link = await repo.forum_link_get(link_id)
    if link is None or link.source != ForumSource.SUBTITLE.value:
        raise HTTPException(status_code=404, detail="没有这个字幕文件")
    data_dir = config.cold.data_dir
    root = (data_dir / DOWNLOADS_SUBDIR).resolve()
    try:
        path = (data_dir / link.value).resolve()
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=404, detail="没有这个字幕文件") from exc
    if not path.is_relative_to(root) or not path.is_file() or path.suffix.casefold() not in SUBTITLE_SUFFIXES:
        raise HTTPException(status_code=404, detail="没有这个字幕文件")
    stems = await repo.forum_library_video_stems([link.number])
    name = subtitle_download_name(link.number, path.name, stems.get(number_key(link.number)))
    return FileResponse(
        Path(path),
        media_type="application/octet-stream",
        headers={"Content-Disposition": content_disposition(name), "X-Content-Type-Options": "nosniff"},
    )
