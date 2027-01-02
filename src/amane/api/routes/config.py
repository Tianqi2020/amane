import asyncio
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import structlog
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ValidationError

from ... import failures  # (fork)
from ...app.runtime import AppRuntime
from ...cloud115.classify import Classifier  # (fork)
from ...config import ConfigManager, HotSettings
from ...config.clear_guard import CLEAR_CONFIRM_KEY, ClearConfirmRequired  # (fork)
from ...config.restart_pending import pending_restart
from ...config.secrets import (
    CONFIRM_KEY,
    SECRET_PLACEHOLDER,
    SecretConfigError,
    check_cross_bindings,
    collect_submitted_secrets,
    redact_secrets,
    redact_urls_fallback,
    restore_masked_urls,
    restore_secrets,
    scrub_with,
)
from ...db import Repository
from ...enums import TaskType  # (fork)
from ...events import Event, EventType
from ...handlers.cloud115 import ensure_rules  # (fork)
from ...library.discard import DiscardError, ensure_outside_libraries
from ...llm.local_service import local_endpoint
from ...llm.service_detect import detect_local_service
from ...secret_scrub import collect_secret_values
from ..config_errors import validation_error_items
from ..deps import ConfigDep, PluginManagerDep, RepoDep, RuntimeDep
from ..human_only import require_ui  # (fork)
from ..support.config_history import (  # (fork)
    config_lock,
    keep_holds,
    plan_revert,
    record_config_change,
    recorded_changes,
    unapplied,
)
from ..ui_session import ui_verdict  # (fork)

logger = structlog.get_logger()

router = APIRouter(prefix="/config", tags=["config"])


async def _check_archive_root(archive_root: str, repo: Repository) -> None:
    """等待上传文件夹不能在任何媒体库之内, 也不能把媒体库包在里面; 抛 ``DiscardError``."""
    if not archive_root:
        return
    libraries = await repo.list_libraries()
    await asyncio.to_thread(
        ensure_outside_libraries, Path(archive_root), [Path(r) for lib in libraries for r in lib.roots]
    )


def public_config(config: ConfigManager) -> dict[str, Any]:
    """对外的设置: 凭据按模型上的 ``x-secret`` 标注遮蔽 (见 ``config/secrets.py``), 其余原样.

    已设置的密钥字段是 ``SECRET_PLACEHOLDER``, 空值保持空; dsn / 代理 / 服务地址只遮蔽密码与 userinfo.
    """
    out = redact_secrets(HotSettings, config.hot.model_dump(mode="json"))
    result = redact_urls_fallback(out)  # 兜底: 漏标的 URL 字段也不带出 userinfo
    assert isinstance(result, dict)
    return result


@router.get("", response_model=None, responses={200: {"model": HotSettings}})
async def get_config(config: ConfigDep) -> dict[str, Any]:
    return public_config(config)


