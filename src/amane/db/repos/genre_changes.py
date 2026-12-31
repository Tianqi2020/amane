"""(fork) 分类映射、标签译名、类别显示名经接口改动的记录, 接在分类规则的修改记录表 (``facet_rule_changes``) 上, 可撤销.

``task_id`` 为空 (撤回名称同步按任务号取, 看不到这些行); ``before_evidence`` / ``after_evidence`` 存改动前后的整行与记录种类、来源.
"""

from enum import Enum, auto
from typing import Any, Final

from sqlmodel import col, select

from ..models import FacetKind, FacetRuleChange, GenreMapping
from ..repo_types import UndoConflictError, _utcnow
from .base import RepositoryMixinBase, acquire_write_lock

LOG_MAPPING: Final = "genre_mapping"
LOG_TRANSLATION: Final = "tag_translation"
LOG_NAME: Final = "genre_name"
LOG_AUDIT: Final = "genre_manual_audit"
"""一次性核对手工映射的记号行与它改过的行."""
_LOGS: Final = frozenset({LOG_MAPPING, LOG_TRANSLATION, LOG_NAME, LOG_AUDIT})


class _Unchecked(Enum):
    ANY = auto()
    """``restore_genre_mapping`` 不核对现值."""


def mapping_row(row: GenreMapping) -> dict[str, Any]:
    """映射行里要记、要能写回的列."""
    return {
        "source_name": row.source_name,
        "match_key": row.match_key,
        "action": str(row.action),
        "code": row.code,
        "keep_name": row.keep_name,
        "origin": str(row.origin),
        "confidence": row.confidence,
        "reason": row.reason,
        "raw_names": list(row.raw_names),
    }


def _judgement(row: dict[str, Any] | None) -> tuple[object, ...] | None:
    """映射行里算「判定」的列; 原文写法之类由程序续记的不算."""
    return None if row is None else tuple(row.get(k) for k in ("action", "code", "keep_name", "origin"))


class GenreChangesRepoMixin(RepositoryMixinBase):
    async def record_genre_change(
        self,
        log: str,
        actor: str,
        source_name: str,
        before: dict[str, Any] | None,
        after: dict[str, Any] | None,
    ) -> None:
        """记一条 (前后相同不记). ``actor``: 见 ``amane.operator_context``; ``program`` 是程序."""
        if before == after:
            return
        change = "added" if before is None else "removed" if after is None else "changed"
        async with self._write_session() as session:
            await acquire_write_lock(session)
            session.add(
                FacetRuleChange(
                    kind=FacetKind.TAG,
                    source_name=source_name,
                    change=change,
                    before_evidence={"log": log, "actor": actor, "row": before},
                    after_evidence={"log": log, "actor": actor, "row": after},
                    created_at=_utcnow(),
                )
            )
            await session.commit()

    async def list_genre_changes(self, limit: int = 200) -> list[FacetRuleChange]:
        """新的在前."""
        async with self._session() as session:
            stmt = (
                select(FacetRuleChange)
                .where(
                    col(FacetRuleChange.kind) == FacetKind.TAG,
                    col(FacetRuleChange.task_id).is_(None),
                    col(FacetRuleChange.change).in_(("added", "changed", "removed")),
                )
                .order_by(col(FacetRuleChange.id).desc())
                .limit(limit)
            )
            rows = (await session.exec(stmt)).all()
        return [r for r in rows if (r.before_evidence or {}).get("log") in _LOGS and r.change != "run"]

    async def get_genre_change(self, change_id: int) -> FacetRuleChange | None:
        async with self._session() as session:
            row = await session.get(FacetRuleChange, change_id)
        if row is None or (row.before_evidence or {}).get("log") not in _LOGS or row.change == "run":
            return None
        return row

    async def genre_manual_audit_done(self) -> bool:
        async with self._session() as session:
            stmt = select(FacetRuleChange).where(
                col(FacetRuleChange.kind) == FacetKind.TAG, col(FacetRuleChange.change) == "run"
            )
            rows = (await session.exec(stmt)).all()
        return any((r.before_evidence or {}).get("log") == LOG_AUDIT for r in rows)

    async def mark_genre_manual_audit_done(self) -> None:
        async with self._write_session() as session:
            await acquire_write_lock(session)
            session.add(
                FacetRuleChange(
                    kind=FacetKind.TAG,
                    source_name="",
                    change="run",
                    before_evidence={"log": LOG_AUDIT},
                    created_at=_utcnow(),
                )
            )
            await session.commit()

    async def restore_genre_mapping(
        self, match_key: str, row: dict[str, Any] | None, *, expect: dict[str, Any] | _Unchecked | None = _Unchecked.ANY
    ) -> dict[str, Any] | None:
        """把这个比对键的映射写回记录里的样子; ``row`` 为空 = 当时没有这一行, 删掉. 返回写之前的样子.

        给了 ``expect`` (那次改动之后的样子) 而现在的判定和它不一样时抛 ``UndoConflictError``, 什么都不写."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            current = (await session.exec(select(GenreMapping).where(GenreMapping.match_key == match_key))).first()
            previous = None if current is None else mapping_row(current)
            if expect is not _Unchecked.ANY and _judgement(previous) != _judgement(expect):
                raise UndoConflictError("这条映射之后又被改过, 没有撤回")
            if row is None:
                if current is not None:
                    await session.delete(current)
            else:
                restored = GenreMapping.model_validate(row)
                if current is None:
                    session.add(restored)
                else:
                    for name in row:
                        setattr(current, name, getattr(restored, name))
                    current.updated_at = _utcnow()
                    session.add(current)
            await session.commit()
        return previous
