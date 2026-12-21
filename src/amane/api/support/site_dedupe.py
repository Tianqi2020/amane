"""(fork) 批量提交「只补某一站」的刮削时, 按「该站该号最近已取到」判重.

手动批量重复提交同一批号 (只补 JavLibrary 之类) 时, 其中不少号这个站在不久前已经成功取到了 (任务结果里该站 ``outcome == ok``):
再排一遍只是多走一轮管线. 提交时就把它们丢掉, 计入响应的 ``skipped``; 想强制重取的, 等窗口过了, 或改成不限定站点的整部重刮.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ...db.repository import Repository
    from ...handlers import ScrapePayload

RECENT_OK_WINDOW = timedelta(hours=24)
"""该站该号在这段时间内已有成功取到的刮削结果, 就不再重复提交单站补抓."""


def is_single_site_refetch(payload: ScrapePayload) -> bool:
    """只补一个站、点名要重新请求它、不挂文件、不是离线: 判重只对这类提交生效 (与 ``ScrapeHandler.preflight`` 同口径)."""
    return (
        len(payload.only_sites) == 1
        and payload.only_sites[0] in payload.fresh_sites
        and not payload.media_file_id
        and not payload.offline
    )


async def recent_ok_indexes(
    repo: Repository, payloads: Sequence[ScrapePayload], *, now: datetime | None = None
) -> set[int]:
    """``payloads`` 里属于「该站该号在窗口内已 ok」的下标."""
    since = (now or datetime.now(UTC)) - RECENT_OK_WINDOW
    by_site: dict[str, list[tuple[int, str]]] = {}
    for index, payload in enumerate(payloads):
        if is_single_site_refetch(payload):
            by_site.setdefault(payload.only_sites[0], []).append((index, payload.number))
    dropped: set[int] = set()
    for site, items in by_site.items():
        ok = await repo.list_site_ok_numbers(site, [number for _, number in items], since)
        dropped.update(index for index, number in items if number.strip().upper() in ok)
    return dropped
