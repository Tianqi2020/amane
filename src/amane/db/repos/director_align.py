"""刮削写入导演时按比对键归到库里已有的实体 (fork, 台账 Q210).

片商 / 发行商 / 系列 / 标签在 ``facet_helpers.align_facets_to_existing`` 里已按比对键归并; 导演是列表字段, 原来没有这一步,
只差全半角 / 大小写 / 空格 / 中点的写法 (``[Jo]Style`` 与 ``［Jo］Style``) 各建一条实体. 这里补上: 库里没有同名实体、
但有写法键相同的实体时, 改用已有实体的名字 (同键有几条取关联影片最多的, 打平取 id 小的). 库里没有任何落点时保留原写法.

写入时用的键比库里的 ``match_key`` 窄: **不做简繁转换** (葉山 / 叶山、乾 / 幹、後藤 / 后藤 在 ``match_key`` 里同键, 但可能是不同的人),
只认 NFKC 全半角、大小写、空白、标点这一层; 简繁不同的交给导演查重进待审. 名字只含拉丁字母的不归并 (与演员的规则一致, 写法差异可能是不同的人).
归并后的名字再套一遍分类规则 (别名 / 屏蔽), 用户判过不是同一个的组 (查重里驳回 / 撤销的) 不归并. 每次归并记一条日志.
存量里已经分开的同键实体由导演查重 (``FACET_DEDUP``) 合并, 这里只防新增.
"""

import unicodedata

import structlog
from sqlalchemy import func
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ...utils.name_key import _BRACKETS, _drop_deleted, has_han_or_kana, match_key
from ..facet_rules import RulesBySource, resolve_name
from ..models import Director, FacetDedupReview, FacetDedupStatus, FacetKind, Metadata, MetadataDirector

logger = structlog.get_logger()

__all__ = ["align_directors_to_existing", "write_key"]


def write_key(name: str) -> str:
    """写入归并用的键: NFKC, casefold, 去掉空白 / 中点 / 引号 / 句点 / 顿号逗号 / 斜线 / 连字符 / 波浪线 / 不可见字符, 括号统一; 不转简体."""

    def once(text: str) -> str:
        return _drop_deleted(unicodedata.normalize("NFKC", _drop_deleted(text))).casefold().translate(_BRACKETS)

    key = once(name)
    while (again := once(key)) != key:
        key = again
    return key


async def _declined(session: AsyncSession) -> list[frozenset[str]]:
    rows = await session.exec(
        select(FacetDedupReview.names).where(
            col(FacetDedupReview.kind) == FacetKind.DIRECTOR,
            col(FacetDedupReview.status).in_([FacetDedupStatus.REJECTED, FacetDedupStatus.UNDONE]),
        )
    )
    return [frozenset(names) for names in rows.all()]


async def _aligned_name(session: AsyncSession, name: str, rules: RulesBySource, declined: list[frozenset[str]]) -> str:
    if not has_han_or_kana(name):
        return name  # 纯拉丁字母的名字写法差异可能是不同的人
    if (await session.exec(select(col(Director.id)).where(col(Director.name) == name).limit(1))).first() is not None:
        return name
    key = match_key(name)
    if not key:
        return name
    rows = (
        await session.exec(
            select(col(Director.id), col(Director.name), func.count(col(MetadataDirector.metadata_id)))
            .outerjoin(MetadataDirector, col(MetadataDirector.director_id) == col(Director.id))
            .where(col(Director.match_key) == key)
            .group_by(col(Director.id))
        )
    ).all()
    wanted = write_key(name)
    rows = [row for row in rows if write_key(row[1]) == wanted]  # 简繁不同的不在这里并
    if not rows:
        return name
    target = min(rows, key=lambda row: (-row[2], row[0]))[1]
    pair = {name, target}
    if any(pair <= group for group in declined):
        return name
    resolved = resolve_name(target, rules)
    if resolved is None or resolved != target:
        return name  # 落点被分类规则改名 / 屏蔽: 保留原写法, 交给规则处理
    logger.info("director aligned to existing entity by name key", name=name, aligned=target)
    return target


async def align_directors_to_existing(
    session: AsyncSession, meta: Metadata, rules: RulesBySource | None = None
) -> None:
    """``meta.directors`` 里的每个名字归到库里已有的同键实体名, 归并后重复的去掉 (保序)."""
    if not meta.directors:
        return
    declined = await _declined(session)
    rules = rules or {}
    aligned = list(dict.fromkeys([await _aligned_name(session, name, rules, declined) for name in meta.directors]))
    if aligned != list(meta.directors):
        meta.directors = aligned