async def fill_detected_command(req: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """启用本机翻译服务而没填可执行文件时, 自动探测并填进补丁; 探测不到就原样放行, 由校验给出字段错误."""
    llm_patch = req.get("llm")
    if not isinstance(llm_patch, dict):
        return req
    ls_patch = llm_patch.get("local_service")
    if not isinstance(ls_patch, dict):
        return req
    cur_llm = current.get("llm", {})
    cur_ls = cur_llm.get("local_service", {})
    if not ls_patch.get("enabled", cur_ls.get("enabled")):
        return req
    if str(ls_patch.get("command", cur_ls.get("command")) or "").strip():
        return req
    base_url = str(llm_patch.get("base_url", cur_llm.get("base_url")) or "")
    endpoint = local_endpoint(base_url) if "***" not in base_url else None
    if endpoint is None:
        return req
    found = await asyncio.to_thread(detect_local_service, endpoint.port)
    if found.best is None:
        return req
    logger.info("local service command auto-detected", source=str(found.candidates[0].source))
    return {**req, "llm": {**llm_patch, "local_service": {**ls_patch, "command": found.best}}}


_KEY_DEPTH = 3
"""日志里键名最多记到第几层 (``scraping.site_config.javdb`` 为止): 再深的 (cookie 名一类用户填的名字) 不记."""
_MISSING = object()
_USER_AGENT_LOG_MAX = 200  # (fork) request_origin
_MASKED = re.compile(r"(?:\*{3})+")
"""整个值就是遮蔽格式 (``***``) 才当没变; 值里碰巧带 ``***`` 不算."""


def _differs(value: Any, current: Any) -> bool:
    """补丁里的值与当前值不同 (只在内存里比, 结果以外什么也不外传). 占位 / 遮蔽过的值当没变; 补丁里的字典是合并, 逐键比."""
    if isinstance(value, str) and (value == SECRET_PLACEHOLDER or _MASKED.fullmatch(value)):
        return False
    if isinstance(value, Mapping) and isinstance(current, Mapping):
        return any(_differs(item, current.get(name, _MISSING)) for name, item in value.items())
    return bool(value != current)


def changed_keys(
    patch: Mapping[str, Any], current: Mapping[str, Any] | None = None, prefix: str = "", depth: int = 1
) -> list[str]:
    """补丁里改动的键名 (点分路径, 如 ``forum.enabled``); **只有键名, 不含值** (凭据不能进日志).

    给了 ``current`` (当前设置的内存副本) 时只留与当前值不同的键; 不给就是提交上来的全部键. 列表与标量算一个叶子."""
    keys: list[str] = []
    for name, value in patch.items():
        path = f"{prefix}{name}"
        here = current.get(name, _MISSING) if current is not None else _MISSING
        if isinstance(value, Mapping) and value and depth < _KEY_DEPTH:
            keys.extend(changed_keys(value, here if isinstance(here, Mapping) else None, f"{path}.", depth + 1))
        elif current is None or _differs(value, here):
            keys.append(path)
    return keys


def log_keys(patch: Mapping[str, Any], current: Mapping[str, Any] | None) -> dict[str, Any]:
    """日志字段: 真正变了的键名 (``keys``); 比较不出来时退回提交上来的键并写明 ``keys_basis=submitted``."""
    if current is not None:
        try:
            return {"keys": changed_keys(patch, current), "keys_basis": "changed"}
        except Exception:
            pass
    return {"keys": changed_keys(patch), "keys_basis": "submitted"}


def request_origin(request: Request) -> dict[str, str]:  # (fork)
    """(fork) 这次保存是谁发的: 来源地址与 User-Agent, 记进保存日志, 查「谁清空了设置」时据此分清设置页与脚本."""
    client = request.client.host if request.client is not None else ""
    return {"client": client, "user_agent": request.headers.get("user-agent", "")[:_USER_AGENT_LOG_MAX]}


def _lost_cookie_sites(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[str]:
    """(fork) 原来存着的 cookie 有值被换掉或清掉的站."""
    old = before.get("scraping", {}).get("site_config", {})
    new = after.get("scraping", {}).get("site_config", {})
    return sorted(
        site
        for site, cfg in old.items()
        if any(
            new.get(site, {}).get("cookie", {}).get(name) != value for name, value in (cfg.get("cookie") or {}).items()
        )
    )


async def _record_replaced_cookies(before: Mapping[str, Any] | None, config: ConfigManager, repo: Repository) -> None:
    """(fork) 登录 cookie 被换掉: 旧值不留档, 修改记录里只写是哪些站."""
    if before is None:
        return
    if sites := _lost_cookie_sites(before, config.hot.model_dump(mode="json")):
        await repo.record_unrestorable(
            kind="cookie_replace",
            title=f"替换登录 Cookie: {'、'.join(sites)}",
            action="update",
            entity="site_cookies",
            reason="旧的 Cookie 值不保留, 恢复不了; 需要的话重新导入或重新登录",
        )


async def save_config_patch(
    req: dict[str, Any],
    config: ConfigManager,
    runtime: AppRuntime,
    repo: Repository,
    *,
    origin: Mapping[str, str] | None = None,  # (fork) request_origin
    locked: bool = False,  # (fork) 调用方已持 ``config_lock``
) -> None:
    """(fork) 同一份设置的读改写排队, 见 ``_save_config_patch``."""
    if locked:
        await _save_config_patch(req, config, runtime, repo, origin=origin)
        return
    async with config_lock(config):
        await _save_config_patch(req, config, runtime, repo, origin=origin)


async def _save_config_patch(
    req: dict[str, Any],
    config: ConfigManager,
    runtime: AppRuntime,
    repo: Repository,
    *,
    origin: Mapping[str, str] | None = None,
) -> None:
    """先用当前会话的插件目录校验新路由和插件配置, 再持久化并重建运行时; 失败时回退并抛 ``HTTPException``.

    请求体里的保留键 ``_confirm_rebind`` (``CONFIRM_KEY``): 用户已确认这些地址改了之后, 已保存的凭据照旧发往新地址.
    (fork) ``_confirm_clear`` (``CLEAR_CONFIRM_KEY``): 用户已确认清空这些已保存的凭据 / 出口; 没确认就清空回 409
    (``detail.code = confirm_clear``, ``detail.paths``), 见 ``config/clear_guard.py``.
    """
    req = dict(req)
    confirmed = req.pop(CONFIRM_KEY, None) or []
    if not isinstance(confirmed, list) or not all(isinstance(x, str) for x in confirmed):
        raise HTTPException(status_code=422, detail=f"{CONFIRM_KEY} 须是路径列表")
    clears = req.pop(CLEAR_CONFIRM_KEY, None) or []  # (fork)
    if not isinstance(clears, list) or not all(isinstance(x, str) for x in clears):
        raise HTTPException(status_code=422, detail=f"{CLEAR_CONFIRM_KEY} 须是路径列表")
    changed_sections = list(req.keys())
    # 本次提交的凭据值 (不论长短) 与已登记的密钥一起用来给错误文本和日志脱敏
    submitted = collect_submitted_secrets(HotSettings, req)

    def scrub(text: str) -> str:
        return scrub_with(text, submitted)

    try:
        before: Mapping[str, Any] | None = config.hot.model_dump(mode="json")
    except Exception:
        before = None
    logger.info("config update requested", sections=changed_sections, **log_keys(req, before), **(origin or {}))

    try:
        # 前端把没动过的密钥原样带回占位: 换回当前原值, 占位永远不写进配置. 空串 / null 才是清除.
        # 地址变了而密钥没重填 (或占位指向了别的主机) 抛 SecretConfigError (ValueError), 回 422.
        current = config.hot.model_dump(mode="json")
        req = await fill_detected_command(req, current)
        req = restore_secrets(HotSettings, req, current)
        # GET 兜底遮蔽过、模型上没标注的地址: 原样带回换回原值, 仍带 *** 的拒绝
        req = restore_masked_urls(req, current)
        preview = config.preview(req, confirm_clear=clears)
        preview_dump = preview.model_dump(mode="json")
        submitted = [*submitted, *collect_secret_values(preview_dump)]
        # 跨段绑定: solver 地址改了而站点 cookie / 代理凭据会被沿用, 须带确认
        check_cross_bindings(HotSettings, preview_dump, current, frozenset(confirmed))
        if runtime.plugin_manager is not None:
            runtime.plugin_manager.validate_hot_settings(preview, require_available=False)
        if "discard" in req:
            await _check_archive_root(preview.discard.archive_root, repo)
    except ClearConfirmRequired as e:  # (fork) 先于 ValueError: 回 409 让设置页弹窗确认
        logger.warning(
            "config update needs clear confirmation", paths=e.paths, sections=changed_sections, **(origin or {})
        )
        raise HTTPException(
            status_code=409, detail={"code": "confirm_clear", "paths": e.paths, "message": str(e)}
        ) from e
    except ValidationError as e:
        # 逐字段的中文说明: 前端挂到对应字段下 (见 config_errors.py); 日志里仍记原文 (已脱敏)
        logger.warning("config update rejected", error=scrub(str(e)), sections=changed_sections)
        raise HTTPException(status_code=422, detail=validation_error_items(e, scrub)) from e
    except SecretConfigError as e:  # (fork) 知道是哪一项就挂到字段下, 形状同上
        logger.warning("config update rejected", error=scrub(str(e)), sections=changed_sections)
        detail: Any = [{"field_path": scrub(".".join(e.path)), "message": scrub(str(e))}] if e.path else scrub(str(e))
        raise HTTPException(status_code=422, detail=detail) from e
    except (KeyError, ValueError, DiscardError) as e:
        logger.warning(
            "config update rejected", error=scrub(type(e).__name__ + ": " + str(e)), sections=changed_sections
        )
        raise HTTPException(status_code=422, detail=scrub(str(e))) from e

    snapshot = config.snapshot()
    keep_holds(req, current["worker"]["held_types"], list(config.hot.worker.held_types))  # (fork)
    config.update(req, confirm_clear=clears)
    try:
        rebuilt = await runtime.apply_rebuild(skip_if_unchanged=True)
    except Exception as e:
        # 保存后重建失败: 不回退的话, 下次启动会因同一份配置再次失败, 应用起不来.
        logger.error(
            "runtime rebuild failed, config rolled back", error=scrub(str(e)), sections=changed_sections, exc_info=True
        )
        config.restore(snapshot)
        restored = "已恢复为原有设置"
        try:
            await runtime.apply_rebuild()
        except Exception as rebuild_error:
            logger.error("runtime rebuild after rollback failed", exc_info=True)
            restored = "原有设置已写回, 但也没能重新应用, 请重启软件"  # (fork)
            failures.note("config_rollback", "改设置失败后原设置也没能重新应用, 请重启软件", rebuild_error, threshold=1)
        raise HTTPException(status_code=422, detail=scrub(f"新设置无法应用, {restored}: {e}")) from e
    logger.info(
        "runtime rebuilt after config update" if rebuilt else "runtime rebuild skipped", sections=changed_sections
    )
    try:  # (fork) 设置已经生效: 记录写不进只告警, 后面的重判、规则重写、通知照跑
        await _record_replaced_cookies(before, config, repo)
    except Exception as e:
        logger.warning("cookie replacement not recorded", error=scrub(str(e)))
    if before is not None:  # (fork) 前后值记进修改记录, 可改回
        await record_config_change(repo, dict(before), config.hot.model_dump(mode="json"))

    # 片长核对容差变了: 后台按新值重判已有数据 (只用已存的时长与标称片长; 与评分重算同一做法, 保存时自动触发).
    if runtime.schedule_duration_recheck():
        logger.info("duration recheck scheduled after config update")

    # (fork) 115 分类规则改了: 保存时把索引按新规则写回 (预览接口只读)
    scan = await repo.cloud115_latest_scan()
    if scan is not None:
        await ensure_rules(repo, Classifier.from_config(config.hot.cloud115), scan.rules_fp)

    await runtime.event_bus.broadcast(Event(type=EventType.LOG, data={"type": "config.updated"}))


@router.patch("", response_model=None, responses={200: {"model": HotSettings}})
async def update_config(
    req: dict[str, Any], request: Request, config: ConfigDep, runtime: RuntimeDep, repo: RepoDep
) -> dict[str, Any]:
    # (fork, Q501) 从「挡住的任务类型」里拿掉整理只认界面: 整理只由用户本人发起
    releases = TaskType.ORGANIZE in config.hot.worker.held_types and _releases_organize(req)
    if releases:
        require_ui(request)
    try:
        await save_config_patch(req, config, runtime, repo, origin=request_origin(request))  # (fork) origin
    finally:  # (fork) 设置生效后的步骤出错也要记下是谁放行的
        if releases and TaskType.ORGANIZE not in config.hot.worker.held_types:
            await runtime.ui_sessions.note_organize_released(ui_verdict(request).session_id)
    return public_config(config)


def _releases_organize(patch: dict[str, Any]) -> bool:
    """(fork) 这次补丁应用后整理还在不在 ``worker.held_types`` 里. ``worker`` 或该字段置空 = 回到默认 (不挡)."""
    if "worker" not in patch:
        return False
    worker = patch["worker"]
    if not isinstance(worker, dict):
        return True
    if "held_types" not in worker:
        return False
    held = worker["held_types"]
    return not isinstance(held, list) or TaskType.ORGANIZE not in held


class ConfigRevertResponse(BaseModel):
    """(fork) 改回设置的结果."""

    reverted: int
    skipped: list[str]


class RestartPendingResponse(BaseModel):
    """(fork) 改了但要重启才生效的设置."""

    fields: list[str]
    """字段路径 (如 ``watcher.poll_interval_seconds``), 只给路径不给值."""
    can_restart: bool
    """有监督者在场, 可以从界面直接重启 (``POST /system/restart``)."""


@router.post("/history/{record_id}/revert")
async def revert_config_change(
    record_id: int, request: Request, config: ConfigDep, runtime: RuntimeDep, repo: RepoDep
) -> ConfigRevertResponse:
    """(fork) 只把这次变了的那几项改回改之前的值; 走与保存设置一样的校验, 改回本身也记一条."""
    async with config_lock(config):  # 读现值到写回之间不让别的保存 / 暂停插进来
        items = await recorded_changes(repo, record_id)
        if items is None:
            raise HTTPException(status_code=409, detail="这条记录改不回: 不是设置改动、已经改回过, 或留档不在了")
        plan = plan_revert(items, public_config(config))
        if plan.reverted:
            await save_config_patch(plan.patch, config, runtime, repo, origin=request_origin(request), locked=True)
            unapplied(plan, public_config(config))
    if not plan.skipped:
        await repo.mark_undo_restored(record_id)
    return ConfigRevertResponse(reverted=plan.reverted, skipped=plan.skipped)


@router.get("/restart-pending", response_model=RestartPendingResponse)
async def get_restart_pending(config: ConfigDep) -> RestartPendingResponse:
    """(fork) 标了重启生效 (``x-apply: restart``) 的设置里, 当前值与本次启动时不同的项."""
    return RestartPendingResponse(
        fields=pending_restart(config.startup_hot, config.hot), can_restart=config.cold.supervised
    )


@router.get("/schema")
async def get_config_schema(plugin_manager: PluginManagerDep) -> dict:
    return plugin_manager.augment_config_schema(HotSettings.model_json_schema())
