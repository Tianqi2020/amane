import asyncio
from pathlib import Path
from typing import Any

import structlog
from fastapi import APIRouter, HTTPException
from pydantic import ValidationError

from ...app.runtime import AppRuntime
from ...config import ConfigManager, HotSettings
from ...db import Repository
from ...events import Event, EventType
from ...library.discard import DiscardError, ensure_outside_libraries
from ..deps import ConfigDep, PluginManagerDep, RepoDep, RuntimeDep

logger = structlog.get_logger()

router = APIRouter(prefix="/config", tags=["config"])


async def _check_archive_root(archive_root: str, repo: Repository) -> None:
    """等待上传文件夹不能在任何媒体库之内, 也不能把媒体库包在里面; 抛 ``DiscardError``."""
    if not archive_root:
        return
    libraries = await repo.list_libraries()
    await asyncio.to_thread(ensure_outside_libraries, Path(archive_root), [Path(lib.path) for lib in libraries])


@router.get("")
async def get_config(config: ConfigDep) -> HotSettings:
    return config.hot


async def save_config_patch(req: dict[str, Any], config: ConfigManager, runtime: AppRuntime, repo: Repository) -> None:
    """先用当前会话的插件目录校验新路由和插件配置, 再持久化并重建运行时; 失败时回退并抛 ``HTTPException``."""
    changed_sections = list(req.keys())
    logger.info("config update requested", sections=changed_sections)

    try:
        preview = config.preview(req)
        if runtime.plugin_manager is not None:
            runtime.plugin_manager.validate_hot_settings(preview, require_available=False)
        if "discard" in req:
            await _check_archive_root(preview.discard.archive_root, repo)
    except (KeyError, ValidationError, ValueError, DiscardError) as e:
        logger.warning("config update rejected", error=str(e), sections=changed_sections)
        raise HTTPException(status_code=422, detail=str(e)) from e

    snapshot = config.snapshot()
    config.update(req)
    try:
        rebuilt = await runtime.apply_rebuild(skip_if_unchanged=True)
    except Exception as e:
        # 保存后重建失败: 不回退的话, 下次启动会因同一份配置再次失败, 应用起不来.
        logger.error(
            "runtime rebuild failed, config rolled back", error=str(e), sections=changed_sections, exc_info=True
        )
        config.restore(snapshot)
        try:
            await runtime.apply_rebuild()
        except Exception:
            logger.error("runtime rebuild after rollback failed", exc_info=True)
        raise HTTPException(status_code=422, detail=f"新设置无法应用, 已恢复为原有设置: {e}") from e
    logger.info(
        "runtime rebuilt after config update" if rebuilt else "runtime rebuild skipped", sections=changed_sections
    )

    # 片长核对容差变了: 后台按新值重判已有数据 (只用已存的时长与标称片长; 与评分重算同一做法, 保存时自动触发).
    if runtime.schedule_duration_recheck():
        logger.info("duration recheck scheduled after config update")

    await runtime.event_bus.broadcast(Event(type=EventType.LOG, data={"type": "config.updated"}))


@router.patch("")
async def update_config(req: dict[str, Any], config: ConfigDep, runtime: RuntimeDep, repo: RepoDep) -> HotSettings:
    await save_config_patch(req, config, runtime, repo)
    return config.hot


@router.get("/schema")
async def get_config_schema(plugin_manager: PluginManagerDep) -> dict:
    return plugin_manager.augment_config_schema(HotSettings.model_json_schema())
