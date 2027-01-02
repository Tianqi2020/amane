"""(fork) 「标记 / 人工判定」类写接口只认本人: 界面里点的放行; 脚本要同时报名字 (``X-Amane-Operator``)
并带上用户同意的原话 (``X-Amane-Approval``), 否则 403. 应用内智能体不经 HTTP 调工具, 不受影响.
会改动、删除片库内容的接口 (换片、115 整理、删文件与媒体库) 同样只认本人.

整条接口受限的列在 ``HUMAN_ONLY`` / ``HUMAN_ONLY_TOOLS``. 按请求内容判断的 (``GUARDED_TASK_TYPES``、
``touches_library_guard``、``provenance/redo`` 的 ``nfo_write``、``requeue-organize`` 的实际执行) 在路由里调 ``require_approval``.

「界面」只认配对过的浏览器凭据 (``api/ui_session.py``), 请求头自称浏览器不算. ``UI_ONLY`` 与放行整理类型的请求只认界面
(``require_ui``), 原话和无人模式都不行. 无人模式 (``api/unattended.py``) 开着时, 本机脚本报了名字即可过 ``require_approval``,
整理 (``organize=True``) 与不可恢复的永久删除 (``ATTENDED_ONLY``) 除外.

每个 ``/api`` 写接口须在 ``HUMAN_ONLY`` 或 ``SCRIPT_ALLOWED`` 里, 工具派发的每个工具须在 ``HUMAN_ONLY_TOOLS`` 或
``SCRIPT_TOOLS`` 里 (``tests/api/test_human_only.py``). 路径是带 ``/api`` 的路由模板.
"""

import os
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any, Final

from fastapi import HTTPException
from fastapi.routing import iter_route_contexts
from pydantic import BaseModel
from starlette.requests import HTTPConnection

from ..config.access import is_loopback_client
from ..enums import TaskType
from ..operator_context import AUTOMATION, UI, UNATTENDED, approval_text, declared_name, mark_consent
from .client_access import scope_client_host
from .ui_session import request_operator, ui_verdict
from .unattended import describe

if TYPE_CHECKING:
    from fastapi import FastAPI

E2E_ENV: Final = "AMANE_E2E"
"""浏览器测试用: 值为 ``1`` 时自动化浏览器按界面放行. 只由 ``web/e2e`` 起后端时设置, 默认关."""
REFUSAL: Final = (
    "这一步是标记 / 人工判定，只认界面里点的，或带上用户同意的原话（X-Amane-Approval）和名字（X-Amane-Operator）"
)
UI_ONLY_REFUSAL: Final = "这一步只认界面里点的（已配对的浏览器），原话和无人模式都不行"
UI_STATE_HEADER: Final = "X-Amane-UI-Session"
"""因界面凭据缺失或失效被拒时带上: 前端据此续取令牌或弹配对框."""
TOOL_ROUTE: Final = ("POST", "/api/tools/{name}")
"""工具派发: 按工具名判定 (``HUMAN_ONLY_TOOLS``)."""
GUARDED_TASK_TYPES: Final[frozenset[TaskType]] = frozenset(
    {
        TaskType.ORGANIZE,
        TaskType.DELETE,
        TaskType.LEGACY_CLEANUP,
        TaskType.DISCARD,
        TaskType.DISCARD_RESTORE,
        TaskType.DISCARD_MOVIE_NFO,
        TaskType.DISCARD_DATA_PACK,
        TaskType.TEST_MODE_UNDO,
        TaskType.NFO_FIELD_SYNC,
        TaskType.FILE_MARKS,
        TaskType.TRANSCODE_REPLACE,
        TaskType.CLOUD115_APPLY,
        # 改分类与演员资料、改图、写 Emby、删库记录和缓存
        TaskType.GENRE_CANONICALIZE,
        TaskType.FACET_NAMES_SYNC,
        TaskType.FACET_DEDUP,
        TaskType.ACTOR_DUP_MERGE,
        TaskType.POSTER_UPSCALE,
        TaskType.UPSCALE,
        TaskType.ACTOR_PUSH,
        TaskType.CLEANUP,
    }
)
"""会改写、挪动或删除片库与 115 上文件的任务类型: 提交、重试、重做都只认本人."""
_NFO_BY_FIELD: Final = frozenset(
    {TaskType.ACTOR_SCRAPE, TaskType.ACTOR_DUP_MERGE, TaskType.FACET_DEDUP, TaskType.REVIEW_REJUDGE}
)
_NFO_ALWAYS: Final = frozenset({TaskType.NFO_TAG_REPAIR, TaskType.TAG_TRANSLATION_REPAIR})
NFO_SYNC_TASK_TYPES: Final = _NFO_BY_FIELD | _NFO_ALWAYS | {TaskType.TAG_TRANSLATE_LEFTOVER}
"""做的过程中可能自己再排 NFO 同步 (改库目录里的 NFO) 的任务类型; 设置 ``facet_dedup.sync_nfo`` 开着时, 见 ``syncs_nfo``."""


