"""(fork) 演员合并在影片上的记忆: 合并过的写法再次出现在同一部片的名单里时, 仍归给合并成的那位演员.

演员合并 (``FacetDedupReview``, 人工 ``MERGED`` 或按证据 ``AUTO_MERGED``) 只把被并掉的名字记成标准演员的别名, 不写分类规则.
名字解析 (``actor_lookup.resolve_actor_by_name``) 遇到多位演员共用的别名 (``ERIKA`` ``MAYA`` ``みゆき`` 这类常见名) 不猜,
重刮后名单里又是来源的原写法, 于是新建一条同名演员, 合并等于白做. 合并记录里有每部被改写的影片
(``MergeRecord.changes``), 所以按片记住结论: 这部片当时被并掉的写法, 以后仍归给标准名的演员; 别的影片里同样的写法不受影响
(那里可能是另一个人). 撤销 (``UNDONE``) 的合并不算; 标准名的演员已不存在时不起作用, 照常解析.
"""

import json

from sqlalchemy import exists
from sqlmodel import col, func, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..models import Actor, ActorCorrection, ActorMergeFilm, FacetDedupReview, FacetDedupStatus, FacetKind
from ..repo_types import MergeRecord

_MERGED = (FacetDedupStatus.MERGED, FacetDedupStatus.AUTO_MERGED)


def merged_names_of(record: MergeRecord, metadata_id: int) -> dict[str, str]:
    """一条合并记录在这部片上并掉的写法 -> 标准名: 这部片改写前名单里有、属于被并掉的名字 (``sources``) 的那些."""
    sources = set(record.sources)
    out: dict[str, str] = {}
    for change in record.changes:
        if change.metadata_id == metadata_id:
            out.update({name: record.canonical for name in change.before if name in sources})
    return out


async def merged_actor_names(session: AsyncSession, metadata_id: int | None) -> dict[str, str]:
    """这部片里被演员合并并掉的写法 -> 合并成的标准名 (只读; 没有合并改写过这部片时为空). 后做的合并覆盖先做的.

    标准名后来又被并进别人时 (不管那次有没有改写这部片) 跟着指到最后那位, 两位先后互相并过时只留最后一次的方向.
    留着作废的方向, 等以后拆分又建出同名演员, 整位演员的片都会被改挂过去."""
    if metadata_id is None:
        return {}
    merged = (col(FacetDedupReview.kind) == FacetKind.ACTOR, col(FacetDedupReview.status).in_(_MERGED))
    stmt = select(col(FacetDedupReview.id), col(FacetDedupReview.affected)).where(
        *merged,
        # (fork, Q494) 经反查表 (触发器维护) 找改写过这部片的记录, 不逐条展开合并记录的 JSON
        col(FacetDedupReview.id).in_(
            select(col(ActorMergeFilm.review_id)).where(col(ActorMergeFilm.metadata_id) == metadata_id)
        ),
    )
    here = {review_id: MergeRecord.model_validate(affected) for review_id, affected in (await session.exec(stmt)).all()}
    if not here:
        return {}
    every = (
        select(
            col(FacetDedupReview.id),
            func.json_extract(col(FacetDedupReview.affected), "$.canonical"),
            func.json_extract(col(FacetDedupReview.affected), "$.sources"),
        )
        .where(*merged)
        .order_by(col(FacetDedupReview.decided_at), col(FacetDedupReview.id))
    )
    out: dict[str, str] = {}
    for review_id, canonical, sources in (await session.exec(every)).all():
        gone = set(json.loads(sources or "[]"))
        out = {name: canonical if to in gone else to for name, to in out.items()}
        if review_id in here:
            out.update(merged_names_of(here[review_id], metadata_id))
    out = {name: to for name, to in out.items() if name != to}
    # 这部片后来从那一位名下拆走了: 当时的合并结论作废
    if out and (split := await split_away_names(session, metadata_id)):
        out = {name: canonical for name, canonical in out.items() if canonical not in split}
    return out


async def split_away_names(session: AsyncSession, metadata_id: int) -> set[str]:
    """这部片被拆分 (``repos/actor_split.py``, 未撤销) 移出过的演员展示名."""
    films = func.json_each(col(ActorCorrection.old_value), "$.films").table_valued("value")
    stmt = (
        select(Actor.name)
        .join(ActorCorrection, col(ActorCorrection.actor_id) == col(Actor.id))
        .where(
            col(ActorCorrection.kind) == "split",
            col(ActorCorrection.reverted_at).is_(None),
            exists().where(func.json_extract(films.c.value, "$.id") == metadata_id).correlate(ActorCorrection),
        )
    )
    return set((await session.exec(stmt)).all())
