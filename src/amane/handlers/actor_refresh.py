"""每月更新演员资料 (fork): 例行任务 ``RoutineType.ACTOR_REFRESH`` 的载荷、选人与「来源没变就不更新」的比对.

- 例行任务到点时为每个选中的演员排一条 ``ACTOR_SCRAPE`` (``only_changed=True``, 优先级与刮削后继一致); 同一演员已有排队 / 运行中的
  ``ACTOR_SCRAPE`` 时由入队层复用、不另建 (``db/repos/tasks.py::_EXCLUSIVE_FIELDS``). 限速、熔断、站点开关全部沿用各站已有设定.
- 演员刮削在 ``only_changed`` 下逐站先请求、再与库里 ``Actor.raw`` 的该站快照比对 (``snapshot_unchanged``); 内容相同的站原样沿用库里快照,
  全部站都没变就不写演员、不排后继 (见 ``handlers/actor_scrape.py``), 此时也不写 ``_stale``; 库里有身份未定的站 (``identity_unchecked`` /
  held / suspect) 时不提前结束, 走完整流程. 请求不到的站 (下架 / 404 / 网络) 退回库里旧快照, 有其它站变化而写库时才给它打 ``_stale`` 标记,
  字段由库内值兜底, 不清空. 上次处理早于最新的演员规则变更 (``lineage/rule_changes.py``) 的同样不提前结束.
- (fork) ``queue_actor_refresh(offline=True)``: 按当前规则离线重算 (``POST /actors/recompute``), 每位排一条离线演员刮削, 不联网; 不是定时载荷的字段.
- (fork) 排之前把生日占位统计标成过期, 这一批按当前快照重新统计 (``handlers/birthday_placeholders.py``).
"""

from __future__ import annotations

import unicodedata
from collections.abc import Mapping
from typing import TYPE_CHECKING

import structlog
from pydantic import BaseModel, Field, ValidationError

from ..aggregate.stale import IDENTITY_MARK, STALE_MARK
from ..crawlers.actor import ActorMetadata
from ..db import TaskType
from .actor_site_backfill import BACKFILL_PRIORITY
from .models import ActorScrapePayload, CacheKind

if TYPE_CHECKING:
    from ..db.repository import Repository

logger = structlog.get_logger()

__all__ = ["ActorRefreshPayload", "queue_actor_refresh", "snapshot_unchanged"]

_ACTOR_PRIORITY = -1
"""与刮削后继的演员任务同级, 不抢影片任务."""

_VOLATILE_FIELDS = frozenset({"fetched_at", "identity_unchecked"})
"""不参与比对的字段: 抓取时间每次都变; ``identity_unchecked`` 在库里会被作品核对改写, 不代表页面内容."""

_UNORDERED_FIELDS = frozenset({"aliases", "film_numbers", "film_titles"})
"""页面给出顺序但顺序本身不是内容的列表字段, 比对时当集合."""


class ActorRefreshPayload(BaseModel):
    """每月更新演员资料: 逐个演员重新检查各站, 信息源有变化的才更新; 站点下架的保留最后版本."""

    only_with_works: bool = Field(default=True, description="只检查库里有作品的演员; 关闭则检查全部演员")


def _normalize(value: object) -> object:
    if isinstance(value, str):
        return " ".join(unicodedata.normalize("NFKC", value).split())
    if isinstance(value, list):
        return [_normalize(item) for item in value]
    if isinstance(value, dict):
        return {key: _normalize(item) for key, item in sorted(value.items())}
    return value


def _comparable(meta: ActorMetadata) -> dict[str, object]:
    out: dict[str, object] = {}
    for key, value in meta.model_dump(mode="json", exclude_none=False, exclude=set(_VOLATILE_FIELDS)).items():
        normalized = _normalize(value)
        if key in _UNORDERED_FIELDS and isinstance(normalized, list):
            normalized = sorted(str(item) for item in normalized)
        out[key] = normalized
    return out


def snapshot_unchanged(stored: object, fresh: ActorMetadata) -> bool:
    """本次抓到的站点结果与库里该站快照的内容是否相同 (规范化后比较, 忽略抓取时间等易变字段).

    库里快照带 ``_stale`` / ``_identity`` 标记时一律算「有变化」: 站点这次取到了, 标记要随新快照清掉 / 重新判定.
    快照写坏 (无法还原) 也算有变化.
    """
    if not isinstance(stored, Mapping) or STALE_MARK in stored or IDENTITY_MARK in stored:
        return False
    try:
        prior = ActorMetadata.model_validate(dict(stored))
    except ValidationError:
        return False
    return _comparable(prior) == _comparable(fresh)


async def queue_actor_refresh(
    repo: Repository,
    payload: ActorRefreshPayload,
    *,
    group_id: int | None,
    offline: bool = False,
    sync_nfo: bool = False,
) -> int:
    """为选中的演员排 ``ACTOR_SCRAPE`` (只核对变化); 返回涉及的演员数 (含复用已排队任务的).

    (fork) ``offline``: 按当前规则离线重算 (``POST /actors/recompute``): 只用库里各站快照重新核对身份、取值、改名合并, 不联网;
    不是定时载荷的字段, 定时的每月更新照旧联网核对. ``sync_nfo``: 用户在页面上发起的才带 (见 ``ActorScrapePayload``)."""
    ids = await repo.list_actor_ids_for_refresh(only_with_works=payload.only_with_works)
    if not ids:
        logger.info("actor refresh: no actors")
        return 0
    # 生日占位统计按这一批开始时的快照重算 (第一个演员查表时), 不沿用缓存天数内的旧表 (见 ``birthday_placeholders``)
    await repo.expire_birthday_placeholders()
    await repo.create_tasks(
        TaskType.ACTOR_SCRAPE,
        [
            ActorScrapePayload(actor_id=actor_id, offline=True, no_organize=True, sync_nfo=sync_nfo)
            if offline
            else ActorScrapePayload(
                actor_id=actor_id,
                use_cache={CacheKind.metadata, CacheKind.trans},
                only_changed=True,
                no_organize=True,
            )
            for actor_id in ids
        ],
        priority=BACKFILL_PRIORITY if offline else _ACTOR_PRIORITY,
        group_id=group_id,
    )
    logger.info("actor refresh queued", actors=len(ids), offline=offline)
    return len(ids)