def syncs_nfo(task_type: TaskType, payload: BaseModel | Mapping[str, Any] | None) -> bool:
    """这个任务做下去会不会自己排 NFO 同步 (不看设置开关). 内部排出的同步任务沿用发起时的审批, 所以在发起处查."""
    if task_type not in NFO_SYNC_TASK_TYPES:
        return False
    if task_type in _NFO_ALWAYS:
        return True
    fields = payload.model_dump() if isinstance(payload, BaseModel) else dict(payload or {})
    if task_type == TaskType.TAG_TRANSLATE_LEFTOVER:
        return not fields.get("dry_run", False)
    if task_type == TaskType.ACTOR_DUP_MERGE:
        return bool(fields.get("sync_nfo")) and not fields.get("dry_run", True)
    return bool(fields.get("sync_nfo")) and not fields.get("dry_run", False)


_LIBRARY_GUARDED_FIELDS: Final = frozenset(
    {
        "path",
        "extra_paths",
        "auto_organize",
        "move_mode",
        "organize_target_id",
        "organize_target_path",
        "misfit_target_id",
        "misfit_target_path",
    }
)


def touches_library_guard(fields: Iterable[str]) -> bool:
    """修改媒体库的字段里有没有决定整理行为的 (扫描路径、自动整理、去向、移动方式、各命名模板)."""
    return any(f in _LIBRARY_GUARDED_FIELDS or f.endswith("_template") for f in fields)


def _routes(method: str, *paths: str) -> list[tuple[str, str]]:
    return [(method, f"/api{path}") for path in paths]


