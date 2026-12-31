"""标签译名表: 同一个原文固定同一个译名; 改译名时把库里用旧译名的影片一并改过去."""

import re
from collections.abc import Collection, Mapping, Sequence

from sqlalchemy import delete as sqla_delete
from sqlalchemy import exists, func, or_
from sqlalchemy.exc import IntegrityError
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ...aggregate.stale import current_sources
from ...enums import Language
from ...parsing import is_protected_vr_spelling
from ...undo import BATCH_SIZE, Staged, new_batch, recording, staged  # (fork)
from ...utils.glyphs import is_target_glyph
from ...utils.language import has_kana  # (fork)
from ...utils.name_key import match_key
from ...utils.refusal import is_translation_refusal
from ..locked_skip_models import FacetLockedSkip  # (fork)
from ..models import (
    FacetKind,
    FacetRule,
    FacetRuleAction,
    FacetRuleOrigin,
    Metadata,
    MetadataTag,
    SortOrder,
    Tag,
    TagTranslation,
)
from ..raw_archive import get_archive_dir, record_field_changes
from ..repo_types import (
    FacetChange,
    FacetRename,
    MechanicalTagTranslation,
    MetadataFacetChange,
    TagFilmRaw,
    TagTranslationChange,
    TagTranslationSnapshot,
    UndoConflictError,
    _utcnow,
    parse_genre_codes,
)
from ..review_sort import TagTranslationSortField, order_clauses
from .base import RepositoryMixinBase, acquire_write_lock, chunks
from .facet_helpers import (
    LINK_FACETS,
    _load_facet_values_by_ids,
    merge_link_facets,
    rename_link_facet,
    restore_facet_values,
    revert_rule_changes,
)
from .facet_locks import record_locked_skips, retarget_locked_skips, user_locked_facets  # (fork)
from .facet_rename_record import (  # (fork)
    RENAME_KIND,
    RenameScope,
    add_changes,
    films_of,
    roll_back,
)
from .facet_rename_record import snapshot as rename_snapshot  # (fork)
from .orphans import OrphanEntity, OrphanKindScan, prune_recorded  # (fork)

_KANA_OR_LATIN = re.compile(r"[぀-ヿ･-ﾟA-Za-z]")
"""平假名、片假名 (含半角片假名) 与拉丁字母, 比台账 C24 的判据多了半角片假名 (它们是合法的假名原文); 汉字也算 Unicode 字母, 不能用 ``has_letter`` 判断."""


