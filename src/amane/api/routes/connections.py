"""登录与连接状态页 (只读汇总): 各需要登录 / 密钥的来源与本机服务现在是否可用, 以及原因.

判定规则在 ``connections.rules``; 这里只收集事实并返回. 不返回 cookie、密钥、账号的值, 也不改任何设置.
"""

from fastapi import APIRouter, HTTPException

from ...connections.checks import TRIGGER_MANUAL, check_site
from ...connections.collector import collect
from ...connections.models import ConnectionItem, ConnectionsResponse
from ...connections.sites import login_targets
from ..deps import ConfigDep, RepoDep, RuntimeDep

router = APIRouter(prefix="/connections", tags=["connections"])


@router.get("")
async def get_connections(runtime: RuntimeDep, config: ConfigDep, repo: RepoDep) -> ConnectionsResponse:
    """各来源的状态 (level: ok / warn / error / off) 与原因代码, 以及四个计数. 本机服务的探测结果缓存 60 秒."""
    return await collect(runtime, config, repo)


@router.post("/{item_id}/check")
async def recheck_connection(item_id: str, runtime: RuntimeDep, config: ConfigDep, repo: RepoDep) -> ConnectionItem:
    """重新检查一项并返回它的最新状态: 本机服务绕过缓存重新探测; 需要登录的站做一次登录检查 (站点暂停中不发请求)."""
    if item_id.startswith("site:"):
        site = next(
            (s for s in login_targets(config.hot.scraping.site_config) if s.key == item_id.removeprefix("site:")), None
        )
        if site is None:
            raise HTTPException(status_code=404, detail="unknown connection")
        await check_site(runtime, site, TRIGGER_MANUAL)
    elif not item_id.startswith("service:"):
        raise HTTPException(status_code=422, detail="not_checkable")
    data = await collect(runtime, config, repo, force=True)
    item = next((i for i in data.items if i.id == item_id), None)
    if item is None:
        raise HTTPException(status_code=404, detail="unknown connection")
    return item