HUMAN_ONLY: Final[frozenset[tuple[str, str]]] = frozenset(
    [
        # 各类待审的决定, 及撤销决定
        *_routes(
            "POST",
            "/identity-reviews/{review_id}/resolve",
            "/nfo-reviews/{review_id}/resolve",
            "/duplicate-reviews/{review_id}/resolve",
            "/series-folder-reviews/{review_id}/resolve",
            "/facet-dedup-reviews/batch-confirm",
            "/facet-dedup-reviews/{review_id}/merge",
            "/facet-dedup-reviews/manual-merge",
            "/facet-dedup-reviews/{review_id}/reject",
            "/facet-dedup-reviews/{review_id}/undo",
            "/unmask-records/groups/resolve",
            "/unmask-records/{record_id}/resolve",
            "/reviews/actor-field/{review_id}/resolve",
            "/reviews/actor-field/{review_id}/adopt",
            "/reviews/actor-field/{review_id}/split",
            "/reviews/actor-field/{review_id}/reject",
            "/reviews/images/groups/{metadata_id}/resolve",
            "/reviews/images/{review_id}/resolve",
            "/reviews/unresolved/release",
            "/reviews/rejudge-log/undo",
            "/reviews/rejudge-log/undo-image-film",
            "/reviews/rejudge-log/{log_id}/undo",
            "/review-suggestions/{kind}/batch-confirm",
            "/costars/groups/decide",
            "/costars/{record_id}/adopt",
            "/costars/{record_id}/revoke",
            "/costars/{record_id}/unrevoke",
            "/metadata/{metadata_id}/costars/revoke",
            "/lineage/movie/{metadata_id}/choose-source",
            "/placeholders/verdict",
        ),
        # 改设置, 挡住与放行任务类型. 按请求内容判断会不会排整理任务的接口, 在路由里调 ``require_approval``
        *_routes("PATCH", "/config"),
        *_routes("POST", "/config/history/{record_id}/revert", "/tasks/worker/hold", "/tasks/worker/release"),
        *_routes("DELETE", "/reviews/unresolved/release/{metadata_id}"),
        # 撤销记录: 把数据改回旧值
        *_routes("POST", "/undo/{record_id}/restore", "/undo/batch/{batch}/restore"),
        # 分类、标签与名称
        *_routes("PUT", "/genres/{code}/name", "/genres/mappings", "/localized-names"),
        *_routes("DELETE", "/genres/{code}/name", "/genres/mappings", "/facets/names-reverts/{revert_id}"),
        *_routes("POST", "/genres/changes/{change_id}/revert"),
        *_routes("PATCH", "/tag-translations/{translation_id}", "/facets/{kind}/{facet_id}"),
        *_routes("POST", "/facets/{kind}/batch", "/facets/{kind}/merge", "/facets/{kind}/rules/batch/delete"),
        *_routes("POST", "/facets/{kind}/locked-pending/apply"),  # (fork) 强改用户锁住的字段
        # 演员
        *_routes("PATCH", "/actors/{actor_id}"),
        *_routes("PUT", "/actors/{actor_id}/locks"),
        *_routes(
            "POST",
            "/actors/batch",
            "/actors/batch/gender",
            "/actors/batch/user-tags",
            "/actors/{actor_id}/trusted-sites",
            "/actors/{actor_id}/clear-person",
            "/actors/{actor_id}/image",
            "/actors/{actor_id}/crop-avatar",
            "/actors/withdraw-batches/{batch_id}/revert",
        ),
        *_routes("DELETE", "/actors/{actor_id}/trusted-sites/{site}"),
        # 改动或删除片库、115 上的文件, 删除媒体库; 新建媒体库 (路径与整理设置必在请求里)
        *_routes(
            "POST",
            "/libraries",
            "/media/batch/delete",
            "/test-mode/commit",
            "/transcode/replace",
            "/transcode/restore",
            "/cloud115/apply",
            "/cloud115/batches/{batch}/undo",
            "/cloud115/repack/originals/{original_id}/undo",
            "/cloud115/repack/holds/confirm",
            "/cloud115/staging/orphans/delete",  # (fork, Q511)
            # 永久删库里的回收目录、把弃置的片放回片库、让弃置包永久解不开、确认或移除封存的备份 (之后会真删)
            "/data-usage/clear",
            "/cloud115/jobs/undiscard",
            "/discard/keys/{key_id}/retire",
            "/data-usage/backups/confirm",
            "/data-usage/backups/sealed/remove",
            # 改写或永久删片库里的文件: NFO 与海报批量改写、补写弃置片的 movie.nfo、测试模式撤回与清残留
            "/media/batch/restore-nfo",
            "/media/batch/update-file-marks",
            "/media/batch/update-nfo-rating",
            "/metadata/discard/movie-nfo/backfill",
            "/metadata/discard/data-pack/backfill",  # 往 115 待上传目录写数据包
            "/test-mode/undo",
            "/test-mode/clear-residues",
            # 清空回收站: 永久删除
            "/libraries/{library_id}/image-trash/purge",
            # 写外部账号 (JavLibrary「我想要」)、写 115 (重新打包、上传)、跑外来代码 (装插件、装卸依赖)
            "/downloads",
            "/downloads/cancel",
            "/downloads/research",
            "/cloud115/repack/start",
            "/transcode/upload",
            "/plugins",
            "/dependencies/{name}/{action}",
            "/system/restart",
            # 记成导出过的钥匙视为已备份, 之后后台会删 115 上的原件
            "/discard/keys/export",
            "/discard/keys/export/saved",
        ),
        *_routes("DELETE", "/downloads/{number}"),
        *_routes("DELETE", "/media/{media_id}", "/libraries/{library_id}"),
        # 影片与文件
        *_routes("PATCH", "/metadata/{metadata_id}", "/media/{media_id}", "/cloud115/files/{file_id}"),
        *_routes(
            "PUT",
            "/metadata/{metadata_id}/locks",
            "/metadata/{metadata_id}/pinned-urls/{site}",
            "/release-versions/movie/{metadata_id}",
            "/cloud115/repack/originals/{original_id}/number",
            "/series-catalogs/works/{work_id}/kind",
            "/series-catalogs/{catalog_id}/formats",
            "/series-catalogs/{catalog_id}/sources",
        ),
        *_routes("DELETE", "/javlibrary-sync/decisions/history"),  # (fork)
        *_routes(
            "DELETE",
            "/metadata/{metadata_id}",
            "/discard/keys/{key_id}",
            "/metadata/discarded-data",
            "/metadata/{metadata_id}/discarded-data",
            "/metadata/{metadata_id}/pinned-urls/{site}",
        ),
        *_routes(
            "POST",
            "/metadata/batch",
            "/metadata/batch/user-tags",
            "/metadata/merge-entries",
            "/metadata/{metadata_id}/merge",
            "/metadata/{metadata_id}/images/{kind}",
            "/metadata/{metadata_id}/crop-poster",
            "/metadata/{metadata_id}/discard",
            "/metadata/discard/batch",
            "/metadata/{metadata_id}/discard/restore",
            "/metadata/discard/restore/batch",
            "/compilations/movie/{metadata_id}/links",
            "/media/batch/stereo-format",
            "/cloud115/repack/originals/retry",
            "/cloud115/repack/originals/ignore",
            "/cloud115/jobs/{job_id}/accept",
            "/cloud115/jobs/{job_id}/replace-old-task",  # (fork) 撤 115 上的离线任务, 放不回
            "/javlibrary-sync/decisions",  # (fork) 差异决定: 人工判定
        ),
        # 应用内智能体的对话回合: 用户在界面里叫它改
        *_routes("POST", "/agent/sessions/{session_id}/agui"),
        # (Q501) 只认界面那一档 (``UI_ONLY``)
        *_routes("POST", "/ui-session/approve", "/ui-session/sessions/revoke-others", "/unattended/enable"),
        *_routes("DELETE", "/ui-session/sessions/{session_id}"),
    ]
)

