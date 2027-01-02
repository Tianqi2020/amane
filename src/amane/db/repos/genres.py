"""类别映射表 (标签写法 → JavLibrary 类别) 与类别显示名覆盖; 影片标签的批量读取与证据查询."""

from collections import Counter
from collections.abc import Sequence

from sqlalchemy import func
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ...enums import GenreMappingAction, GenreMappingOrigin
from ...parsing.genre_canon import LEARNED_MAPPING_REASON, SeedMapping, genre_key
from ..models import GenreMapping, GenreNameOverride, LearnedGenre, Metadata, MetadataTag, Tag, TagTranslation
from ..repo_types import GenreEvidence, GenreReviewDraft, TagFilmRaw, UndoConflictError, _utcnow, parse_genre_codes
from .base import RepositoryMixinBase, acquire_write_lock, chunks

_PENDING_REASON = "库里出现但类别表与种子都没有收录"
PENDING_CONFIDENCE = 0.0
"""新记下的未知标签: 来源为规则、把握度 0, 表示还没有人或大模型判过."""


def _same_seed(row: GenreMapping, seed: SeedMapping) -> bool:
    return (row.action, row.code, row.keep_name, row.confidence, row.reason, row.source_name) == (
        seed.action,
        seed.code,
        seed.keep_name,
        seed.confidence,
        seed.reason,
        seed.alias,
    )


def _replaceable_by_seed(row: GenreMapping) -> bool:
    """来源为种子的行, 或「刚记下」的待判占位 (规则写的 review、把握度 0, 还没有人或大模型判过)."""
    return row.origin is GenreMappingOrigin.SEED or (
        row.origin is GenreMappingOrigin.RULE
        and row.action is GenreMappingAction.REVIEW
        and row.confidence == PENDING_CONFIDENCE
    )


