"""Assemble PlaybackQuery from repository rows."""

from __future__ import annotations

from ..db.models import MediaFile, Metadata
from ..parsing import effective_mosaic
from ..plugins.api import PlaybackMediaFile, PlaybackQuery


def playback_query(
    metadata: Metadata,
    files: list[MediaFile],
    *,
    selected_key: str | None = None,
    library_paths: dict[int, str] | None = None,
    file_roots: dict[int, str] | None = None,  # (fork)
) -> PlaybackQuery:
    if metadata.id is None:
        raise ValueError("metadata id is required")
    paths = library_paths or {}
    snapshots: list[PlaybackMediaFile] = []
    for item in files:
        if item.id is None:
            continue
        snapshots.append(
            PlaybackMediaFile(
                id=item.id,
                path=item.path,
                size=item.size,
                content_type=metadata.content_type,
                mosaic=effective_mosaic(item.mosaic, metadata.content_type),
                has_subtitle=item.has_subtitle,
                definition=item.definition,
                library_id=item.library_id,
                # (fork) 多文件夹的库: 优先取文件所在的那个文件夹.
                library_path=(file_roots or {}).get(item.id) or paths.get(item.library_id),
            )
        )
    return PlaybackQuery(
        metadata_id=metadata.id,
        number=metadata.number,
        title=metadata.title,
        actors=list(metadata.actors),
        studio=metadata.studio,
        publisher=metadata.publisher,
        release=metadata.release,
        runtime=metadata.runtime,
        tags=list(metadata.tags),
        series=metadata.series,
        plot=metadata.plot,
        directors=list(metadata.directors),
        source_urls=dict(metadata.source_urls),
        external_ids=dict(metadata.external_ids),
        files=tuple(snapshots),
        selected_key=selected_key,
    )