UI_ONLY: Final[frozenset[tuple[str, str]]] = frozenset(
    [
        # 批准别的浏览器、撤销已配对的浏览器、打开无人模式: 脚本做得到就等于没拦
        *_routes("POST", "/ui-session/approve", "/ui-session/sessions/revoke-others", "/unattended/enable"),
        *_routes("DELETE", "/ui-session/sessions/{session_id}"),
        # 应用内智能体的对话回合: 回合里会通过待批准的工具调用
        *_routes("POST", "/agent/sessions/{session_id}/agui"),
    ]
)
"""``HUMAN_ONLY`` 的子集: 只认界面. 放行整理类型 (``/tasks/worker/release``、``PATCH /config``) 按请求内容在路由里调 ``require_ui``."""

ATTENDED_ONLY: Final[frozenset[tuple[str, str]]] = frozenset(
    [
        # 永久删除、不可恢复: 无人模式也要逐次带原话
        *_routes("POST", "/test-mode/commit", "/test-mode/clear-residues", "/data-usage/clear"),
        *_routes("POST", "/libraries/{library_id}/image-trash/purge", "/discard/keys/{key_id}/retire"),
        *_routes("POST", "/cloud115/repack/holds/confirm"),
        *_routes("DELETE", "/discard/keys/{key_id}"),
    ]
)
"""``HUMAN_ONLY`` 的子集: 无人模式不放行."""

HUMAN_ONLY_TOOLS: Final[frozenset[str]] = frozenset(
    {
        "add_actor_alias",
        "remove_actor_alias",
        "set_actor_display_name",
        "update_actor",
        "set_actor_locks",
        "batch_actor_user_tags",
        "rename_facet",
        "merge_facets",
        "batch_delete_facets",
        "batch_delete_facet_rules",
        "update_metadata",
        "set_metadata_locks",
        "batch_user_tags",
        "merge_metadata",
        "delete_metadata",
        "batch_delete_metadata",
        "create_library",
        "delete_library",
    }
)

READ_ONLY_TOOLS: Final[frozenset[str]] = frozenset(
    {
        "sql_explore",
        "semantic_search",
        "inspect_result",
        "get_actor_aliases",
        "resolve_actor_name",
        "list_facet_rules",
        "list_feeds",
        "get_feed",
        "list_feed_items",
        "list_schedules",
        "get_schedule",
        "get_routine_submission_schema",
        "get_task_submission_schema",
    }
)
"""不写库的工具: 调用不记总记录."""