async def _drop_unlinked_tags(session: AsyncSession, records: Staged, names: Sequence[str]) -> int:
    """(fork) ``names`` 里没有影片关联、也不是收藏的标签实体删掉并记进撤销记录; 不提交. 返回删除数."""
    items: list[OrphanEntity] = []
    linked = exists().where(col(MetadataTag.tag_id) == col(Tag.id))
    for part in chunks(list(names)):
        stmt = select(Tag).where(col(Tag.name).in_(part), col(Tag.is_favorite).is_not(True), ~linked)
        items += [
            OrphanEntity(id=tag.id, name=tag.name) for tag in (await session.exec(stmt)).all() if tag.id is not None
        ]
    scans = [OrphanKindScan(kind=FacetKind.TAG, items=items)]
    done = await prune_recorded(session, scans, records, context="改标签时清掉", withdraw_reviews=False)
    return len(items) if done else 0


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

    async def restore_tag_translation(
        self, translation_id: int, translated: str, manual: bool, *, expect: str | None = None
    ) -> TagTranslationChange | None:
        """(fork) 撤销改译名: 库里标签与同名行一起改回, 手改标记恢复原值."""
        change = await self.set_tag_translation(translation_id, translated, expect=expect)
        if change is None:
            return None
        async with self._write_session() as session:
            await acquire_write_lock(session)
            row = await session.get(TagTranslation, translation_id)
            if row is not None:
                row.manual = manual
                session.add(row)
                await session.commit()
        return change

    async def list_manual_tag_translations(self, target: Language) -> list[TagTranslation]:
        """(fork) 该语言下用户改过的译名行."""
        async with self._session() as session:
            stmt = select(TagTranslation).where(TagTranslation.target_lang == target, col(TagTranslation.manual))
            return list((await session.exec(stmt)).all())

    async def add_tag_translation(self, source: str, translated: str, target: Language) -> TagTranslation:
        """写入一行自动译名; 同键同语言已有行时不改, 读回已有的那一行 (并发刮削同一个新标签只落一行)."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            row = await _add_translation(session, source, translated, target)
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                return (
                    await session.exec(
                        select(TagTranslation)
                        .where(TagTranslation.source_key == match_key(source))
                        .where(TagTranslation.target_lang == target)
                    )
                ).one()
            await session.refresh(row)
            return row

    async def list_tag_translations(
        self,
        *,
        search: str | None,
        offset: int,
        limit: int,
        sort: TagTranslationSortField | None = None,
        order: SortOrder | None = None,
    ) -> tuple[list[TagTranslation], int]:
        """按原文或译名搜索 (不分大小写的子串), 默认按原文排序; ``sort`` 给定时按所选字段, 同键仍按原文、id 破平."""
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
            clauses = order_clauses(
                {
                    TagTranslationSortField.SOURCE: [col(TagTranslation.source)],
                    TagTranslationSortField.TRANSLATED: [col(TagTranslation.translated)],
                    TagTranslationSortField.MANUAL: [col(TagTranslation.manual)],
                },
                sort,
                order,
                [col(TagTranslation.source), col(TagTranslation.id)],
            )
            rows = await session.exec(statement.order_by(*clauses).offset(offset).limit(limit))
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

    async def tag_translation_rows(self, target: Language) -> list[tuple[int, str]]:
        """该语言下每个译名行的 (id, 译名)."""
        async with self._session() as session:
            rows = await session.exec(
                select(TagTranslation.id, TagTranslation.translated).where(TagTranslation.target_lang == target)
            )
            return [(row_id, translated) for row_id, translated in rows.all() if row_id is not None]

    @staticmethod
    async def _non_target_tag_alias_rules(session: AsyncSession, target: Language) -> list[FacetRule]:
        """「源是目标字形、目标不是」的标签别名规则 (含假名的目标也不算), 不分来路; 目标是 VR 固定写法的不算."""
        rules = await session.exec(
            select(FacetRule).where(FacetRule.kind == FacetKind.TAG, FacetRule.action == FacetRuleAction.ALIAS)
        )
        return [
            rule
            for rule in rules.all()
            if is_target_glyph(rule.source_name, target)
            and not is_target_glyph(rule.target_name or "", target)
            and not is_protected_vr_spelling(rule.target_name or "")  # 指向 VR 写法的规则是认得出 VR 所必需的
        ]

    async def list_non_target_tag_alias_rules(self, target: Language) -> list[tuple[str, str, FacetRuleOrigin]]:
        """只读: 同上口径的规则 (源, 目标, 来路)."""
        async with self._session() as session:
            return [
                (rule.source_name, rule.target_name or "", rule.origin)
                for rule in await self._non_target_tag_alias_rules(session, target)
            ]

    async def delete_non_target_tag_alias_rules(self, target: Language) -> list[tuple[str, str]]:
        """删掉「源是目标字形、目标不是」的自动标签别名规则, 返回删掉的 (源, 目标).

        这类规则会把已经转好的目标字形标签改回日文字形或含假名的写法. 规则与译名行无关, 可重复执行.
        来路记为手动的 (``origin=MANUAL``, 含用户手建和程序合并写下的, 分不出来) 一律不删; 删掉的记一条撤销记录,
        可在修改记录里放回.
        """
        async with self._write_session() as session, staged(session) as records:
            await acquire_write_lock(session)
            rules = [
                rule
                for rule in await self._non_target_tag_alias_rules(session, target)
                if rule.origin != FacetRuleOrigin.MANUAL
            ]
            if not rules:
                return []
            batch = new_batch() if len(rules) > BATCH_SIZE else None
            for start in range(0, len(rules), BATCH_SIZE):
                part = rules[start : start + BATCH_SIZE]
                entry = records.new(
                    kind="rule_delete",
                    title=f"标签译名修复删除标签规则 {len(part)} 条 ({'、'.join(r.source_name for r in part[:3])})",
                    action="delete",
                    entity="facet_rules",
                    batch=batch,
                )
                await entry.capture("facet_rules", [rule.id for rule in part])
                for rule in part:
                    await session.delete(rule)
                await entry.stage()
            deleted = [(rule.source_name, rule.target_name or "") for rule in rules]
            await records.commit()
            return deleted

    async def tag_alias_target(self, name: str) -> str | None:
        """标签 ``name`` 作为来源名的别名规则的目标名; 没有这样的规则返回 ``None``."""
        async with self._session() as session:
            return (
                await session.exec(
                    select(FacetRule.target_name).where(
                        FacetRule.kind == FacetKind.TAG,
                        FacetRule.action == FacetRuleAction.ALIAS,
                        FacetRule.source_name == name,
                    )
                )
            ).first()

    async def list_mechanical_tag_translations(self) -> list[MechanicalTagTranslation]:
        """中文目标语言下不该进表的自动译名: ``manual`` 为假, 原文没有假名也没有拉丁字母 (与台账 C24 同口径)."""
        async with self._session() as session:
            rows = await session.exec(
                select(TagTranslation).where(
                    col(TagTranslation.target_lang).in_([Language.ZH_CN, Language.ZH_TW]),
                    col(TagTranslation.manual).is_(False),
                )
            )
            return [
                MechanicalTagTranslation(id=row.id, source=row.source, translated=row.translated)
                for row in rows
                if row.id is not None and not _KANA_OR_LATIN.search(row.source)
            ]

    async def list_auto_tag_translations(self) -> list[MechanicalTagTranslation]:
        """全部 ``manual`` 为假的译名行 (任何语言)."""
        async with self._session() as session:
            rows = await session.exec(select(TagTranslation).where(col(TagTranslation.manual).is_(False)))
            return [
                MechanicalTagTranslation(id=row.id, source=row.source, translated=row.translated)
                for row in rows
                if row.id is not None
            ]

    async def delete_tag_translations(self, ids: Sequence[int]) -> int:
        """按 id 删译名行, 返回删除行数."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            deleted = 0
            for part in chunks(list(ids)):
                for row in (await session.exec(select(TagTranslation).where(col(TagTranslation.id).in_(part)))).all():
                    await session.delete(row)
                    deleted += 1
            await session.commit()
            return deleted

    async def list_tag_films_by_keys(self, keys: set[str]) -> list[TagFilmRaw]:
        """标签比对键在 ``keys`` 里的影片: 标签真值与各站原始快照里的标签原文."""
        async with self._session() as session:
            tag_ids = [
                tag_id
                for part in chunks(sorted(keys))
                for tag_id in (await session.exec(select(Tag.id).where(col(Tag.match_key).in_(part)))).all()
            ]
            metadata_ids: set[int] = set()
            for part in chunks(tag_ids):
                metadata_ids.update(
                    (await session.exec(select(MetadataTag.metadata_id).where(col(MetadataTag.tag_id).in_(part)))).all()
                )
        return await self.list_tag_films(metadata_ids)

    async def list_tag_films(self, metadata_ids: Collection[int]) -> list[TagFilmRaw]:
        """(fork) 这些影片的标签真值与各站原始快照里的标签原文."""
        async with self._session() as session:
            films: list[TagFilmRaw] = []
            for part in chunks(sorted(metadata_ids)):
                for meta in (await session.exec(select(Metadata).where(col(Metadata.id).in_(part)))).all():
                    if meta.id is None:
                        continue
                    by_site = {
                        site: [tag for tag in (payload.get("tags") or []) if isinstance(tag, str)]
                        for site, payload in current_sources(meta.raw).items()
                    }
                    online = {site: tags for site, tags in by_site.items() if site.split(":", 1)[0] != "local_nfo"}
                    raw_tags = [tag for tags in by_site.values() for tag in tags]
                    films.append(
                        TagFilmRaw(
                            metadata_id=meta.id,
                            tags=list(meta.tags),
                            raw_tags=raw_tags,
                            online_raw_tags=[tag for tags in online.values() for tag in tags],
                            source_raw_tags=online.get(meta.field_sources.get("tags", ""), []),
                            number=meta.number,
                            genre_codes=parse_genre_codes((meta.raw.get("javlibrary") or {}).get("genre_codes")),
                            makers=[m for m in (meta.studio, meta.publisher) if m],
                        )
                    )
            return films

    async def set_film_tags(
        self,
        changes: Sequence[MetadataFacetChange],
        *,
        source: str = "unknown",
        nfo_renames: Mapping[int, Sequence[FacetRename]] | None = None,
        skipped: set[int] | None = None,
    ) -> list[MetadataFacetChange]:
        """把影片的标签真值从 ``after`` 改成 ``before`` 并重建投影, 不写治理规则; 返回实际改了的.

        真值已不等于 ``after`` 的影片不动. 被换掉的标签实体不再有影片关联、也不是收藏时随之删除.
        ``source`` 是做这次改动的任务类型 (或 ``manual``), 写进改前改后记录 (``db/raw_archive.py``).
        (fork) 删掉的标签实体记进撤销记录.

        (fork) 用户锁住标签的影片不改, 改动记进「锁住未改」(``nfo_renames``: 影片 id → 这一步本来要同步进 NFO 的改动), 影片 id 放进
        ``skipped``.
        """
        async with self._write_session() as session, staged(session) as records:
            await acquire_write_lock(session)
            locked = await user_locked_facets(session, [c.metadata_id for c in changes])  # (fork) A-18
            held = [c for c in changes if "tags" in locked.get(c.metadata_id, ())]
            changes = [c for c in changes if "tags" not in locked.get(c.metadata_id, ())]
            if held:
                current = await _load_facet_values_by_ids(session, [c.metadata_id for c in held])
                blocked = [
                    MetadataFacetChange(metadata_id=c.metadata_id, before=c.after, after=c.before)
                    for c in held
                    if c.metadata_id in current and current[c.metadata_id].tags == c.after
                ]
                await record_locked_skips(session, FacetKind.TAG, blocked, source=source, nfo_renames=nfo_renames)
                if skipped is not None:
                    skipped.update(c.metadata_id for c in blocked)
            applied = await restore_facet_values(session, FacetKind.TAG, changes)
            # 恢复的是 before: 这次的「改前」是 change.after, 「改后」是 change.before.
            await _record_tag_changes(session, applied, source=source, restore=True)
            replaced = {name for change in applied for name in change.after if name not in change.before}
            await _drop_unlinked_tags(session, records, sorted(replaced))  # (fork)
            await records.commit()
            return applied

    async def delete_unlinked_tags(self, names: Sequence[str]) -> int:
        """删掉 ``names`` 里没有影片关联、也不是收藏的标签实体, 返回删除数; 有关联或已收藏的不动."""
        async with self._write_session() as session, staged(session) as records:  # (fork)
            await acquire_write_lock(session)
            deleted = await _drop_unlinked_tags(session, records, sorted(set(names)))
            await records.commit()
            return deleted

    async def move_library_tag(
        self,
        old_name: str,
        new_name: str,
        *,
        keep_vr: bool = False,
        keep_rules: bool = True,
        source: str = "unknown",
        follow_translations: bool = False,
        skip_manual: bool = False,
        add_translation: tuple[str, str, Language] | None = None,
        writes_nfo: bool = False,
        skipped: set[int] | None = None,
    ) -> FacetChange | None:
        """库里同比对键的标签改名或并入 ``new_name`` (写别名规则、真值与投影一并处理); 没有这样的标签返回 ``None``.

        ``keep_rules`` 为假时, 这次改名写下的别名规则随即还原, 库里只留下真值与投影的改动.
        ``source`` 是做这次改动的任务类型 (或 ``manual``), 影片标签的改前改后写进改动记录 (``db/raw_archive.py``).

        (fork) 维护任务的改名要和译名表一起提交 (分两步写, 中间被杀重跑时看不到已改的名字, 补不回): ``add_translation``
        (原文, 译名, 语言) 写一行自动译名, 表里现有的译名记在返回值的 ``table_translation``; ``follow_translations`` 让译名为旧名的行
        跟着改成新名 (不置 ``manual``; ``skip_manual`` 时手改过的行不动).
        """
        async with self._write_session() as session:
            await acquire_write_lock(session)
            # (fork) 改名前取关联到同键标签的影片: 查锁住的片只查这些, 不每个标签扫一遍全库
            linked = [] if keep_rules else await _films_of_key(session, old_name)
            change = await _move_library_tag(session, old_name, new_name, keep_vr=keep_vr)
            if change is not None and not keep_rules:
                await revert_rule_changes(session, FacetKind.TAG, change.rule_changes)
                change.rule_changes = []
                change.aliased = []
            if change is not None:
                # (fork) A-18: 锁住的片真值没跟着改, 规则又还原了的话只能靠这里记下
                olds = {rename.old for rename in change.renames}
                await retarget_locked_skips(session, FacetKind.TAG, olds, new_name)
                if not keep_rules and olds:
                    blocked = await _locked_tag_renames(session, olds, new_name, linked)
                    nfo = {
                        c.metadata_id: [
                            FacetRename(kind=FacetKind.TAG, old=old, new=new_name) for old in c.before if old in olds
                        ]
                        for c in blocked
                    }
                    await record_locked_skips(
                        session, FacetKind.TAG, blocked, source=source, nfo_renames=nfo if writes_nfo else None
                    )
                    if skipped is not None:
                        skipped.update(c.metadata_id for c in blocked)
                await _record_tag_changes(session, change.changes, source=source)
                if add_translation is not None:
                    change.table_translation = (await _add_translation(session, *add_translation)).translated
                if follow_translations:
                    for rename in change.renames:
                        await follow_translation_rows(
                            session, rename.old, rename.new, mark_manual=False, skip_manual=skip_manual
                        )
            await session.commit()
            return change

    async def set_tag_translation(
        self, translation_id: int, translated: str, *, expect: str | None = None
    ) -> TagTranslationChange | None:
        """改一行的译名并置 ``manual``; 同语言里译名同为旧值的行一并跟着改 (库里只有一个旧译名实体).

        随后库里用旧译名的影片改成新译名: 新译名已存在则合并, 否则改名; 两者都会写旧名到新名的别名规则.
        行不存在返回 ``None``; 新译名为空抛 ``ValueError``. ``expect`` (fork) 给了而现在的译名不是它时抛 ``UndoConflictError``, 什么都不写.
        """
        new_name = translated.strip()
        if not new_name:
            raise ValueError("译名不能为空")
        async with self._write_session() as session:
            await acquire_write_lock(session)
            row = await session.get(TagTranslation, translation_id)
            if row is None:
                return None
            old_name, old_manual = row.translated, row.manual  # (fork) 「改前」值与写在同一事务里读
            if expect is not None and old_name != expect:
                raise UndoConflictError(f"译名之后又被改过 (现在是「{old_name}」), 没有撤回")
            if old_name == new_name:
                row.manual = True
                session.add(row)
                await session.commit()
                return TagTranslationChange(item=row, old=old_name, old_manual=old_manual)
            scope = await _translation_scope(session, translation_id, old_name, new_name)  # (fork)
            moved = await _film_tags(session, scope.films)
            if await roll_back(session, scope):  # (fork) 改回上次的译名: 整个放回
                return await self._rolled_back(translation_id, old_name, old_manual, new_name, moved)
            siblings = (
                await session.exec(
                    select(TagTranslation)
                    .where(TagTranslation.translated == old_name)
                    .where(TagTranslation.target_lang == row.target_lang)
                )
            ).all()
            async with recording(  # (fork) 译名表与标签动过的行都记下, 可在修改记录里改回
                session,
                kind=RENAME_KIND,
                title=f"改译名: {old_name} → {new_name}",
                action="set_translation",
                entity=scope.key,
                entity_id=translation_id,
                payload={"old": old_name, "new": new_name, "films": list(scope.films)},
            ) as rec:
                before = await rename_snapshot(session, scope)
                now = _utcnow()
                for sibling in siblings:
                    sibling.translated = new_name
                    sibling.updated_at = now
                    if sibling.id == row.id:
                        sibling.manual = True
                    session.add(sibling)
                # (fork) 改回上次的译名: 上次写下的「新译名 → 现译名」规则要先撤掉, 不然标签改不回去.
                await session.exec(
                    sqla_delete(FacetRule).where(
                        col(FacetRule.kind) == FacetKind.TAG,
                        col(FacetRule.source_name) == new_name,
                        col(FacetRule.target_name) == old_name,
                    )
                )
                # 译名表与库里的标签在同一个事务里改: 要么都改, 要么都不改.
                facet = await _move_library_tag(session, old_name, new_name)
                if facet is not None:
                    await _record_tag_changes(session, facet.changes, source="manual")
                add_changes(rec, before, await rename_snapshot(session, scope))
                rec.payload["stamp"] = _utcnow().isoformat()
                await rec.commit()
            await session.refresh(row)
            return TagTranslationChange(item=row, old=old_name, old_manual=old_manual, facet=facet)

    async def _rolled_back(
        self, translation_id: int, old_name: str, old_manual: bool, new_name: str, moved: dict[int, list[str]]
    ) -> TagTranslationChange | None:
        """(fork) 放回之后按实际结果拼出这次改动 (同步 NFO 用)."""
        async with self._session() as session:
            row = await session.get(TagTranslation, translation_id)
            if row is None:
                return None
            now = await _film_tags(session, list(moved))
        changes = [
            MetadataFacetChange(metadata_id=film, before=tags, after=now[film])
            for film, tags in moved.items()
            if film in now and now[film] != tags
        ]
        renames = [FacetRename(kind=FacetKind.TAG, old=old_name, new=new_name)]
        facet = FacetChange(renames=renames, changes=changes)
        return TagTranslationChange(item=row, old=old_name, old_manual=old_manual, facet=facet)

    async def sync_tag_translation_rename(self, old_name: str, new_name: str) -> int:
        """分类页把标签 ``old_name`` 改名 / 合并成 ``new_name`` 之后, 译名表里译名为旧名的行跟着改并置 ``manual``.

        返回改动的行数. 之后刮削同一个原文得到的就是用户改后的名字.
        """
        return len(await self.follow_tag_translation_rename(old_name, new_name))

    async def follow_tag_translation_rename(
        self, old_name: str, new_name: str, *, mark_manual: bool = True, skip_manual: bool = False
    ) -> list[TagTranslationSnapshot]:
        """同 ``sync_tag_translation_rename``, 返回被改的行改动前的值 (重名合并据此支持撤销).

        译名已经等于新名的行不动; ``skip_manual`` 为真时 ``manual`` 的行也不动. ``mark_manual`` 为假时 (机械的合并与补救) 改过的行保持原来的 ``manual``.
        """
        if old_name == new_name:
            return []
        async with self._write_session() as session:
            await acquire_write_lock(session)
            snapshots = await follow_translation_rows(
                session, old_name, new_name, mark_manual=mark_manual, skip_manual=skip_manual
            )
            await session.commit()
            return snapshots


