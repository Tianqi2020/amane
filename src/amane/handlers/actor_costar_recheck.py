"""(fork) 演员刮削结束后重判挂着该演员名字的待审共演 (第六批 D 路).

单一来源的共演待审 (``single_source``) 常在等「演员页作品表里有本片」这条证据 (``judge_costar`` 的 ``confirmed_by``): 演员刮完之后证据才有,
但此前没有环节会重判, 只能等人工或整片重刮. 这里在演员刮削结束时, 只看名字对应这个演员的待审行 (一次查全部待审行, 行数是几百量级),
用重审同一套离线判定 (``CostarRejudger``: 只读库里的名单、演员库与演员页作品表, 不联网); 现行规则会把他补进名单的, 给那部片排一次带缓存的重刮
(补名单是写影片数据, 只能由刮削路径做; 不整理). 判成撤回 / 改写原因的不动, 仍由用户在审核页「重审」处理.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog

from ..db.models import CostarStatus
from ..reviews.rejudge.protocol import RejudgeOutcome

if TYPE_CHECKING:
    from ..config import HotSettings
    from ..db.repository import Repository

logger = structlog.get_logger()

_PAGE = 2000


async def recheck_costars_for_actor(repo: Repository, hot: HotSettings, actor_id: int) -> list[int]:
    """返回排了重刮的影片 id (去重); 没有对应的待审行或都判不能补时为空."""
    from ..reviews.rejudge.costar import CostarRejudger
    from ..reviews.rejudge.service import rescrape_payload_for

    rows, _ = await repo.list_costar_rows(status=CostarStatus.PENDING, offset=0, limit=_PAGE)
    if not rows:
        return []
    by_name = await repo.actor_ids_by_name({r.record.name for r in rows})
    mine = [r.record for r in rows if by_name.get(r.record.name) == actor_id]
    if not mine:
        return []
    verdicts = await CostarRejudger(repo, hot).judge_rows(mine)
    film_ids = list(
        dict.fromkeys(
            v.metadata_id for v in verdicts if v.outcome is RejudgeOutcome.NEEDS_RESCRAPE and v.metadata_id is not None
        )
    )
    payloads = [p for p in [await rescrape_payload_for(repo, i) for i in film_ids] if p is not None]
    if payloads:
        await repo.submit_scrape_tasks(payloads)
        logger.info("costar rescrape queued after actor scrape", actor_id=actor_id, films=film_ids)
    return film_ids