SCRIPT_TOOLS: Final[frozenset[str]] = READ_ONLY_TOOLS | frozenset(
    {
        # 写查询预设
        "sql_deliver",
        # 任务与例行任务
        "submit_task",
        "cancel_task",
        "retry_task",
        "enqueue_scrape",
        "enqueue_actor_scrape",
        "enqueue_library_refresh",
        "create_schedule",
        "update_schedule",
        "trigger_schedule",
        "delete_schedule",
        # 订阅源、媒体库、评论、查询预设、用户标签定义
        "create_feed",
        "update_feed",
        "poll_feed",
        "delete_feed",
        "batch_feed_items",
        "update_library",  # 改整理相关字段时按请求内容另查
        "create_comment",
        "update_comment",
        "delete_comment",
        "update_saved_query",
        "delete_saved_queries",
        "ensure_user_tags",
    }
)

READ_ONLY_POSTS: Final[tuple[str, ...]] = (  # (fork, Q620) 不进修改记录 (``api/middleware.py``)
    "/transcode/originals",
    "/cloud115/originals",
    "/libraries/{library_id}/cleanup/selection",
    "/media/batch/nfo-backups",
    "/sources/duplicate-pages/preview",
    "/data-usage/backups/sealed/contents",
    "/data-usage/backups/confirm-preview",
    "/localized-names/lookup",
)
"""用 POST 传参数的只读查询: 不改任何东西."""
SCRIPT_ALLOWED: Final[tuple[tuple[str, tuple[tuple[str, str], ...]], ...]] = (
    ("只读查询: 用 POST 传参数, 不改任何东西", tuple(_routes("POST", *READ_ONLY_POSTS))),
    ("工具派发: 本身按工具名判定, 受限任务类型与媒体库字段另查", (TOOL_ROUTE,)),
    (
        "界面配对的发起与领取; 本身不给脚本任何权限. 无人模式只给关 (收紧)",
        tuple(
            _routes(
                "POST",
                "/ui-session/launch",
                "/ui-session/pair",
                "/ui-session/requests",
                "/ui-session/requests/claim",
                "/unattended/disable",
            )
        ),
    ),
    (
        "设置与登录: 程序运行参数, 不是对影片、演员、分类的判定",
        (
            *_routes(
                "POST",
                "/config/sites/{site}/cookies/import",
                "/config/sites/{site}/cookies/test",
                "/config/sites/{site}/login-circuit/retry",
                "/config/sites/{site}/corner-window/open",
                "/config/sites/{site}/login",
                "/cloud115/login/password",
                "/cloud115/login/sms",
                "/cloud115/login/qrcode",
                "/cloud115/login/qrcode/confirm",  # (fork, Q606) 登录与检查登录从 GET 改成写请求
                "/cloud115/login/check",
                "/forum/login",
            ),
            *_routes("DELETE", "/config/sites/{site}/login", "/cloud115/login", "/forum/login"),
        ),
    ),
    (
        "排任务、控制任务与队列: 结果由程序按规则算出 (整理、删除、清理旧版产物任务另查)",
        (
            *_routes(
                "POST",
                "/tasks",
                "/tasks/retranslate",
                "/tasks/worker/pause",
                "/tasks/worker/resume",
                "/tasks/resume",
                "/tasks/batch",
                "/tasks/batch/submit",
                "/tasks/{task_id}/redo-failed",
                "/task-groups/clear",
                "/task-groups/{group_id}/clear",
                "/schedules",
                "/schedules/{schedule_id}/trigger",
                "/online-backfill/retry",
                "/online-backfill/start",
                "/online-backfill/stop",
                "/online-backfill/nosource/retry",
                "/online-backfill/nosource/rescan",
                "/metadata/{metadata_id}/source-gaps/retry",
                "/metadata/batch/scrape",
                "/metadata/{metadata_id}/discard/restore-internal",
                "/nfo-reviews/readjudicate",
                "/nfo-reviews/retry",
                "/nfo-reviews/retry/cancel",
                "/provenance/redo",
                "/reviews/unresolved/requeue-organize",
                "/review-suggestions/{kind}/suggest",
                "/reviews/{kind}/rejudge",
                "/recompute",
                "/recompute/adopt",
                "/recompute/rescrape",
                "/lineage/trace",
                "/lineage/rescrape",
                "/lineage/site-gaps/rescrape",
                "/lineage/backfill",
                "/actors/site-backfill",
                "/actors/recompute",
                "/actors/{actor_id}/scrape",
                "/actors/{actor_id}/translate-overview",
                "/compilations/movie/{metadata_id}/sound",
                "/compilations/sync",
                "/community-cast/films/{number}/refresh",
                "/community-cast/actors/{actor_id}/discover",
                "/community-cast/actresses/{actress_id}/works/refresh",
                "/javlibrary-sync/run",
                "/javlibrary-sync/emby-watched",
                "/performer-flag/sync",
                "/outputs/check",
                "/outputs/stale-check",
                "/localized-names/generate",
                "/localized-names/refresh-wiki",
            ),
            *_routes("PATCH", "/schedules/{schedule_id}"),
            *_routes("DELETE", "/schedules/{schedule_id}"),
        ),
    ),
    (
        "下载、搜索与订阅: 要取什么, 不改片库资料",
        (
            *_routes(
                "POST",
                "/downloads/start",
                "/forum/run",
                "/forum/tracking",
                "/feeds",
                "/feeds/{feed_id}/poll",
                "/feeds/{feed_id}/items/batch",
                "/series-catalogs/seen",
                "/series-catalogs/subscription",
                "/series-catalogs/by-series/{series_id}/subscription",
            ),
            *_routes("PATCH", "/feeds/{feed_id}"),
            *_routes("DELETE", "/forum/tracking/{number}", "/feeds/{feed_id}"),
        ),
    ),
    (
        "115 与转码作业: 按清单执行文件操作",
        (
            *_routes(
                "POST",
                "/cloud115/scan",
                "/cloud115/scan/stop",
                "/cloud115/jobs/pause",
                "/cloud115/jobs/resume",
                "/cloud115/jobs/cancel",
                "/cloud115/jobs/retry",
                "/cloud115/jobs/upload",
                "/cloud115/jobs/fetch",
                "/cloud115/jobs/relocate",
                "/cloud115/jobs/cloud",
                "/cloud115/jobs/{job_id}/another-post",
                "/cloud115/jobs/{job_id}/fetch",
                "/cloud115/jobs/cloud-move",
                "/cloud115/repack/pause",
                "/cloud115/repack/abort",
                "/cloud115/repack/check",
                "/transcode/pause",
                "/transcode/resume",
                "/transcode/originals/move",
                "/transcode",
                "/transcode/retry",
                "/transcode/cancel",
                "/transcode/recompare",
                "/transcode/{job_id}/top",
                "/transcode/drop-output",
            ),
        ),
    ),
    (
        "媒体库与本地文件维护 (改媒体库的整理相关字段另查)",
        (
            *_routes(
                "POST",
                "/libraries/{library_id}/image-trash/restore",
                "/libraries/{library_id}/legacy-cleanup/preview",
                "/webhooks/clouddrive",
            ),
            *_routes("PATCH", "/libraries/{library_id}"),
        ),
    ),
    (
        "来源快照、缓存、备份与自动结果的整理",
        (
            *_routes(
                "POST",
                "/sources/purge",
                "/sources/duplicate-pages/remove",
                "/sources/purges/{purge_id}/restore",
                "/sources/backfill",
                "/sources/pages-check",
                "/sources/pages-check/rescrape",
                "/maintenance/orphans",
                "/maintenance/rescue-filled/revert",
                "/placeholders/scan",
                "/placeholders/auto-undo",
                "/data-usage/backups/dismiss",
                "/data-usage/backups/dismiss-missing",
            ),
        ),
    ),
    (
        "程序本身: 插件、依赖、服务、告警与密钥",
        (
            *_routes(
                "POST",
                "/plugins/reload",
                "/dependencies/check",
                "/connections/{item_id}/check",
                "/network/check",
                "/llm/service/start",
                "/llm/service/stop",
                "/llm/service/restart",
                "/semantic/release",
                "/system/alerts/manual-ops/dismiss",
                "/system/alerts/manual-ops/retry",
                "/system/alerts/background/dismiss",
                "/system/startup-steps/{key}/retry",
                "/discard/keys/import",
            ),
            *_routes("PATCH", "/plugins/{plugin_id}"),
            *_routes("DELETE", "/plugins/{plugin_id}"),
        ),
    ),
    (
        "评论、查询预设、用户标签定义与智能体会话本身",
        (
            *_routes(
                "POST",
                "/metadata/{metadata_id}/comments",
                "/saved-queries",
                "/saved-queries/batch",
                "/facets/user_tag",
                "/agent/sessions",
                "/agent/sessions/{session_id}/title",
                "/agent/sessions/{session_id}/agui/cancel",
            ),
            *_routes("PATCH", "/comments/{comment_id}", "/saved-queries/{query_id}", "/agent/sessions/{session_id}"),
            *_routes("DELETE", "/comments/{comment_id}", "/agent/sessions/{session_id}"),
        ),
    ),
)


