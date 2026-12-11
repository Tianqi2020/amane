import asyncio
from pathlib import Path
from typing import Any

import structlog
from fastapi import APIRouter, HTTPException
from pydantic import ValidationError

from ...app.runtime import AppRuntime
from ...config import ConfigManager, HotSettings
from ...config.secrets import (
    collect_submitted_secrets,
    redact_secrets,
    redact_urls_fallback,
    restore_secrets,
    scrub_with,
)
from ...db import Repository
from ...events import Event, EventType
from ...library.discard import DiscardError, ensure_outside_libraries
from ...secret_scrub import collect_secret_values
from ..deps import ConfigDep, PluginManagerDep, RepoDep, RuntimeDep

logger = structlog.get_logger()

router = APIRouter(prefix="/config", tags=["config"])


async def _check_archive_root(archive_root: str, repo: Repository) -> None:
    """等待上传文件夹不能在任何媒体库之内, 也不能把媒体库包在里面; 抛 ``DiscardError``."""
    if not archive_root:
        return
    libraries = await repo.list_libraries()
    await asyncio.to_thread(ensure_outside_libraries, Path(archive_root), [Path(lib.path) for lib in libraries])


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


async def save_config_patch(req: dict[str, Any], config: ConfigManager, runtime: AppRuntime, repo: Repository) -> None:
    """先用当前会话的插件目录校验新路由和插件配置, 再持久化并重建运行时; 失败时回退并抛 ``HTTPException``."""
    changed_sections = list(req.keys())
    # 本次提交的凭据值 (不论长短) 与已登记的密钥一起用来给错误文本和日志脱敏
    submitted = collect_submitted_secrets(HotSettings, req)

    def scrub(text: str) -> str:
        return scrub_with(text, submitted)

    logger.info("config update requested", sections=changed_sections)

    try:
        # 前端把没动过的密钥原样带回占位: 换回当前原值, 占位永远不写进配置. 空串 / null 才是清除.
        # 地址变了而密钥没重填 (或占位指向了别的主机) 抛 SecretConfigError (ValueError), 回 422.
        req = restore_secrets(HotSettings, req, config.hot.model_dump(mode="json"))
        preview = config.preview(req)
        submitted = [*submitted, *collect_secret_values(preview.model_dump(mode="json"))]
        if runtime.plugin_manager is not None:
            runtime.plugin_manager.validate_hot_settings(preview, require_available=False)
        if "discard" in req:
            await _check_archive_root(preview.discard.archive_root, repo)
    except (KeyError, ValidationError, ValueError, DiscardError) as e:
        logger.warning(
            "config update rejected", error=scrub(type(e).__name__ + ": " + str(e)), sections=changed_sections
        )
        raise HTTPException(status_code=422, detail=scrub(str(e))) from e

    snapshot = config.snapshot()
    config.update(req)
    try:
        rebuilt = await runtime.apply_rebuild(skip_if_unchanged=True)
    except Exception as e:
        # 保存后重建失败: 不回退的话, 下次启动会因同一份配置再次失败, 应用起不来.
        logger.error(
            "runtime rebuild failed, config rolled back", error=scrub(str(e)), sections=changed_sections, exc_info=True
        )
        config.restore(snapshot)
        try:
            await runtime.apply_rebuild()
        except Exception:
            logger.error("runtime rebuild after rollback failed", exc_info=True)
        raise HTTPException(status_code=422, detail=scrub(f"新设置无法应用, 已恢复为原有设置: {e}")) from e
    logger.info(
        "runtime rebuilt after config update" if rebuilt else "runtime rebuild skipped", sections=changed_sections
    )

    # 片长核对容差变了: 后台按新值重判已有数据 (只用已存的时长与标称片长; 与评分重算同一做法, 保存时自动触发).
    if runtime.schedule_duration_recheck():
        logger.info("duration recheck scheduled after config update")

    await runtime.event_bus.broadcast(Event(type=EventType.LOG, data={"type": "config.updated"}))


@router.patch("", response_model=None, responses={200: {"model": HotSettings}})
async def update_config(req: dict[str, Any], config: ConfigDep, runtime: RuntimeDep, repo: RepoDep) -> dict[str, Any]:
    await save_config_patch(req, config, runtime, repo)
    return public_config(config)


@router.get("/schema")
async def get_config_schema(plugin_manager: PluginManagerDep) -> dict:
    return plugin_manager.augment_config_schema(HotSettings.model_json_schema())
