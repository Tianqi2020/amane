import hashlib
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import exists
from sqlalchemy import select as sa_select
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import col, func, select
from sqlmodel.sql.expression import SelectOfScalar

from ...aggregate.unmask import Decisions, FieldUnmask, SpanDecision, UnmaskStatus
from ...aggregate.unmask_tags import TagRestore
from ...aggregate.unmask_word import WordDecision
from ...build_info import code_version
from ...enums import MetadataField, UnmaskDecisionAction
from ..models import Metadata, SortOrder, UnmaskDecision, UnmaskRecord
from ..raw_archive import payload_sha256
from ..repo_types import _utcnow
from ..review_sort import UnmaskSortField, order_clauses
from ..unmask_word_models import UnmaskWordDecision
from .base import RepositoryMixinBase, acquire_write_lock, chunks

REVOKED = 0
"""``superseded_by`` 为 0: 这一处被撤销, 没有新判定 (与只追加底座 ``lineage.append_only`` 同一约定)."""


BULK_FILL_CUTOFF = datetime(2026, 12, 20, tzinfo=UTC)
"""(Q114, 清单 A-32) 12-19 一次写进去的批量「人工判定」 (把单字打码处填成同一个字) 的截止时刻: 这之前写的批量填字判定要撤销."""
BULK_FILL_CHARS = frozenset("●○")
"""批量填字判定针对的打码字."""


def is_bulk_fill_decision(row: UnmaskDecision) -> bool:
    """(Q114) 是不是 12-19 前一次批量写进去的填字判定: 本人 (``user``) 名义、没写理由、填了一个字、打码字是 ●○、写于截止时刻之前.
    用户 12-27 看过清单批准撤销 (A-32): 撤销后这些处回到按来源明文 / 词表 / 大模型判定, 不再被这条人工判定盖住."""
    created = row.created_at if row.created_at.tzinfo else row.created_at.replace(tzinfo=UTC)
    return (
        row.decided_by == "user"
        and row.action is UnmaskDecisionAction.FILL
        and row.note is None
        and row.masked in BULK_FILL_CHARS
        and row.field is not MetadataField.TAGS
        and created < BULK_FILL_CUTOFF
    )


def record_code_version() -> str:
    """还原记录与人工判定里写的代码版本 (第二层公共口径 ``build_info.code_version()``). 只在这一处取."""
    return code_version()


def source_payload_sha256(snapshot: Mapping[str, object]) -> str:
    """站点快照的哈希: 去掉 ``_`` 开头的标记 (``_stale`` / ``_identity`` 等, 只是旁注, 不算内容) 后用第一层
    ``raw_archive.payload_sha256`` 算 (规范 JSON、同一编码口径). 快照没带标记时与归档行的 ``payload_sha256`` 相同."""
    return payload_sha256({key: value for key, value in snapshot.items() if not key.startswith("_")})


def current_unmask_decisions() -> SelectOfScalar[UnmaskDecision]:
    """当前有效的人工判定 (没被取代的行)."""
    return select(UnmaskDecision).where(col(UnmaskDecision.superseded_at).is_(None))


@dataclass(frozen=True)
class UnmaskDecisionInput:
    """一条要写的人工判定. ``action=None`` 表示撤销这处的人工判定、回到自动判定 (当前行标取代, 不起新行)."""

    field: MetadataField
    original_sha256: str
    start: int
    masked: str
    action: UnmaskDecisionAction | None
    fill: str | None = None
    source: str | None = None
    source_payload_sha256: str | None = None
    note: str | None = None


@dataclass(frozen=True)
class UnmaskRecordRow:
    record: UnmaskRecord
    number: str
    title: str | None


@dataclass(frozen=True)
class UnmaskSpanRow:
    """(fork) 归组 / 按来源统计用的几列 (见 ``list_unmask_span_rows``)."""

    record_id: int
    metadata_id: int
    number: str
    spans: list[dict[str, Any]]
    title: str | None
    field: MetadataField
    original_hash: str
    """原文哈希的前 16 位 (人工判定的 ``original_sha256`` 以它开头才是同一份原文)."""


def decisions_by_field(rows: Sequence[UnmaskDecision]) -> tuple[Decisions, dict[str, SpanDecision]]:
    """当前判定按用途分开: (标题 / 系列 / 简介按 (字段, 原文哈希) 分组, 标签按类别代码)."""
    text: dict[tuple[MetadataField, str], dict[tuple[int, str], SpanDecision]] = {}
    tags: dict[str, SpanDecision] = {}
    for row in rows:
        decision = SpanDecision(action=row.action, fill=row.fill)
        if row.field is MetadataField.TAGS:
            tags[row.masked] = decision
        else:
            text.setdefault((row.field, row.original_sha256), {})[(row.start, row.masked)] = decision
    return text, tags