def e2e_mode() -> bool:
    return os.environ.get(E2E_ENV) == "1"


def route_templates(app: FastAPI) -> dict[int, str]:
    """路由对象 (按 ``id``) 到带前缀的路由模板: 请求里的 ``scope["route"]`` 是不带前缀的原路由."""
    return {id(context.original_route): context.path for context in iter_route_contexts(app.routes) if context.path}


def is_human_only(method: str, template: str, path_params: Mapping[str, Any]) -> bool:
    if (method, template) == TOOL_ROUTE:
        return path_params.get("name") in HUMAN_ONLY_TOOLS
    return (method, template) in HUMAN_ONLY


def _accept(connection: HTTPConnection, consent: str, approval: str | None = None) -> None:
    connection.state.amane_consent = consent
    if approval is not None:
        connection.state.amane_approval = approval
    mark_consent(consent, approval)


def _refused(connection: HTTPConnection, detail: str) -> HTTPException:
    headers = None
    status = ui_verdict(connection).status
    if status != "ok" and declared_name(connection.headers) is None:  # 像是浏览器发的: 告诉前端为什么
        headers = {UI_STATE_HEADER: status}
    return HTTPException(status_code=403, detail=detail, headers=headers)


def _ui_consent(connection: HTTPConnection) -> str | None:
    operator = request_operator(connection)
    if operator == UI:
        return "ui"
    return "e2e" if operator == AUTOMATION and e2e_mode() else None


