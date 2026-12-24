"""浏览器测试用的合集识别结果. 由 ``scripts/e2e/seed.py`` 调用, 期望清单 (``manifest.json`` 的 ``compilations``) 与这里同源."""

from __future__ import annotations

from collections.abc import Mapping

from amane.compilation.kinds import CompilationKind, LinkBasis
from amane.compilation.models import Judgment, Link, summarize
from amane.db.repository import Repository

SELECTION = "XYZ-005"
"""精选: 三部原片都在库里, 前两部有声纹位置, 第三部是推断; 另有一部可能的."""
CLIPS = "XYZ-003"
"""短片合并: 两条短片都不在库里."""
SOURCES = ("ABC-006", "ABC-007", "ABC-008")
CANDIDATE = "ABC-002"
CLIP_NUMBERS = ("CLIP-101", "CLIP-102")

COMPILATIONS: dict[str, dict[str, object]] = {
    SELECTION: {"kind": "selection", "presence": "all", "level": "confirmed"},
    CLIPS: {"kind": "clips", "presence": "none", "level": "stated"},
}


async def add_compilations(repo: Repository, metadata_ids: Mapping[str, int]) -> None:
    def link(compilation: str, kind: CompilationKind, source: str, position: int, basis: LinkBasis) -> Link:
        return Link(
            compilation_number=compilation,
            compilation_id=metadata_ids[compilation],
            compilation_kind=kind,
            source_number=source,
            source_id=metadata_ids.get(source),
            title="" if source in metadata_ids else f"短片 {position}",
            position=position,
            bases=frozenset({basis}),
            candidate=source == CANDIDATE,
            spans=((position * 1800 - 1800, position * 1800, 600),) if basis is LinkBasis.SOUND else (),
        )

    bases = (LinkBasis.SOUND, LinkBasis.SOUND, LinkBasis.INFERRED, LinkBasis.INFERRED)
    selection = [
        link(SELECTION, CompilationKind.SELECTION, source, position, basis)
        for position, (source, basis) in enumerate(zip((*SOURCES, CANDIDATE), bases, strict=True), start=1)
    ]
    clips = [
        link(CLIPS, CompilationKind.CLIPS, source, position, LinkBasis.AVBASE)
        for position, source in enumerate(CLIP_NUMBERS, start=1)
    ]
    films = (
        summarize(metadata_ids[SELECTION], CompilationKind.SELECTION, selection),
        summarize(metadata_ids[CLIPS], CompilationKind.CLIPS, clips),
    )
    await repo.replace_compilations(Judgment(films, (*selection, *clips)))
