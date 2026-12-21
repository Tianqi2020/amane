"""站点暂停状态 (只读): 目前只有「匿名登录墙」暂停 (没配登录 Cookie 的站在搜索页连续撞到登录墙, 见 ``net.anon_wall``)."""

from fastapi import APIRouter
from pydantic import BaseModel

from ...net.anon_wall import anon_walls

router = APIRouter(prefix="/sites/pauses", tags=["sites"])


class SitePause(BaseModel):
    site: str
    paused: bool
    reason: str | None = None
    """暂停原因; 目前只有 ``anonymous_login_wall``."""
    since: float | None = None
    """进入暂停的时间 (unix 秒)."""
    until: float | None = None
    """冷却到期的时间 (unix 秒); 到期后自动放一个请求探测恢复."""
    streak: int = 0
    """当前连续撞墙次数."""
    threshold: int
    pauses: int = 0
    """本次运行以来进入暂停的次数."""


@router.get("")
async def list_site_pauses() -> list[SitePause]:
    """撞过匿名登录墙的站的状态 (暂停原因、起止时间); 没撞过的站不列. 不做任何改动."""
    return [SitePause(**vars(s)) for s in anon_walls().status()]