class GenresRepoMixin(RepositoryMixinBase):
    async def get_genre_mappings(self, keys: Sequence[str]) -> dict[str, GenreMapping]:
        """按映射比对键 (``genre_key``) 批量取映射行."""
        found: dict[str, GenreMapping] = {}
        async with self._session() as session:
            for part in chunks(list(dict.fromkeys(keys))):
                rows = await session.exec(select(GenreMapping).where(col(GenreMapping.match_key).in_(part)))
                found.update({row.match_key: row for row in rows})
        return found

    async def list_genre_mappings(self, *, actions: Sequence[GenreMappingAction] | None = None) -> list[GenreMapping]:
        async with self._session() as session:
            stmt = select(GenreMapping).order_by(col(GenreMapping.id))
            if actions is not None:
                stmt = stmt.where(col(GenreMapping.action).in_(list(actions)))
            return list((await session.exec(stmt)).all())

    async def seed_genre_mappings(self, rows: Sequence[SeedMapping]) -> int:
        """灌入内置种子: 库里没有的比对键补上, 来源为种子的行按当前内置值更新 (种子随版本修订); 其它来源
        (手动、规则、大模型) 的行不动. 返回新增与改动的行数."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            existing = {row.match_key: row for row in (await session.exec(select(GenreMapping))).all()}
            touched = 0
            for seed in rows:
                key = genre_key(seed.alias)
                row = existing.get(key)
                if row is None:
                    row = GenreMapping(
                        match_key=key, source_name=seed.alias, action=seed.action, origin=GenreMappingOrigin.SEED
                    )
                    existing[key] = row
                elif not _replaceable_by_seed(row) or _same_seed(row, seed):
                    continue
                row.source_name = seed.alias
                row.action = seed.action
                row.code = seed.code
                row.keep_name = seed.keep_name
                row.origin = GenreMappingOrigin.SEED
                row.confidence = seed.confidence
                row.reason = seed.reason
                row.updated_at = _utcnow()
                session.add(row)
                touched += 1
            # 当前种子里已经没有的种子行 (种子随版本删改) 一并删掉, 旧版本留下的映射不再生效.
            current = {genre_key(seed.alias) for seed in rows}
            for key, row in existing.items():
                if row.id is not None and row.origin is GenreMappingOrigin.SEED and key not in current:
                    await session.delete(row)
                    touched += 1
            await session.commit()
            return touched

    async def add_genre_reviews(self, drafts: Sequence[GenreReviewDraft]) -> int:
        """未知标签记成待判映射 (``review``, 来源规则, 把握度 0; 名字是落库后的名字, 原文记在 ``raw_names``).

        已有行的不改判定, 只把新出现的原文补进 ``raw_names``. 返回新增行数.
        """
        async with self._write_session() as session:
            await acquire_write_lock(session)
            added = 0
            by_key: dict[str, list[GenreReviewDraft]] = {}
            for draft in drafts:
                by_key.setdefault(genre_key(draft.name), []).append(draft)
            for part in chunks(list(by_key)):
                have = {
                    row.match_key: row
                    for row in await session.exec(select(GenreMapping).where(col(GenreMapping.match_key).in_(part)))
                }
                for key in part:
                    group = by_key[key]
                    raws = [d.raw for d in group if d.raw and genre_key(d.raw) != key]
                    row = have.get(key)
                    if row is None:
                        first = group[0]
                        row = GenreMapping(
                            match_key=key,
                            source_name=first.name,
                            action=GenreMappingAction.REVIEW,
                            code=next((d.code for d in group if d.code), None),
                            origin=GenreMappingOrigin.RULE,
                            confidence=PENDING_CONFIDENCE,
                            reason=next((d.reason for d in group if d.reason), _PENDING_REASON),
                        )
                        added += 1
                    new_raws = [raw for raw in dict.fromkeys(raws) if raw not in row.raw_names]
                    if row.id is not None and not new_raws:
                        continue
                    row.raw_names = [*row.raw_names, *new_raws]
                    session.add(row)
            await session.commit()
            return added

    async def set_genre_mapping(
        self,
        source_name: str,
        action: GenreMappingAction,
        origin: GenreMappingOrigin,
        *,
        code: str | None = None,
        keep_name: str | None = None,
        confidence: float = 1.0,
        reason: str = "",
    ) -> bool:
        """写一行映射 (同键覆盖). 已有手动行时, 非手动写入不覆盖, 返回 ``False``."""
        key = genre_key(source_name)
        async with self._write_session() as session:
            await acquire_write_lock(session)
            row = (await session.exec(select(GenreMapping).where(GenreMapping.match_key == key))).first()
            if row is not None and row.origin is GenreMappingOrigin.MANUAL and origin is not GenreMappingOrigin.MANUAL:
                return False
            if row is None:
                row = GenreMapping(match_key=key, source_name=source_name, action=action, origin=origin)
            row.action = action
            row.code = code
            row.keep_name = keep_name
            row.origin = origin
            row.confidence = confidence
            row.reason = reason
            row.updated_at = _utcnow()
            session.add(row)
            await session.commit()
            return True

    async def delete_manual_genre_mappings(self, source_names: Sequence[str]) -> list[GenreMapping]:
        """删掉这些写法的手动行 (撤销人工判定), 别的来源的行不动; 返回删掉的行 (删前的值)."""
        keys = list(dict.fromkeys(genre_key(name) for name in source_names))
        async with self._write_session() as session:
            await acquire_write_lock(session)
            removed: list[GenreMapping] = []
            for part in chunks(keys):
                rows = await session.exec(
                    select(GenreMapping).where(
                        col(GenreMapping.match_key).in_(part), GenreMapping.origin == GenreMappingOrigin.MANUAL
                    )
                )
                for row in rows:
                    removed.append(GenreMapping.model_validate(row.model_dump()))
                    await session.delete(row)
            await session.commit()
            return removed

    async def delete_review_placeholders(self, names: Sequence[str]) -> int:
        """删掉这些名字刚记下的待判占位 (待判 + 来源规则); 人工 / 大模型 / 种子的行不动. 复合名拆成规范标签后它不再是待判项. 返回删掉的行数."""
        keys = list(dict.fromkeys(genre_key(name) for name in names))
        if not keys:
            return 0
        removed = 0
        async with self._write_session() as session:
            await acquire_write_lock(session)
            for part in chunks(keys):
                rows = await session.exec(
                    select(GenreMapping).where(
                        col(GenreMapping.match_key).in_(part),
                        GenreMapping.action == GenreMappingAction.REVIEW,
                        GenreMapping.origin == GenreMappingOrigin.RULE,
                    )
                )
                for row in rows:
                    await session.delete(row)
                    removed += 1
            await session.commit()
        return removed

    async def list_learned_genres(self) -> list[LearnedGenre]:
        """从 JavLibrary 作品页学到的隐藏类别, 按学到的先后."""
        async with self._session() as session:
            return list(
                (
                    await session.exec(
                        select(LearnedGenre).order_by(col(LearnedGenre.created_at), col(LearnedGenre.code))
                    )
                ).all()
            )

    async def _write_learned_mapping(self, session: AsyncSession, source_name: str, code: str) -> bool:
        key = genre_key(source_name)
        row = (await session.exec(select(GenreMapping).where(GenreMapping.match_key == key))).first()
        if row is not None and row.origin is GenreMappingOrigin.MANUAL:
            return False
        if (
            row is not None
            and row.action is not GenreMappingAction.REVIEW
            and row.origin is not GenreMappingOrigin.SEED
        ):
            return False
        if row is None:
            row = GenreMapping(
                match_key=key, source_name=source_name, action=GenreMappingAction.MAP, origin=GenreMappingOrigin.RULE
            )
        row.action = GenreMappingAction.MAP
        row.code = code
        row.keep_name = None
        row.origin = GenreMappingOrigin.RULE
        row.confidence = 1.0
        row.reason = LEARNED_MAPPING_REASON
        row.updated_at = _utcnow()
        session.add(row)
        return True

    async def set_learned_genre_mapping(self, source_name: str, code: str) -> bool:
        """作品页给出的写法落成映射行 (来源规则, map 到 ``code``). 只写没有行、或只有待审 / 种子占位的键:
        人工与大模型已判定生效的行不动. 返回是否写入."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            written = await self._write_learned_mapping(session, source_name, code)
            await session.commit()
            return written

    async def add_learned_genres(self, rows: Sequence[tuple[str, str, str]], number: str) -> int:
        """登记学到的类别 ``(代码, 名字, kind)`` 并在同一事务里写它的名字映射行: 代码已登记的不动 (幂等),
        任何一步失败整体回滚 (不留孤儿映射行). 返回新登记的个数."""
        added = 0
        async with self._write_session() as session:
            await acquire_write_lock(session)
            for code, name, kind in rows:
                if await session.get(LearnedGenre, code) is None:
                    session.add(LearnedGenre(code=code, name=name, kind=kind, first_number=number))
                    added += 1
                await self._write_learned_mapping(session, name, code)
            await session.commit()
        return added

    async def list_genre_name_overrides(self) -> dict[str, tuple[str | None, str | None]]:
        async with self._session() as session:
            rows = (await session.exec(select(GenreNameOverride))).all()
            return {row.code: (row.zh_cn, row.zh_tw) for row in rows}

    async def set_genre_name_override(
        self,
        code: str,
        zh_cn: str | None,
        zh_tw: str | None,
        *,
        expect: tuple[str | None, str | None] | None = None,
    ) -> tuple[str | None, str | None] | None:
        """写类别的显示名覆盖 (空串或 ``None`` 表示该语言不覆盖); 两者都空时删行. 返回写之前的覆盖值 (没有这一行为 ``None``).

        (fork, Q432) 给了 ``expect`` 而写锁内的现值和它不一样时抛 ``UndoConflictError``, 什么都不写; 没有行按两个 ``None`` 比."""
        zh_cn = (zh_cn or "").strip() or None
        zh_tw = (zh_tw or "").strip() or None
        async with self._write_session() as session:
            await acquire_write_lock(session)
            row = await session.get(GenreNameOverride, code)
            previous = None if row is None else (row.zh_cn, row.zh_tw)
            if expect is not None and (previous or (None, None)) != expect:
                raise UndoConflictError("这个类别的显示名之后又被改过, 没有撤回")
            if zh_cn is None and zh_tw is None:
                if row is not None:
                    await session.delete(row)
            else:
                if row is None:
                    row = GenreNameOverride(code=code)
                row.zh_cn, row.zh_tw, row.updated_at = zh_cn, zh_tw, _utcnow()
                session.add(row)
            await session.commit()
            return previous

    async def list_film_tags(self, after_id: int, limit: int) -> list[TagFilmRaw]:
        """按 id 升序取有标签的影片 (``id > after_id``); 最后一条的 ``metadata_id`` 作下一页的 ``after_id``."""
        async with self._session() as session:
            rows = (
                await session.exec(
                    select(  # type: ignore[call-overload]  # ty: ignore[no-matching-overload]
                        col(Metadata.id),
                        col(Metadata.number),
                        col(Metadata.tags),
                        func.json_extract(col(Metadata.raw), "$.javlibrary.genre_codes"),
                        col(Metadata.studio),
                        col(Metadata.publisher),
                    )
                    .where(col(Metadata.id) > after_id)
                    .order_by(col(Metadata.id))
                    .limit(limit)
                )
            ).all()
        return [
            TagFilmRaw(
                metadata_id=meta_id,
                tags=list(tags or []),
                number=number,
                genre_codes=parse_genre_codes(codes),
                makers=[m for m in (studio, publisher) if m],
            )
            for meta_id, number, tags, codes, studio, publisher in rows
            if meta_id is not None
        ]

    async def genre_evidence(
        self, names: Sequence[str], *, samples: int = 4, co_tags: int = 8
    ) -> dict[str, GenreEvidence]:
        """待判标签的证据: 译名表里以它为译名的日文原文、挂这个标签的影片 (番号与标题) 样本、同片常见的其它标签."""
        out: dict[str, GenreEvidence] = {}
        async with self._session() as session:
            for name in names:
                tag_id = (await session.exec(select(col(Tag.id)).where(Tag.name == name))).first()
                originals = list(
                    (
                        await session.exec(select(col(TagTranslation.source)).where(TagTranslation.translated == name))
                    ).all()
                )
                films: list[str] = []
                co: Counter[str] = Counter()
                if tag_id is not None:
                    ids = list(
                        (
                            await session.exec(
                                select(col(MetadataTag.metadata_id))
                                .where(MetadataTag.tag_id == tag_id)
                                .order_by(col(MetadataTag.metadata_id))
                                .limit(50)
                            )
                        ).all()
                    )
                    for number, title, tags in (
                        await session.exec(
                            select(col(Metadata.number), col(Metadata.title), col(Metadata.tags)).where(
                                col(Metadata.id).in_(ids)
                            )
                        )
                    ).all():
                        if len(films) < samples:
                            films.append(f"{number} {title or ''}".strip())
                        co.update(tag for tag in (tags or []) if tag != name)
                out[name] = GenreEvidence(
                    originals=originals, sample_films=films, co_tags=[tag for tag, _ in co.most_common(co_tags)]
                )
        return out
