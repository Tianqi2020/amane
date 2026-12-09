"""类别映射表 (标签写法 → JavLibrary 类别) 与类别显示名覆盖; 影片标签的批量读取与证据查询."""

from collections import Counter
from collections.abc import Sequence

from sqlmodel import col, select

from ...enums import GenreMappingAction, GenreMappingOrigin
from ...parsing.genre_canon import SeedMapping, genre_key
from ..models import GenreMapping, GenreNameOverride, Metadata, MetadataTag, Tag, TagTranslation
from ..repo_types import GenreEvidence, TagFilmRaw, _utcnow
from .base import RepositoryMixinBase, acquire_write_lock, chunks

_PENDING_REASON = "库里出现但类别表与种子都没有收录"
PENDING_CONFIDENCE = 0.0
"""新记下的未知标签: 来源为规则、把握度 0, 表示还没有人或大模型判过."""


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
        """灌入内置种子: 只补库里没有的比对键 (手动、规则与大模型已写下的行不覆盖); 返回新增行数."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            existing = set((await session.exec(select(col(GenreMapping.match_key)))).all())
            added = 0
            for row in rows:
                key = genre_key(row.alias)
                if key in existing:
                    continue
                existing.add(key)
                session.add(
                    GenreMapping(
                        match_key=key,
                        source_name=row.alias,
                        action=row.action,
                        code=row.code,
                        keep_name=row.keep_name,
                        origin=GenreMappingOrigin.SEED,
                        confidence=row.confidence,
                        reason=row.reason,
                    )
                )
                added += 1
            await session.commit()
            return added

    async def add_genre_reviews(self, names: Sequence[str]) -> int:
        """未知标签记成待判映射 (``review``, 来源规则, 把握度 0); 已有行的不动. 返回新增行数."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            added = 0
            seen: set[str] = set()
            for part in chunks(list(dict.fromkeys(names))):
                keys = {genre_key(name): name for name in part}
                have = set(
                    await session.exec(
                        select(col(GenreMapping.match_key)).where(col(GenreMapping.match_key).in_(list(keys)))
                    )
                )
                for key, name in keys.items():
                    if key in have or key in seen:
                        continue
                    seen.add(key)
                    session.add(
                        GenreMapping(
                            match_key=key,
                            source_name=name,
                            action=GenreMappingAction.REVIEW,
                            origin=GenreMappingOrigin.RULE,
                            confidence=PENDING_CONFIDENCE,
                            reason=_PENDING_REASON,
                        )
                    )
                    added += 1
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

    async def list_genre_name_overrides(self) -> dict[str, tuple[str | None, str | None]]:
        async with self._session() as session:
            rows = (await session.exec(select(GenreNameOverride))).all()
            return {row.code: (row.zh_cn, row.zh_tw) for row in rows}

    async def set_genre_name_override(self, code: str, zh_cn: str | None, zh_tw: str | None) -> None:
        """写类别的显示名覆盖 (空串或 ``None`` 表示该语言不覆盖); 两者都空时删行."""
        zh_cn = (zh_cn or "").strip() or None
        zh_tw = (zh_tw or "").strip() or None
        async with self._write_session() as session:
            await acquire_write_lock(session)
            row = await session.get(GenreNameOverride, code)
            if zh_cn is None and zh_tw is None:
                if row is not None:
                    await session.delete(row)
            else:
                if row is None:
                    row = GenreNameOverride(code=code)
                row.zh_cn, row.zh_tw, row.updated_at = zh_cn, zh_tw, _utcnow()
                session.add(row)
            await session.commit()

    async def list_film_tags(self, after_id: int, limit: int) -> list[TagFilmRaw]:
        """按 id 升序取有标签的影片 (``id > after_id``); 最后一条的 ``metadata_id`` 作下一页的 ``after_id``."""
        async with self._session() as session:
            rows = (
                await session.exec(
                    select(col(Metadata.id), col(Metadata.number), col(Metadata.tags))
                    .where(col(Metadata.id) > after_id)
                    .order_by(col(Metadata.id))
                    .limit(limit)
                )
            ).all()
        return [
            TagFilmRaw(metadata_id=meta_id, tags=list(tags or []), raw_tags=[], number=number)
            for meta_id, number, tags in rows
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
