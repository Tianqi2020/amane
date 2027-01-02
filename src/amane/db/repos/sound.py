"""合集识别的声纹 (fork): 从哪些文件取声音."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace

from sqlmodel import col, func, select

from ...parsing import parse_file_info
from ..compilation_models import CompilationEdit, MovieCompilation
from ..models import MediaFile, Metadata
from ..transcode_models import TranscodeJob, TranscodeStatus
from .base import RepositoryMixinBase, chunks


@dataclass(frozen=True, slots=True)
class SoundFile:
    """影片的一个视频文件."""

    number: str
    part: int
    """分成几个文件时是第几个; 只有一个为 0."""
    path: str
    size: int = 0
    seconds: float | None = None
    fallbacks: tuple[SoundFile, ...] = ()
    """(fork, Q611) 同一分集的其他视频, 大的在前: 这一份不在时换它们."""


class SoundRepoMixin(RepositoryMixinBase):
    async def sound_signature(self) -> str:
        """影片、视频与合集判定的变化标识."""
        parts = (
            select(func.count(), func.max(col(Metadata.id))),
            select(func.count(), func.max(col(MediaFile.updated_at))),
            select(func.count(), func.max(col(MovieCompilation.judged_at))),
            select(func.count(), func.max(col(CompilationEdit.created_at))),
        )
        async with self._session() as session:
            return " ".join([f"{count}:{last}" for part in parts for count, last in (await session.exec(part)).all()])

    async def film_sound_files(self, metadata_ids: Sequence[int] | None = None) -> dict[int, list[SoundFile]]:
        """影片在片库里的视频, 每个分集只取最大的一份. ``metadata_ids`` 为空取全部. 撞号的影片不取."""
        statement = (
            select(Metadata.number, MediaFile)
            .join(MediaFile, col(MediaFile.metadata_id) == col(Metadata.id))
            .where(col(Metadata.variant) == "")
        )
        batches = (
            [statement]
            if metadata_ids is None
            else [statement.where(col(Metadata.id).in_(chunk)) for chunk in chunks(sorted(set(metadata_ids)))]
        )
        rows: list[tuple[str, MediaFile]] = []
        async with self._session() as session:
            for batch in batches:
                rows += (await session.exec(batch)).all()
        return await asyncio.to_thread(_largest, rows)

    async def transcoded_sound_files(self) -> list[SoundFile]:
        """转好的、还在输出文件夹里的, 新的在前."""
        statement = (
            select(TranscodeJob)
            .where(
                TranscodeJob.status == TranscodeStatus.DONE,
                col(TranscodeJob.output).is_not(None),
                col(TranscodeJob.number).is_not(None),
                TranscodeJob.variant == "",
            )
            .order_by(col(TranscodeJob.id).desc())
        )
        async with self._session() as session:
            return [
                SoundFile(job.number, job.cd or 0, job.output, job.output_size or 0)
                for job in (await session.exec(statement)).all()
                if job.number is not None and job.output is not None
            ]


def file_seconds_of(found: Mapping[int, Sequence[SoundFile]]) -> dict[int, float]:
    """(fork) ``film_sound_files`` 的结果 -> 每部的实测时长; 任一分集没测到的不在结果里."""
    return {
        metadata_id: sum(part.seconds or 0 for part in parts)
        for metadata_id, parts in found.items()
        if parts and all(part.seconds for part in parts)
    }


def _largest(rows: Iterable[tuple[str, MediaFile]]) -> dict[int, list[SoundFile]]:
    """(同步, 全库约几秒)"""
    found_parts: dict[int, dict[int, list[SoundFile]]] = {}
    for number, media in rows:
        if media.metadata_id is None:
            continue
        found = SoundFile(number, parse_file_info(media.path).cd or 0, media.path, media.size or 0, media.duration)
        found_parts.setdefault(media.metadata_id, {}).setdefault(found.part, []).append(found)
    return {
        metadata_id: [_preferred(parts[part]) for part in sorted(parts)] for metadata_id, parts in found_parts.items()
    }


def _preferred(files: list[SoundFile]) -> SoundFile:
    first, *others = sorted(files, key=lambda f: -f.size)
    return replace(first, fallbacks=tuple(others))
