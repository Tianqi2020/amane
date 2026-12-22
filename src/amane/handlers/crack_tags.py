"""(fork) AI 破解片的标签: 文件由登记过的模型 (``cloud115.crack_models``) 破解时, 影片加「AI破解」与模型名两个标签, 随标签写进 NFO.

- 依据是文件名与所在文件夹名. 整理会按模板改名, 名字里的模型随之丢掉, 所以认出时把文件记成破解 (``MediaFile.mosaic``);
  以后重刮时文件仍是破解、影片原有模型标签的, 照旧保留.
- 看得出是破解、看不出模型的不加标签, 只有原来的「破解」标记.
- 模型名是用户自己加的, 不在类别表里: 登记成固定类别, 类别收敛 (``handlers/genre_canon.py``) 才不翻译它、不送待审.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from ..cloud115.versions import AI_CRACKED, Versions
from ..enums import GenreMappingAction, GenreMappingOrigin
from ..parsing import Mosaic
from ..parsing.genre_canon import genre_key

if TYPE_CHECKING:
    from collections.abc import Collection

    from ..aggregate.models import AggregatedMetadata
    from ..config.manager import Cloud115Config
    from ..db.models import MediaFile, Metadata
    from ..db.repository import Repository


def crack_model_of(path: Path, versions: Versions) -> str | None:
    return versions.crack_model((path.stem, *(parent.name for parent in path.parents)))


async def apply_crack_tags(
    repo: Repository,
    metadata: AggregatedMetadata,
    prior: Metadata | None,
    file: MediaFile | None,
    cfg: Cloud115Config,
    *,
    write: bool = True,
) -> list[str]:
    """给 ``metadata`` 补上破解标签, 返回补的. 依据是影片已有的全部文件与这次的 ``file``; ``write`` 为假时不写库."""
    names = [model.name for model in cfg.crack_models]
    if not names:
        return []
    versions = Versions.from_config(cfg)
    kept: Collection[str] = prior.tags if prior is not None else ()
    files: dict[int | None, MediaFile] = {}
    if prior is not None and prior.id is not None:
        files = {f.id: f for f in await repo.list_media_files(metadata_ids=[prior.id], limit=None)}
    if file is not None:
        files[file.id] = file
    found: set[str] = set()
    for media in files.values():
        model = crack_model_of(Path(media.path), versions)
        if model is not None:
            found.add(model)
            if write and media.id is not None and media.mosaic is not Mosaic.CRACKED:
                await repo.update_media_file(media.id, mosaic=Mosaic.CRACKED)
        elif media.mosaic is Mosaic.CRACKED:
            found.update(name for name in names if name in kept)
    if not found:
        return []
    if write:
        known = await repo.get_genre_mappings([genre_key(name) for name in found])
        for name in sorted(name for name in found if genre_key(name) not in known):
            await repo.set_genre_mapping(
                name,
                GenreMappingAction.KEEP,
                GenreMappingOrigin.RULE,
                keep_name=name,
                reason="AI 破解模型 (设置里登记的)",
            )
    added = [tag for tag in (AI_CRACKED, *(name for name in names if name in found)) if tag not in metadata.tags]
    metadata.tags = [*metadata.tags, *added]
    return added
