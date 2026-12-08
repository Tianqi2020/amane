"""重复影片的版本规则: 同条目 + 马赛克性质相同 + 分段相容 + 不是同一物理文件."""

import os
from pathlib import Path

import pytest

from amane.db.models import MediaFile
from amane.organize.duplicates import are_duplicates
from amane.parsing import ContentType, Mosaic, MosaicNature


def _mf(
    ident: int,
    name: str,
    *,
    metadata_id: int | None = 1,
    mosaic: Mosaic | None = None,
    has_external_subtitle: bool = False,
    definition: str | None = None,
    library_id: int = 1,
) -> MediaFile:
    return MediaFile(
        id=ident,
        path=f"/lib/{name}",
        library_id=library_id,
        metadata_id=metadata_id,
        mosaic=mosaic,
        has_external_subtitle=has_external_subtitle,
        definition=definition,
    )


@pytest.mark.parametrize(
    ("left", "right", "content_type", "expected"),
    [
        # 版本: 马赛克性质相同才算重复, 有码条目的无标记文件为有码.
        (_mf(1, "ABC-123.mp4"), _mf(2, "ABC-123 (1).mp4"), ContentType.CENSORED, True),
        (_mf(1, "ABC-123.mp4"), _mf(2, "ABC-123-U.mp4", mosaic=Mosaic.CRACKED), ContentType.CENSORED, False),
        (
            _mf(1, "ABC-123-U.mp4", mosaic=Mosaic.CRACKED),
            _mf(2, "ABC-123-LTX.mp4", mosaic=Mosaic.CRACKED),
            ContentType.CENSORED,
            True,
        ),
        (
            _mf(1, "ABC-123.mp4", mosaic=Mosaic.LEAKED),
            _mf(2, "ABC-123.mkv", mosaic=Mosaic.CRACKED),
            ContentType.CENSORED,
            False,
        ),
        (_mf(1, "ABC-123.mp4"), _mf(2, "ABC-123.mkv", mosaic=Mosaic.UNCENSORED), ContentType.CENSORED, False),
        # 无码条目: 无标记文件与带无码标记的文件性质都是无码.
        (_mf(1, "ABC-123.mp4"), _mf(2, "ABC-123.mkv", mosaic=Mosaic.UNCENSORED), ContentType.UNCENSORED, True),
        # 条目类型没有有码 / 无码之分时两侧都为空, 也算相同.
        (_mf(1, "ABC-123.mp4"), _mf(2, "ABC-123.mkv"), ContentType.WESTERN, True),
        # 分段: 相等或任一侧不分段算重复, CD1 与 CD2 不算.
        (_mf(1, "ABC-123-CD1.mp4"), _mf(2, "ABC-123-CD1.mkv"), ContentType.CENSORED, True),
        (_mf(1, "ABC-123-CD1.mp4"), _mf(2, "ABC-123.mp4"), ContentType.CENSORED, True),
        (_mf(1, "ABC-123.mp4"), _mf(2, "ABC-123-CD2.mp4"), ContentType.CENSORED, True),
        (_mf(1, "ABC-123-CD1.mp4"), _mf(2, "ABC-123-CD2.mp4"), ContentType.CENSORED, False),
        # 中文字幕与分辨率不区分版本.
        (
            _mf(1, "ABC-123.mp4", definition="1080p"),
            _mf(2, "ABC-123-C.mp4", has_external_subtitle=True, definition="4k"),
            ContentType.CENSORED,
            True,
        ),
        # 条目: 不同条目、未绑定条目、同一个文件行都不算.
        (_mf(1, "ABC-123.mp4"), _mf(2, "ABC-123.mkv", metadata_id=2), ContentType.CENSORED, False),
        (_mf(1, "ABC-123.mp4", metadata_id=None), _mf(2, "ABC-123.mkv", metadata_id=None), None, False),
        (_mf(1, "ABC-123.mp4"), _mf(1, "ABC-123.mp4"), ContentType.CENSORED, False),
    ],
    ids=lambda v: v.id if isinstance(v, MediaFile) else None,
)
def test_version_rules(left: MediaFile, right: MediaFile, content_type: ContentType | None, expected: bool) -> None:
    assert are_duplicates(left, right, content_type) is expected
    assert are_duplicates(right, left, content_type) is expected


def test_same_physical_file_is_not_duplicate(tmp_path: Path) -> None:
    original = tmp_path / "ABC-123.mp4"
    original.write_bytes(b"v")
    link = tmp_path / "ABC-123 copy.mp4"
    os.link(original, link)
    other = tmp_path / "ABC-123 other.mp4"
    other.write_bytes(b"v")
    mf = lambda ident, path: MediaFile(id=ident, path=str(path), library_id=1, metadata_id=1)  # noqa: E731
    assert not are_duplicates(mf(1, original), mf(2, link), ContentType.CENSORED)
    assert are_duplicates(mf(1, original), mf(3, other), ContentType.CENSORED)


_LEAKED_LIBRARY = {1: MosaicNature.LEAKED, 2: MosaicNature.LEAKED}


@pytest.mark.parametrize(
    ("left", "right", "library_versions", "expected"),
    [
        # 库设置兜底: 两个文件都没有标记, 所在库同为流出版, 与自动识别的库里的有码文件不是同一版本.
        (_mf(1, "ABC-123.mp4", library_id=1), _mf(2, "ABC-123.mp4", library_id=2), _LEAKED_LIBRARY, True),
        (
            _mf(1, "ABC-123.mp4", library_id=1),
            _mf(2, "ABC-123.mp4", library_id=2),
            {1: MosaicNature.LEAKED, 2: None},
            False,
        ),
        # 两库设置不同不算重复.
        (
            _mf(1, "ABC-123.mp4", library_id=1),
            _mf(2, "ABC-123.mp4", library_id=2),
            {1: MosaicNature.LEAKED, 2: MosaicNature.UNCENSORED},
            False,
        ),
        # 文件自己的标记优先于库设置.
        (
            _mf(1, "ABC-123-U.mp4", mosaic=Mosaic.CRACKED, library_id=1),
            _mf(2, "ABC-123.mp4", library_id=2),
            _LEAKED_LIBRARY,
            False,
        ),
        (
            _mf(1, "ABC-123-U.mp4", mosaic=Mosaic.CRACKED, library_id=1),
            _mf(2, "ABC-123-U.mp4", mosaic=Mosaic.CRACKED, library_id=2),
            _LEAKED_LIBRARY,
            True,
        ),
        # 库设置也盖过条目类型: 无码条目里设成有码的库, 与无标记的无码库文件不同版本.
        (
            _mf(1, "ABC-123.mp4", library_id=1),
            _mf(2, "ABC-123.mp4", library_id=2),
            {1: MosaicNature.CENSORED, 2: None},
            False,
        ),
        # 不在表里的库按自动识别.
        (_mf(1, "ABC-123.mp4", library_id=1), _mf(2, "ABC-123.mp4", library_id=9), {1: None}, True),
    ],
)
def test_library_version_rules(
    left: MediaFile, right: MediaFile, library_versions: dict[int, MosaicNature | None], expected: bool
) -> None:
    assert are_duplicates(left, right, ContentType.UNCENSORED, library_versions) is expected
    assert are_duplicates(right, left, ContentType.UNCENSORED, library_versions) is expected