def require_ui(connection: HTTPConnection) -> None:
    """只认界面: 原话和无人模式都不行."""
    consent = _ui_consent(connection)
    if consent is None:
        raise _refused(connection, UI_ONLY_REFUSAL)
    _accept(connection, consent)


def require_approval(connection: HTTPConnection, *, organize: bool = False, attended: bool = False) -> None:
    """界面请求放行; 脚本要同时报名字并带同意原话; 无人模式开着时本机脚本报名字即可 (``organize``、``attended`` 为真时不行); 否则 403.

    放行脚本时把原话 (或无人模式说明) 记在 ``state.amane_approval``, 由总记录写库.
    """
    if (consent := _ui_consent(connection)) is not None:
        _accept(connection, consent)
        return
    named = declared_name(connection.headers) is not None
    approval = approval_text(connection.headers)
    if named and approval is not None:
        _accept(connection, "approval", approval)
        return
    if named and not organize and not attended and is_loopback_client(scope_client_host(connection.scope)):
        grant = connection.scope["app"].state.runtime.unattended.current()
        if grant is not None:
            _accept(connection, UNATTENDED, describe(grant))
            return
    raise _refused(connection, REFUSAL)


def require_nfo_approval(
    connection: HTTPConnection, enabled: bool, task_type: TaskType, payload: BaseModel | Mapping[str, Any] | None
) -> None:
    """``enabled``: 设置 ``facet_dedup.sync_nfo``. 脚本发起会同步 NFO 的事要带同意原话."""
    if enabled and syncs_nfo(task_type, payload):
        require_approval(connection)


async def require_human(connection: HTTPConnection) -> None:
    """app 级依赖: 按匹配到的路由模板查表, 表里的接口走 ``require_approval``."""
    scope = connection.scope
    if scope["type"] != "http":
        return
    app = scope["app"]
    templates: dict[int, str] | None = getattr(app.state, "route_templates", None)
    if templates is None:
        templates = app.state.route_templates = route_templates(app)
    template = templates.get(id(scope.get("route")))
    if template is None:
        return
    if (scope["method"], template) in UI_ONLY:
        require_ui(connection)
    elif is_human_only(scope["method"], template, connection.path_params):
        require_approval(connection, attended=(scope["method"], template) in ATTENDED_ONLY)
