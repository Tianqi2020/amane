"""(fork) 告警栏的「再试一次」: 没做成的启动步骤, 与改设置后没做成的重算."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

from ... import failures
from ...app import startup_steps

router = APIRouter(prefix="/system/startup-steps", tags=["system"])


@router.post("/{key}/retry", status_code=204)
async def retry_startup_step(key: str) -> None:
    steps = startup_steps.current()
    if action := failures.retry_action(key):  # 改评分 / 容差设置后的重算
        await action()
        return
    if steps is None or key not in steps.failed:
        raise HTTPException(status_code=404, detail="这一步已经做成, 或本次启动没有失败过")
    try:
        await steps.retry(key)
    except Exception as exc:
        raise HTTPException(status_code=409, detail=f"还是没做成: {failures.reason_of(exc)}") from exc
