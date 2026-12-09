"""标签译名表: 同一个原文固定同一个译名; 改译名时把库里用旧译名的影片一并改过去."""

import re
from collections.abc import Sequence

from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ...enums import Language
from ...utils.glyphs import to_target_glyphs
from ...utils.language import has_kana
from ...utils.name_key import match_key
from ..models import FacetKind, FacetRule, FacetRuleAction, Tag, TagTranslation
from ..repo_types import (
    FacetChange,
    FacetRename,
    MetadataFacetChange,
    TagTranslationChange,
    TagTranslationRepair,
    TagTranslationSnapshot,
    _utcnow,
)
from .base import RepositoryMixinBase, acquire_write_lock, chunks
from .facet_helpers import LINK_FACETS, merge_link_facets, rename_link_facet

_LATIN = re.compile(r"[A-Za-z]")
"""拉丁字母; 汉字也算 Unicode 字母, 不能用 ``has_letter`` 判断."""


class TagTranslationsRepoMixin(RepositoryMixinBase):
    async def get_tag_translations(self, keys: Sequence[str], target: Language) -> dict[str, TagTranslation]:
        """按比对键批量取译名; 键为 ``match_key(原文)``."""
        wanted = list(dict.fromkeys(keys))
        found: dict[str, TagTranslation] = {}
        async with self._session() as session:
            for part in chunks(wanted):
                rows = await session.exec(
                    select(TagTranslation)
                    .where(col(TagTranslation.source_key).in_(part))
                    .where(TagTranslation.target_lang == target)
                )
                found.update({row.source_key: row for row in rows})
        return found

    async def tag_translated_names(self, target: Language) -> set[str]:
        """该语言下所有译名的原样写法 (去重)."""
        async with self._session() as session:
            rows = await session.exec(select(TagTranslation.translated).where(TagTranslation.target_lang == target))
            return set(rows)

    async def add_tag_translation(self, source: str, translated: str, target: Language) -> TagTranslation:
        """写入一行自动译名; 同键同语言已有行时不改, 读回已有的那一行 (并发刮削同一个新标签只落一行)."""
        key = match_key(source)
        async with self._write_session() as session:
            await acquire_write_lock(session)
            existing = (
                await session.exec(
                    select(TagTranslation)
                    .where(TagTranslation.source_key == key)
                    .where(TagTranslation.target_lang == target)
                )
            ).first()
            if existing is not None:
                return existing
            row = TagTranslation(source=source, source_key=key, translated=translated, target_lang=target)
            session.add(row)
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                return (
                    await session.exec(
                        select(TagTranslation)
                        .where(TagTranslation.source_key == key)
                        .where(TagTranslation.target_lang == target)
                    )
                ).one()
            return row

    async def list_tag_translations(
        self, *, search: str | None, offset: int, limit: int
    ) -> tuple[list[TagTranslation], int]:
        """按原文或译名搜索 (不分大小写的子串), 按原文排序."""
        statement = select(TagTranslation)
        count_statement = select(func.count()).select_from(TagTranslation)
        text = (search or "").strip()
        if text:
            pattern = f"%{text.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')}%"
            condition = or_(
                col(TagTranslation.source).ilike(pattern, escape="\\"),
                col(TagTranslation.translated).ilike(pattern, escape="\\"),
            )
            statement = statement.where(condition)
            count_statement = count_statement.where(condition)
        async with self._session() as session:
            total = (await session.exec(count_statement)).one()
            rows = await session.exec(
                statement.order_by(col(TagTranslation.source), col(TagTranslation.id)).offset(offset).limit(limit)
            )
            return list(rows), total

    async def get_tag_translation(self, translation_id: int) -> TagTranslation | None:
        async with self._session() as session:
            return await session.get(TagTranslation, translation_id)

    async def tag_translation_map(self, target: Language) -> dict[str, str]:
        """该语言下 比对键(原文) → 译名 的全表."""
        async with self._session() as session:
            rows = await session.exec(
                select(TagTranslation.source_key, TagTranslation.translated).where(TagTranslation.target_lang == target)
            )
            return dict(rows.all())

    async def delete_mechanical_tag_translations(self, target: Language) -> TagTranslationRepair:
        """删掉不该进表的自动译名, 以及由它们产生的「目标字形 → 非目标字形」别名规则.

        自动译名 (``manual`` 为假) 的原文既没有假名也没有拉丁字母时, 按目标是中文的规则只做字形转换、不进表 (见
        ``handlers/tag_translation.py``). 别名规则只删标签类、源是目标字形而目标不是, 且源或目标与这些行的原文或译名
        同比对键的 alias 规则. 手动改过的行与含假名、含字母的原文不动. 可重复执行.
        """
        async with self._write_session() as session:
            await acquire_write_lock(session)
            rows = [
                row
                for row in (
                    await session.exec(select(TagTranslation).where(TagTranslation.target_lang == target))
                ).all()
                if not row.manual and not has_kana(row.source) and not _LATIN.search(row.source)
            ]
            keys = {match_key(name) for row in rows for name in (row.source, row.translated)}
            deleted_rules = 0
            if keys:
                for rule in (
                    await session.exec(
                        select(FacetRule).where(
                            FacetRule.kind == FacetKind.TAG, FacetRule.action == FacetRuleAction.ALIAS
                        )
                    )
                ).all():
                    rule_target = rule.target_name or ""
                    if (
                        to_target_glyphs(rule.source_name, target) == rule.source_name
                        and to_target_glyphs(rule_target, target) != rule_target
                        and {match_key(rule.source_name), match_key(rule_target)} & keys
                    ):
                        await session.delete(rule)
                        deleted_rules += 1
            deleted = [(row.source, row.translated) for row in rows]
            for row in rows:
                await session.delete(row)
            await session.commit()
            return TagTranslationRepair(deleted=deleted, deleted_rules=deleted_rules)

    async def move_library_tag(self, old_name: str, new_name: str) -> FacetChange | None:
        """库里同比对键的标签改名或并入 ``new_name`` (写别名规则、真值与投影一并处理); 没有这样的标签返回 ``None``."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            change = await _move_library_tag(session, old_name, new_name)
            await session.commit()
            return change

    async def set_tag_translation(self, translation_id: int, translated: str) -> TagTranslationChange | None:
        """改一行的译名并置 ``manual``; 同语言里译名同为旧值的行一并跟着改 (库里只有一个旧译名实体).

        随后库里用旧译名的影片改成新译名: 新译名已存在则合并, 否则改名; 两者都会写旧名到新名的别名规则.
        行不存在返回 ``None``; 新译名为空抛 ``ValueError``.
        """
        new_name = translated.strip()
        if not new_name:
            raise ValueError("译名不能为空")
        async with self._write_session() as session:
            await acquire_write_lock(session)
            row = await session.get(TagTranslation, translation_id)
            if row is None:
                return None
            old_name = row.translated
            if old_name == new_name:
                row.manual = True
                session.add(row)
                await session.commit()
                return TagTranslationChange(item=row, old=old_name)
            siblings = (
                await session.exec(
                    select(TagTranslation)
                    .where(TagTranslation.translated == old_name)
                    .where(TagTranslation.target_lang == row.target_lang)
                )
            ).all()
            now = _utcnow()
            for sibling in siblings:
                sibling.translated = new_name
                sibling.updated_at = now
                if sibling.id == row.id:
                    sibling.manual = True
                session.add(sibling)
            # 译名表与库里的标签在同一个事务里改: 要么都改, 要么都不改.
            facet = await _move_library_tag(session, old_name, new_name)
            await session.commit()
            await session.refresh(row)
            return TagTranslationChange(item=row, old=old_name, facet=facet)

    async def sync_tag_translation_rename(self, old_name: str, new_name: str) -> int:
        """分类页把标签 ``old_name`` 改名 / 合并成 ``new_name`` 之后, 译名表里译名为旧名的行跟着改并置 ``manual``.

        返回改动的行数. 之后刮削同一个原文得到的就是用户改后的名字.
        """
        return len(await self.follow_tag_translation_rename(old_name, new_name))

    async def follow_tag_translation_rename(
        self, old_name: str, new_name: str, *, mark_manual: bool = True
    ) -> list[TagTranslationSnapshot]:
        """同 ``sync_tag_translation_rename``, 返回被改的行改动前的值 (重名合并据此支持撤销).

        译名已经等于新名的行不动. ``mark_manual`` 为假时 (机械的合并与补救) 改过的行保持原来的 ``manual``.
        """
        if old_name == new_name:
            return []
        async with self._write_session() as session:
            await acquire_write_lock(session)
            # 按比对键匹配: 库里的标签可能是另一种字形的写法, 译名表里仍是原来的写法.
            old_key = match_key(old_name)
            rows = [
                row
                for row in (await session.exec(select(TagTranslation))).all()
                if match_key(row.translated) == old_key and row.translated != new_name
            ]
            snapshots = [
                TagTranslationSnapshot(id=row.id, translated=row.translated, manual=row.manual)
                for row in rows
                if row.id is not None
            ]
            now = _utcnow()
            for row in rows:
                row.translated = new_name
                row.manual = row.manual or mark_manual
                row.updated_at = now
                session.add(row)
            await session.commit()
            return snapshots


async def _move_library_tag(session: AsyncSession, old_name: str, new_name: str) -> FacetChange | None:
    """库里用旧译名的标签换成新译名, 复用标签改名 / 合并的路径 (别名规则、真值与投影一并处理).

    库里的标签按比对键找: 写库归一可能把译名落成另一种字形的已有标签, 同键的多个标签都要处理.
    新译名已有同名标签就并进去, 否则先把同键标签并成一个再改名. 改名记录里写库里实际的旧名.
    没有同键标签时没有可改的, 返回 ``None``. 调用方须先取得写锁并负责提交.
    """
    spec = LINK_FACETS[FacetKind.TAG]
    old_key = match_key(old_name)
    old_tags = list((await session.exec(select(Tag).where(Tag.match_key == old_key).order_by(col(Tag.id)))).all())
    new_tag = (await session.exec(select(Tag).where(Tag.name == new_name))).first()
    sources = [t for t in old_tags if new_tag is None or t.id != new_tag.id]
    if not sources:
        return None
    old_names = [t.name for t in sources]  # 改名会就地改实体, 先记下实际的旧名
    parts: list[FacetChange] = []
    if new_tag is not None and new_tag.id is not None:
        target_id = new_tag.id
        merge_ids = {t.id for t in sources if t.id is not None}
    else:
        base, *rest = sources
        assert base.id is not None
        target_id = base.id
        merge_ids = {t.id for t in rest if t.id is not None}
    if merge_ids:
        parts.append(await merge_link_facets(session, spec, target_id, merge_ids))
    if new_tag is None:
        parts.append(await rename_link_facet(session, spec, target_id, new_name))
    return _combine(parts, old_names, new_name)


def _combine(parts: list[FacetChange], old_names: list[str], new_name: str) -> FacetChange:
    """合并几步改动: 每个影片取最初的旧值与最终的新值, 改名记录直接写实际旧名到新译名."""
    changes: dict[int, MetadataFacetChange] = {}
    for part in parts:
        for change in part.changes:
            seen = changes.get(change.metadata_id)
            changes[change.metadata_id] = (
                change
                if seen is None
                else MetadataFacetChange(metadata_id=change.metadata_id, before=seen.before, after=change.after)
            )
    return FacetChange(
        item=parts[-1].item,
        renames=[FacetRename(kind=FacetKind.TAG, old=name, new=new_name) for name in old_names if name != new_name],
        changes=list(changes.values()),
        aliased=[name for part in parts for name in part.aliased],
        rule_changes=[rule for part in parts for rule in part.rule_changes],
    )