def current_unmask_records() -> SelectOfScalar[UnmaskRecord]:
    """当前有效的还原记录 (没被取代的行). 列表、待审计数、审核页等只看当前判定的查询都从这里起, 别直接查表."""
    return select(UnmaskRecord).where(col(UnmaskRecord.superseded_at).is_(None))


def _original_hash(original: str) -> str:
    return hashlib.sha256(original.encode("utf-8")).hexdigest()[:16]


def _rows(metadata_id: int, records: Sequence[FieldUnmask], tags: TagRestore | None) -> list[UnmaskRecord]:
    code_version = record_code_version()
    rows = [
        UnmaskRecord(
            metadata_id=metadata_id,
            field=record.field,
            original=record.original,
            original_hash=_original_hash(record.original),
            restored=record.restored,
            spans=[span.model_dump(mode="json") for span in record.spans],
            pending=record.pending,
            lexicon_version=record.lexicon_version,
            code_version=code_version,
        )
        for record in records
    ]
    if tags is not None:
        original = "\n".join(tags.original)
        rows.append(
            UnmaskRecord(
                metadata_id=metadata_id,
                field=MetadataField.TAGS,
                original=original,
                original_hash=_original_hash(original),
                restored="\n".join(tags.tags),
                spans=[item.model_dump(mode="json") for item in tags.items],
                pending=tags.pending,
                lexicon_version=tags.lexicon_version,
                code_version=code_version,
            )
        )
    return rows


def _same(a: UnmaskRecord, b: UnmaskRecord) -> bool:
    return (a.field, a.original, a.restored, a.spans, a.pending, a.lexicon_version, a.code_version) == (
        b.field,
        b.original,
        b.restored,
        b.spans,
        b.pending,
        b.lexicon_version,
        b.code_version,
    )


