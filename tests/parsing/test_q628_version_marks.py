"""Q628: 版本判定照 A-37 (D1256、D1265、D1268、D1275、D1279), 整理查重与 115 归档用同一套规则."""

from typing import cast

import pytest

from amane.cloud115.versions import Versions
from amane.config.manager import Cloud115Config
from amane.db.models import MediaFile
from amane.db.repository import Repository
from amane.handlers.file import record_nfo_version_as_mosaic
from amane.organize.duplicates import DuplicateVersion as V
from amane.organize.duplicates import FileVersion, are_duplicates, file_version
from amane.parsing import ContentType, Mosaic, file_phase_from_path, version_folders


def _version(path: str, *, mosaic: str | None = "parse") -> FileVersion:
    stored = file_phase_from_path(path)["mosaic"]
    if mosaic != "parse":
        stored = None if mosaic is None else Mosaic(mosaic)
    media = MediaFile(id=1, path=path, path_key=path, library_id=1, metadata_id=1, mosaic=stored)
    return file_version(media, ContentType.CENSORED, disk=False)


@pytest.mark.parametrize(
    "folder",
    ["破解", "AI破解", "破解版", "AI破解-L2DX版", "AI破解-L2DX-NAS版", "无码破解", "流出破解", "ABC-123 破解版"],
)
def test_q628_crack_folder_names_are_cracked(folder):
    """D1268: AI 归入破解; 只有文件夹名写着也算."""
    path = f"/lib/{folder}/ABC-123.mp4"
    assert file_phase_from_path(path)["mosaic"] == "cracked"
    assert _version(path, mosaic=None).version is V.CRACKED


@pytest.mark.parametrize("folder", ["流出物", "破解合集", "AI", "AI女优"])
def test_q628_other_folders_are_not_marks(folder):
    assert _version(f"/lib/{folder}/ABC-123.mp4").version is V.NORMAL


@pytest.mark.parametrize(
    "path",
    [
        "/lib/ABC-123-破解-流出.mp4",
        "/lib/ABC-123-无码流出破解.mp4",
        "/lib/流出/ABC-123-破解.mp4",
        "/lib/破解/ABC-123-流出.mp4",
        "/lib/流出破解/ABC-123.mp4",
        "/lib/破解/流出/ABC-123.mp4",
        "/lib/流出/破解/ABC-123.mp4",
    ],
)
def test_q628_cracked_and_leaked_is_cracked(path):
    """D1279: 破解和流出并存算破解."""
    assert _version(path).version is V.CRACKED
    assert _version(path, mosaic="leaked").version is V.CRACKED


@pytest.mark.parametrize(
    ("path", "version", "folder", "named"),
    [
        ("/lib/流出/ABC-123-U.mp4", V.CRACKED, V.LEAKED, V.CRACKED),
        ("/lib/破解/ABC-123-流出.mp4", V.CRACKED, V.CRACKED, V.LEAKED),
        ("/lib/无码/ABC-123-流出.mp4", V.LEAKED, None, None),
        ("/lib/正常/ABC-123-流出.mp4", V.LEAKED, None, None),
        ("/lib/无码流出/ABC-123-无码.mp4", V.UNCENSORED, V.UNCENSORED, None),
        ("/lib/无码流出/ABC-123-流出.mp4", V.UNCENSORED, V.UNCENSORED, V.LEAKED),
        ("/lib/流出/ABC-123-无码流出.mp4", V.LEAKED, V.LEAKED, V.UNCENSORED),
    ],
)
def test_q628_file_name_differing_from_folder_needs_confirmation(path, version, folder, named):
    """D1268: 以文件夹为主要参考, 文件名与文件夹不符要二次确认; 设置里没标过的文件夹名同样."""
    got = _version(path)
    assert (got.version, got.conflict, getattr(got, "folder", None)) == (version, named, folder)


def test_q628_folder_without_mark_follows_file_name():
    got = _version("/lib/收件/ABC-123-流出.mp4")
    assert (got.version, got.conflict) == (V.LEAKED, None)


def test_q628_configured_folder_both_is_cracked_and_listed():
    """D1256: 设置标过的文件夹; 文件名写着另一个时按 D1279 算破解并列出."""
    version_folders.register_version_folders([("/src/x", "leaked")])
    try:
        got = _version("/src/x/ABC-123-破解.mp4")
    finally:
        version_folders.register_version_folders([])
    assert (got.version, got.conflict, getattr(got, "folder", None)) == (V.CRACKED, V.CRACKED, V.LEAKED)


_VS = Versions.from_config(Cloud115Config.model_validate({"crack_models": [{"name": "L2DX"}]}))


@pytest.mark.parametrize(
    ("path", "name", "listed"),
    [
        ("/片/无码流出破解/ABC-001.mp4", "破解", False),
        ("/片/无码流出/破解/ABC-001.mp4", "破解", False),
        ("/片/破解版/无码流出/ABC-001.mp4", "破解", False),
        ("/片/x/ABC-001-破解-流出.mp4", "破解", False),
        ("/片/x/破解/ABC-001-流出.mp4", "破解", True),
        ("/片/无码流出/ABC-001-破解.mp4", "破解", True),
        ("/片/AI破解-L2DX版/ABC-001-流出.mp4", "AI破解-L2DX", True),
        ("/片/AI破解-L2DX版/无码流出/ABC-001.mp4", "AI破解-L2DX", False),
        ("/片/无码流出/ABC-001.mp4", "无码流出", False),
        ("/片/AI破解-L2DX版/ABC-001.mp4", "AI破解-L2DX", False),
    ],
)
def test_q628_cloud115(path, name, listed):
    """D1279、D1268: 115 归档同一口径; 不符的先放「待审核」."""
    got = _VS.resolve(path)
    assert got is not None
    assert (got.name, got.review, getattr(got, "conflict", None) is not None) == (name, listed, listed)


