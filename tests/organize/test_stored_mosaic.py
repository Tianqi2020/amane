"""(fork) ``MediaFile.mosaic`` 存原始标记: 读的地方按条目类型换算, 类型改正后跟着恢复."""

from amane.db.models import MediaFile, Metadata
from amane.organize.multi_version import version_label
from amane.parsing import ContentType, Mosaic
from amane.playback.query import playback_query


def _media(ident: int, mosaic: Mosaic | None) -> MediaFile:
    return MediaFile(id=ident, library_id=1, path=f"/lib/{ident}.mp4", path_key=f"/lib/{ident}.mp4", mosaic=mosaic)


def test_playback_gives_the_effective_mark() -> None:
    files = [_media(1, Mosaic.UNCENSORED)]
    censored = Metadata(id=1, number="ABC-1", content_type=ContentType.CENSORED)
    western = Metadata(id=1, number="ABC-1", content_type=ContentType.WESTERN)
    assert playback_query(censored, files).files[0].mosaic is Mosaic.CRACKED
    assert playback_query(western, files).files[0].mosaic is Mosaic.UNCENSORED
    assert files[0].mosaic is Mosaic.UNCENSORED


def test_version_label_compares_effective_marks() -> None:
    plain_word, cracked = _media(1, Mosaic.UNCENSORED), _media(2, Mosaic.CRACKED)
    assert version_label(plain_word, cracked, content_type=ContentType.CENSORED) == "版本2"
    assert version_label(plain_word, cracked, content_type=ContentType.WESTERN) == "无码"