class UnmaskRepoMixin(RepositoryMixinBase):
    async def record_unmask(
        self,
        metadata_id: int,
        records: Sequence[FieldUnmask],
        *,
        tags: TagRestore | None = None,
        untouched: Collection[MetadataField] = (),
    ) -> None:
        """写这部的打码还原记录 (``ScrapeHandler`` 写库之后调用). 只追加: 与当前行完全相同的保留, 其余当前行
        (包括这次没有打码的字段) 标 ``superseded_at``, 新结果另起一行.

        (fork) ``untouched``: 这次库里的值原样没动的字段 (离线采用时要调模型才算得出而保持现值的): 当前行不取代、也不另起,
        跟着库里的值一起留着 (待审照旧在).

        ``tags`` 是补回的敏感类别, 存成 ``field=tags`` 的一行: 原文 / 结果是换行分隔的标签, ``spans`` 是每个类别的判定.
        """
        new = [row for row in _rows(metadata_id, records, tags) if row.field not in untouched]
        async with self._write_session() as session:
            await acquire_write_lock(session)
            current = list(
                (await session.exec(current_unmask_records().where(col(UnmaskRecord.metadata_id) == metadata_id))).all()
            )
            now = _utcnow()
            kept: set[int | None] = set()
            added: list[UnmaskRecord] = []
            for row in new:
                same = next((old for old in current if old.id not in kept and _same(old, row)), None)
                if same is not None:
                    kept.add(same.id)
                else:
                    row.created_at = now
                    added.append(row)
            for old in current:
                if old.id not in kept and old.field not in untouched:
                    old.superseded_at = now
                    session.add(old)
            # 先落下取代, 再写新行: 部分唯一索引不许同一字段同时有两条当前行.
            await session.flush()
            session.add_all(added)
            await session.commit()

    async def list_unmask_records(self, metadata_id: int) -> list[UnmaskRecord]:
        """这部当前有效的还原记录 (每字段至多一行)."""
        async with self._session() as session:
            rows = await session.exec(
                current_unmask_records()
                .where(col(UnmaskRecord.metadata_id) == metadata_id)
                .order_by(col(UnmaskRecord.field))
            )
            return list(rows.all())

    async def list_unmask_records_map(self, metadata_ids: Sequence[int]) -> dict[int, list[UnmaskRecord]]:
        """(fork) ``list_unmask_records`` 的批量版: 条目 id -> 当前有效的还原记录; 没有记录的不出现."""
        out: dict[int, list[UnmaskRecord]] = {}
        async with self._session() as session:
            for chunk in chunks(list(metadata_ids)):
                rows = await session.exec(
                    current_unmask_records()
                    .where(col(UnmaskRecord.metadata_id).in_(chunk))
                    .order_by(col(UnmaskRecord.field))
                )
                for row in rows.all():
                    out.setdefault(row.metadata_id, []).append(row)
        return out

    async def list_voided_unmask(self, field: MetadataField, metadata_id: int | None = None) -> dict[int, list[str]]:
        """(fork) 已被取代的还原记录里的还原结果: 条目 id -> 还原后的文本 (旧的在前)."""
        statement = (
            select(UnmaskRecord.metadata_id, UnmaskRecord.restored)
            .where(col(UnmaskRecord.superseded_at).is_not(None), col(UnmaskRecord.field) == field)
            .order_by(col(UnmaskRecord.id))
        )
        if metadata_id is not None:
            statement = statement.where(col(UnmaskRecord.metadata_id) == metadata_id)
        found: dict[int, list[str]] = {}
        async with self._session() as session:
            for film, restored in (await session.exec(statement)).all():
                found.setdefault(film, []).append(restored)
        return found

    async def current_unmask_restored(self, field: MetadataField) -> dict[int, str]:
        """(fork) 现行还原记录的还原结果: 条目 id -> 文本."""
        async with self._session() as session:
            rows = await session.exec(
                select(UnmaskRecord.metadata_id, UnmaskRecord.restored).where(
                    col(UnmaskRecord.superseded_at).is_(None), col(UnmaskRecord.field) == field
                )
            )
            return dict(rows.all())

    async def get_unmask_record(self, record_id: int) -> UnmaskRecord | None:
        async with self._session() as session:
            return await session.get(UnmaskRecord, record_id)

    async def page_unmask_records(
        self,
        *,
        pending_only: bool = False,
        field: MetadataField | None = None,
        metadata_id: int | None = None,
        offset: int = 0,
        limit: int = 50,
        sort: UnmaskSortField | None = None,
        order: SortOrder | None = None,
        unanswered: bool = False,
    ) -> tuple[list[UnmaskRecordRow], int]:
        """当前有效的还原记录 (带番号与库里标题), 默认按条目、字段排序, ``sort`` 给定时按所选字段; 返回本页与总数."""
        conditions: list[ColumnElement[bool]] = [col(UnmaskRecord.superseded_at).is_(None)]
        if pending_only:
            conditions.append(col(UnmaskRecord.pending) > 0)
        if unanswered:  # (fork) 只看「主模型没作答 (minor 类)」待用户定的处所在的记录
            spans = func.json_each(col(UnmaskRecord.spans)).table_valued("value")
            conditions.append(
                exists(
                    sa_select(spans.c.value).where(
                        func.json_extract(spans.c.value, "$.model_unanswered") == 1,
                        func.json_extract(spans.c.value, "$.status") == UnmaskStatus.REVIEW.value,
                    )
                )
            )
        if field is not None:
            conditions.append(col(UnmaskRecord.field) == field)
        if metadata_id is not None:
            conditions.append(col(UnmaskRecord.metadata_id) == metadata_id)
        clauses = order_clauses(
            {
                UnmaskSortField.NUMBER: [col(Metadata.number)],
                UnmaskSortField.FIELD: [col(UnmaskRecord.field)],
                UnmaskSortField.PENDING: [col(UnmaskRecord.pending)],
            },
            sort,
            order,
            [col(UnmaskRecord.metadata_id), col(UnmaskRecord.field)],
        )
        async with self._session() as session:
            stmt = (
                select(UnmaskRecord, Metadata.number, Metadata.title)
                .join(Metadata, col(Metadata.id) == col(UnmaskRecord.metadata_id))
                .where(*conditions)
                .order_by(*clauses)
                .offset(offset)
                .limit(limit)
            )
            rows = (await session.exec(stmt)).all()
            total = (await session.exec(select(func.count()).select_from(UnmaskRecord).where(*conditions))).one()
        return [UnmaskRecordRow(record=r, number=number, title=title) for r, number, title in rows], total

    async def list_unmask_span_rows(self, *, tags: bool) -> list[UnmaskSpanRow]:
        """(fork) 一次读全当前有效的记录, 只取归组用得到的列, 按条目、字段排序; ``tags`` 只要标签行, 否则只要其余字段."""
        is_tags = col(UnmaskRecord.field) == MetadataField.TAGS
        stmt = (
            sa_select(
                col(UnmaskRecord.id),
                col(UnmaskRecord.metadata_id),
                col(Metadata.number),
                col(UnmaskRecord.spans),
                col(Metadata.title),
                col(UnmaskRecord.field),
                col(UnmaskRecord.original_hash),
            )
            .join(Metadata, col(Metadata.id) == col(UnmaskRecord.metadata_id))
            .where(col(UnmaskRecord.superseded_at).is_(None), is_tags if tags else ~is_tags)
            .order_by(col(UnmaskRecord.metadata_id), col(UnmaskRecord.field))
        )
        async with self._session() as session:
            rows = (await (await session.connection()).execute(stmt)).all()
        return [UnmaskSpanRow(int(row[0] or 0), row[1], row[2], row[3] or [], *row[4:]) for row in rows]

    async def list_current_text_decisions(self) -> list[UnmaskDecision]:
        """(fork) 全库当前有效的单部人工判定 (标题 / 系列 / 简介), 归组时一次套上."""
        async with self._session() as session:
            rows = await session.exec(current_unmask_decisions().where(col(UnmaskDecision.field) != MetadataField.TAGS))
            return list(rows.all())

    async def list_unmask_originals(self) -> list[tuple[int, str, list[dict[str, Any]]]]:
        """(fork) 没弃置影片当前的标题 / 系列 / 简介还原记录: (条目 id, 原文, 各处判定)."""
        stmt = (
            select(col(UnmaskRecord.metadata_id), col(UnmaskRecord.original), col(UnmaskRecord.spans))
            .join(Metadata, col(Metadata.id) == col(UnmaskRecord.metadata_id))
            .where(
                col(UnmaskRecord.superseded_at).is_(None),
                col(UnmaskRecord.field) != MetadataField.TAGS,
                col(Metadata.discarded_at).is_(None),
            )
        )
        async with self._session() as session:
            rows = (await (await session.connection()).execute(stmt)).all()
        return [(row[0], row[1], row[2] or []) for row in rows]

    async def list_unmask_decisions(self, metadata_id: int) -> list[UnmaskDecision]:
        """这部当前有效的人工判定."""
        async with self._session() as session:
            rows = await session.exec(
                current_unmask_decisions()
                .where(col(UnmaskDecision.metadata_id) == metadata_id)
                .order_by(col(UnmaskDecision.field), col(UnmaskDecision.start), col(UnmaskDecision.id))
            )
            return list(rows.all())

    async def list_unmask_decisions_many(self, metadata_ids: Sequence[int]) -> dict[int, list[UnmaskDecision]]:
        """(fork) ``list_unmask_decisions`` 的批量版; 没有判定的片不在返回里."""
        found: dict[int, list[UnmaskDecision]] = {}
        async with self._session() as session:
            for part in chunks(sorted(set(metadata_ids))):
                rows = await session.exec(
                    current_unmask_decisions()
                    .where(col(UnmaskDecision.metadata_id).in_(part))
                    .order_by(col(UnmaskDecision.field), col(UnmaskDecision.start), col(UnmaskDecision.id))
                )
                for row in rows:
                    found.setdefault(row.metadata_id, []).append(row)
        return found

    async def record_unmask_decisions(
        self, metadata_id: int, items: Sequence[UnmaskDecisionInput], *, decided_by: str = "user"
    ) -> tuple[list[UnmaskDecision], int]:
        """写人工判定 (只追加). 与当前判定相同的不重写; 不同的新起一行, 旧行补 ``superseded_at`` / ``superseded_by``;
        ``action=None`` 只把当前行标取代, ``superseded_by`` 记 ``REVOKED`` (0: 新值为空, 与 ``lineage.append_only`` 同一约定).
        返回 (新写的行, 撤销的条数)."""
        version = record_code_version()
        async with self._write_session() as session:
            await acquire_write_lock(session)
            current = {
                (row.field, row.original_sha256, row.start, row.masked): row
                for row in (
                    await session.exec(current_unmask_decisions().where(col(UnmaskDecision.metadata_id) == metadata_id))
                ).all()
            }
            now = _utcnow()
            replaced: list[tuple[UnmaskDecision | None, UnmaskDecision]] = []
            revoked = 0
            for item in items:
                old = current.get((item.field, item.original_sha256, item.start, item.masked))
                fill = item.fill if item.action is UnmaskDecisionAction.FILL else None
                if (
                    old is not None
                    and item.action is not None
                    and (old.action, old.fill, old.note)
                    == (
                        item.action,
                        fill,
                        item.note,
                    )
                ):
                    continue
                if old is not None:
                    old.superseded_at = now
                    session.add(old)
                if item.action is None:
                    if old is not None:
                        old.superseded_by = REVOKED  # 与只追加底座同一约定: 0 表示新值为空 (撤销)
                        revoked += 1
                    continue
                row = UnmaskDecision(
                    metadata_id=metadata_id,
                    field=item.field,
                    original_sha256=item.original_sha256,
                    source=item.source,
                    source_payload_sha256=item.source_payload_sha256,
                    start=item.start,
                    masked=item.masked,
                    action=item.action,
                    fill=fill,
                    decided_by=decided_by,
                    note=item.note,
                    code_version=version,
                    created_at=now,
                )
                replaced.append((old, row))
            # 先落下取代, 再写新行: 部分唯一索引不许同一处同时有两条当前判定.
            await session.flush()
            for _, row in replaced:
                session.add(row)
            await session.flush()
            for old, row in replaced:
                if old is not None:
                    old.superseded_by = row.id
                    session.add(old)
            await session.commit()
            for _, row in replaced:
                await session.refresh(row)
            return [row for _, row in replaced], revoked

    async def revoke_bulk_fill_decisions(self) -> int:
        """(Q114) 撤销 12-19 前批量写进去的填字判定 (``is_bulk_fill_decision``): 只标取代, ``superseded_by`` 记 ``REVOKED``,
        不起新行、不排重新还原 (片子现值不动, 等下次重算 / 刮削时这些处按来源明文 / 词表 / 大模型判). 已撤销的不再动, 返回撤销条数."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            rows = (
                await session.exec(
                    current_unmask_decisions().where(
                        col(UnmaskDecision.decided_by) == "user",
                        col(UnmaskDecision.action) == UnmaskDecisionAction.FILL,
                        col(UnmaskDecision.note).is_(None),
                    )
                )
            ).all()
            hits = [row for row in rows if is_bulk_fill_decision(row)]
            now = _utcnow()
            for row in hits:
                row.superseded_at = now
                row.superseded_by = REVOKED
                session.add(row)
            await session.commit()
            return len(hits)

    async def list_unmask_word_decisions(self) -> dict[str, WordDecision]:
        """(fork) 全库人工判定 (当前有效的): 键 → 判定."""
        async with self._session() as session:
            rows = await session.exec(select(UnmaskWordDecision).where(col(UnmaskWordDecision.superseded_at).is_(None)))
            return {row.word_key: WordDecision(action=row.action, word=row.word) for row in rows.all()}

    async def record_unmask_word_decision(
        self,
        word_key: str,
        action: UnmaskDecisionAction | None,
        word: str | None = None,
        note: str | None = None,
        *,
        decided_by: str = "user",
    ) -> bool:
        """(fork) 写一个键的全库人工判定 (只追加, 同单部判定的约定); ``action=None`` 撤销. 与当前判定相同时不写, 返回是否有变化."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            old = (
                await session.exec(
                    select(UnmaskWordDecision).where(
                        col(UnmaskWordDecision.word_key) == word_key, col(UnmaskWordDecision.superseded_at).is_(None)
                    )
                )
            ).first()
            word = word if action is UnmaskDecisionAction.FILL else None
            if old is None and action is None:
                return False
            if old is not None and action is not None and (old.action, old.word, old.note) == (action, word, note):
                return False
            now = _utcnow()
            if old is not None:
                old.superseded_at = now
                old.superseded_by = REVOKED
                session.add(old)
                await session.flush()  # 先落下取代: 部分唯一索引不许同一个键同时有两条当前判定
            if action is not None:
                row = UnmaskWordDecision(
                    word_key=word_key,
                    action=action,
                    word=word,
                    decided_by=decided_by,
                    note=note,
                    code_version=record_code_version(),
                    created_at=now,
                )
                session.add(row)
                await session.flush()
                if old is not None:
                    old.superseded_by = row.id
                    session.add(old)
            await session.commit()
            return True

    async def list_unmask_history(self, metadata_id: int) -> list[UnmaskRecord]:
        """这部全部还原记录, 含已被取代的, 按写入先后."""
        async with self._session() as session:
            rows = await session.exec(
                select(UnmaskRecord)
                .where(col(UnmaskRecord.metadata_id) == metadata_id)
                .order_by(col(UnmaskRecord.created_at), col(UnmaskRecord.id))
            )
            return list(rows.all())