def test_q628_cloud115_picked_by_user_is_final():
    got = _VS.resolve("/片/无码流出/ABC-001-破解.mp4", "无码流出")
    assert got is not None
    assert (got.name, getattr(got, "conflict", None)) == ("无码流出", None)


@pytest.mark.parametrize(
    "folder",
    [
        "AI破解版",
        "AI版",
        "破解版-xxx",
        "破解版_高清",
        "AI破解版 2024",
        "AI破解版（L2DX）",
        "AI破解版-L2DX",
        "AI破解-L2DX",
    ],
)
def test_q628_decorated_crack_folder_is_not_a_duplicate_of_normal(folder):
    """A-37 (RC1 e2e): AI 归入破解, 带修饰的版本文件夹名同样认; 和库里的普通版不算同名重复."""
    cracked, normal = (
        MediaFile(id=ident, path=path, path_key=path, library_id=1, metadata_id=1, number="BBB-002", mosaic=mosaic)
        for ident, path, mosaic in (
            (1, f"/src/{folder}/BBB-002.mp4", file_phase_from_path(f"/src/{folder}/BBB-002.mp4")["mosaic"]),
            (2, "/dst/BBB-002/BBB-002.mp4", None),
        )
    )
    assert file_version(cracked, ContentType.CENSORED, disk=False).version is V.CRACKED
    assert not are_duplicates(cracked, normal, ContentType.CENSORED, disk=False)


@pytest.mark.parametrize(
    "path", ["/lib/无码流出/ABC-123.mp4", "/lib/[無碼流出]/ABC-123.mp4", "/lib/ABC-123-无码流出.mp4"]
)
def test_q628_uncensored_leak_is_uncensored_not_leaked(path):
    """D1265: 「无码流出」归无码, 不归流出; 有码番号上也一样."""
    assert _version(path).version is V.UNCENSORED


def _typed(path: str, content_type: ContentType) -> FileVersion:
    stored = file_phase_from_path(path)["mosaic"]
    media = MediaFile(id=1, path=path, path_key=path, library_id=1, metadata_id=1, mosaic=stored)
    return file_version(media, content_type, disk=False)


@pytest.mark.parametrize("path", ["/lib/HEYZO-1234-无码.mp4", "/lib/无码/HEYZO-1234.mp4", "/lib/HEYZO-1234.mp4"])
def test_q628_plain_uncensored_word_on_uncensored_number_is_normal(path):
    """无码番号上单写「无码」算普通版 (用户 12-27 16:07), 与没写的是同一版本."""
    got = _typed(path, ContentType.UNCENSORED)
    assert (got.version, got.conflict) == (V.NORMAL, None)


@pytest.mark.parametrize("path", ["/lib/HEYZO-1234-无码流出.mp4", "/lib/无码/HEYZO-1234-无码流出.mp4"])
def test_q628_uncensored_leak_stays_uncensored_on_uncensored_number(path):
    got = _typed(path, ContentType.UNCENSORED)
    assert (got.version, got.conflict) == (V.UNCENSORED, None)


def test_q628_cracked_and_leaked_on_uncensored_number_is_cracked():
    assert _typed("/lib/HEYZO-1234-破解-流出.mp4", ContentType.UNCENSORED).version is V.CRACKED


class _Repo:
    async def update_media_file(self, media_id: int, **values: object) -> None:
        pass


@pytest.mark.parametrize(
    ("path", "content_type", "stored"),
    [
        ("/lib/无码/ABC-123.mp4", ContentType.CENSORED, "cracked"),
        ("/lib/无码/ABC-123-无码.mp4", ContentType.CENSORED, "cracked"),
        ("/lib/无码流出/ABC-123.mp4", ContentType.CENSORED, "uncensored"),
        ("/lib/无码/HEYZO-1234.mp4", ContentType.UNCENSORED, "uncensored"),
    ],
)
@pytest.mark.asyncio
async def test_q628_recorded_mosaic_of_plain_uncensored_word(path, content_type, stored):
    """有码番号上单写「无码」记成已有的破解值; 无码流出与无码番号照记原值."""
    media = MediaFile(id=1, path=path, path_key=path, library_id=1, metadata_id=1, mosaic=None)
    extra = {}
    if "content_type" in record_nfo_version_as_mosaic.__code__.co_varnames:
        extra["content_type"] = content_type
    await record_nfo_version_as_mosaic(cast("Repository", _Repo()), media, None, **extra)
    assert media.mosaic == stored


def test_q628_cloud115_plain_uncensored_word_on_censored_number_is_cracked():
    got = _VS.resolve("/片/ABC-001-无码.mp4")
    assert got is not None
    assert (got.name, got.review) == ("破解", False)