async def _add_translation(session: AsyncSession, source: str, translated: str, target: Language) -> TagTranslation:
    """``add_tag_translation`` 的事务内部分 (不提交)."""
    key = match_key(source)
    existing = (
        await session.exec(
            select(TagTranslation).where(TagTranslation.source_key == key).where(TagTranslation.target_lang == target)
        )
    ).first()
    if existing is None:
        row = TagTranslation(source=source, source_key=key, translated=translated, target_lang=target)
        session.add(row)
        return row
    # (fork) 旧的自动译名还带假名 (没译好): 换成这次的
    chinese = target in (Language.ZH_CN, Language.ZH_TW)
    stale = (chinese and has_kana(existing.translated) and not has_kana(translated)) or is_translation_refusal(
        existing.translated, existing.source
    )  # (fork) 或是模型的拒答句
    if stale and not existing.manual:
        existing.translated, existing.updated_at = translated, _utcnow()
        session.add(existing)
    return existing


async def follow_translation_rows(
    session: AsyncSession, old_name: str, new_name: str, *, mark_manual: bool, skip_manual: bool = False
) -> list[TagTranslationSnapshot]:
    """(fork) ``follow_tag_translation_rename`` 的事务内部分 (不提交): 返回被改的行改动前的值."""
    if old_name == new_name:
        return []
    # 按比对键匹配: 库里的标签可能是另一种字形的写法, 译名表里仍是原来的写法.
    old_key = match_key(old_name)
    rows = [
        row
        for row in (await session.exec(select(TagTranslation))).all()
        if match_key(row.translated) == old_key and row.translated != new_name and not (skip_manual and row.manual)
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
    return snapshots


_NUMBER_LOOKUP_BATCH = 500


async def _record_tag_changes(
    session: AsyncSession, changes: Sequence[MetadataFacetChange], *, source: str, restore: bool = False
) -> None:
    """影片标签真值改动写进改前改后记录. 番号分批查 (IN 不超参数上限), 一批只开关一次文件.

    ``restore`` 为真时 ``change.after`` 是改前、``change.before`` 是改后 (``set_film_tags`` 把值恢复成 ``before``).
    """
    if not changes or get_archive_dir() is None:
        return
    for start in range(0, len(changes), _NUMBER_LOOKUP_BATCH):
        chunk = changes[start : start + _NUMBER_LOOKUP_BATCH]
        numbers = dict(
            (
                await session.exec(
                    select(Metadata.id, Metadata.number).where(col(Metadata.id).in_([c.metadata_id for c in chunk]))
                )
            ).all()
        )
        record_field_changes(
            kind="metadata",
            field="tags",
            source=source,
            items=[
                (
                    c.metadata_id,
                    numbers.get(c.metadata_id),
                    c.after if restore else c.before,
                    c.before if restore else c.after,
                )
                for c in chunk
            ],
        )


async def _translation_scope(session: AsyncSession, translation_id: int, old: str, new: str) -> RenameScope:
    """(fork) 改一行译名会动到的标签与影片."""
    stmt = select(Tag).where(or_(col(Tag.match_key) == match_key(old), col(Tag.name) == new))
    tags = sorted((await session.exec(stmt)).all(), key=lambda t: t.id or 0)
    films: set[int] = set()
    for tag in tags:
        assert tag.id is not None
        films.update(await films_of(session, FacetKind.TAG, tag.id, tag.name))
    ids = tuple(tag.id for tag in tags if tag.id is not None)
    return RenameScope(FacetKind.TAG, translation_id, old, new, tuple(sorted(films)), "tag_translations", ids)


async def _film_tags(session: AsyncSession, films: Sequence[int]) -> dict[int, list[str]]:
    out: dict[int, list[str]] = {}
    for chunk in chunks(list(films)):
        for film, tags in (
            await session.exec(select(Metadata.id, Metadata.tags).where(col(Metadata.id).in_(chunk)))
        ).all():
            if film is not None:
                out[film] = list(tags or [])
    return out


async def _films_of_key(session: AsyncSession, name: str) -> list[int]:
    """(fork) 关联着与 ``name`` 同比对键标签的影片 (走关联表索引)."""
    query = select(MetadataTag.metadata_id).join(Tag, col(Tag.id) == col(MetadataTag.tag_id))
    return list((await session.exec(query.where(col(Tag.match_key) == match_key(name)))).all())


async def _locked_tag_renames(
    session: AsyncSession, olds: set[str], new: str, linked: Sequence[int]
) -> list[MetadataFacetChange]:
    """(fork) ``linked`` 里用户锁住标签、真值里还写着 ``olds`` 的影片, 本来会改成什么.

    另查已有挡下记录的影片 (锁住的片关联行可能早已指向改过名的实体). 锁在写锁里现查, 任务中途新锁的片也算.
    """
    recorded = select(FacetLockedSkip.metadata_id).where(col(FacetLockedSkip.kind) == FacetKind.TAG)
    candidates = sorted({*linked, *(await session.exec(recorded)).all()})
    locked = [
        mid
        for chunk in chunks(candidates)
        for mid, fields in (await user_locked_facets(session, chunk)).items()
        if "tags" in fields
    ]
    out: list[MetadataFacetChange] = []
    for mid, values in sorted((await _load_facet_values_by_ids(session, locked)).items()):
        if olds.intersection(values.tags):
            after = list(dict.fromkeys(new if tag in olds else tag for tag in values.tags))
            out.append(MetadataFacetChange(metadata_id=mid, before=values.tags, after=after))
    return out


async def _move_library_tag(
    session: AsyncSession, old_name: str, new_name: str, *, keep_vr: bool = False
) -> FacetChange | None:
    """库里用旧译名的标签换成新译名, 复用标签改名 / 合并的路径 (别名规则、真值与投影一并处理).

    库里的标签按比对键找: 写库归一可能把译名落成另一种字形的已有标签, 同键的多个标签都要处理.
    新译名已有同名标签就并进去, 否则先把同键标签并成一个再改名. 改名记录里写库里实际的旧名.
    没有同键标签时没有可改的, 返回 ``None``. ``keep_vr`` 为真时, 新名本身不是 VR 标签就不动同键的 VR 标签
    (VR 标签用全角字母写, 不参与字形转换). 调用方须先取得写锁并负责提交.
    """
    spec = LINK_FACETS[FacetKind.TAG]
    old_key = match_key(old_name)
    old_tags = list((await session.exec(select(Tag).where(Tag.match_key == old_key).order_by(col(Tag.id)))).all())
    new_tag = (await session.exec(select(Tag).where(Tag.name == new_name))).first()
    sources = [
        t
        for t in old_tags
        if (new_tag is None or t.id != new_tag.id)
        and not (keep_vr and not is_protected_vr_spelling(new_name) and is_protected_vr_spelling(t.name))
    ]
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
