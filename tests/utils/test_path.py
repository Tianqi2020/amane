import os
import sys
from pathlib import Path

import pytest

from amane.utils.path import (
    existing_disk_path,
    is_descendant,
    is_name_surrogate,
    is_name_surrogate_dir,
    is_resolved_path,
    link_target,
    mapped_target,
    nfc_path,
    path_forms,
    path_is_under,
    resolved_path,
    stored_forms,
    strip_extended_prefix,
)
from tests.helpers import make_junction, requires_symlink


@pytest.mark.skipif(sys.platform == "win32", reason="此测试不适用于 Windows")
@pytest.mark.parametrize(
    "p, parent, expected",
    [
        # 基本场景
        ("/a/b/c", "/a/b", True),
        ("/a/b/c", "/a/b/./", True),
        ("/a/b", "/a/b", True),
        ("/a/b", "/a/b/", True),
        ("/a/b", "/a/b/.", True),
        ("/a/c", "/a/b", False),
        ("/a/b", "/a/b/c", False),
        ("/a/b/../c", "/a", True),
        ("/a/b/../c", "/a/c", True),
        ("/a/b/.", "/a/b", True),
        # 相对路径
        ("a/b/c", "a/b", True),
        ("a/b", "a/b", True),
        ("a/c", "a/b", False),
        ("a/c", "a/b/..", True),
        # Path 对象
        (Path("/a/b/c"), Path("/a/b"), True),
        (Path("a/b/c"), Path("a/b"), True),
        # 边界情况
        ("/a/barbar", "/a/bar", False),
        ("/a/bar", "/a/barbar", False),
        ("/", "/", True),
        ("/..", "/", True),
        ("/a", "/", True),
        # 混合类型
        (Path("/a/b/c"), "/a/b", True),
        ("/a/b/c", Path("/a/b"), True),
    ],
)
def test_is_descendant_posix(p, parent, expected):
    assert is_descendant(p, parent) == expected


@pytest.mark.skipif(sys.platform != "win32", reason="此测试仅适用于 Windows 路径")
@pytest.mark.parametrize(
    "p, parent, expected",
    [
        ("C:\\Users\\Test", "C:\\Users", True),
        ("C:\\Users\\Test", "C:\\", True),
        ("C:\\Users\\Test", "D:\\Users", False),
        ("C:\\Users\\Test\\", "C:\\Users", True),
        ("C:\\Users\\Test", "C:\\Users\\", True),
        ("C:/Users/Test", "C:/Users", True),
        (Path("C:/Users/Test"), Path("C:/Users"), True),
        (Path("C:/Users/Test"), "C:/Users", True),
        ("C:/Users/Test", Path("C:/Users"), True),
    ],
)
def test_is_descendant_windows(p, parent, expected):
    assert is_descendant(p, parent) == expected


def test_is_descendant_no_propagation_on_resolution_error(monkeypatch):
    """realpath 抛 OSError (虚拟卷不支持规范化查询等) 不传播, 按字面继续比较 (issue #8)."""
    base = Path("/vault") / "media"

    def fake_realpath(path, *, strict=False):
        raise OSError(1, "Incorrect function")

    monkeypatch.setattr(os.path, "realpath", fake_realpath)
    assert is_descendant(base / "movies", base) is True
    assert is_descendant(Path("/elsewhere") / "movies", base) is False


def test_is_descendant_mixed_forms_fail_closed(monkeypatch):
    """盘符路径与设备路径前缀形式混合时按字面拒绝 (fail-closed), 不给边界判断留模糊空间."""

    def fake_realpath(path, *, strict=False):
        return os.fspath(path)

    monkeypatch.setattr(os.path, "realpath", fake_realpath)
    assert is_descendant(r"\\?\C:\Users\Test", r"C:\Users") is False


@pytest.mark.skipif(sys.platform != "win32", reason="UNC 共享根仅 Windows")
@pytest.mark.parametrize(
    "p, parent, expected",
    [
        # realpath 把映射盘根 (如 S:\) 解析成不带结尾分隔符的共享根 \\server\share,
        # ntpath 视其为无根路径, 与子路径一起交给 commonpath 会抛 ValueError
        (r"\\nas\Emby\movies", r"\\nas\Emby", True),
        (r"\\nas\Emby\movies\a", r"\\nas\Emby", True),
        (r"\\nas\Emby", r"\\nas\Emby", True),
        (r"\\nas\Emby\movies", "\\\\nas\\Emby\\", True),
        (r"\\nas\Emby", r"\\nas\Emby\movies", False),
        (r"\\nas\Other\movies", r"\\nas\Emby", False),
        (r"\\nas\EmbyX\movies", r"\\nas\Emby", False),
        (r"C:\Emby\movies", r"\\nas\Emby", False),
    ],
)
def test_is_descendant_unc_share_root(monkeypatch, p, parent, expected):
    monkeypatch.setattr(os.path, "realpath", lambda path, *, strict=False: os.fspath(path))
    assert is_descendant(p, parent) is expected


# じ: NFC = U+3058; NFD = し + 组合用浊点.
_NFC_JI = "\u3058"
_NFD_JI = "\u3057\u3099"


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        (f"/a/{_NFC_JI}.mp4", f"/a/{_NFC_JI}.mp4"),
        (f"/a/{_NFD_JI}.mp4", f"/a/{_NFC_JI}.mp4"),
        (f"/a/{_NFD_JI}/{_NFC_JI}.mp4", f"/a/{_NFC_JI}/{_NFC_JI}.mp4"),
        ("/ascii/foo.mp4", "/ascii/foo.mp4"),
        ("", ""),
    ],
)
def test_nfc_path(raw: str, want: str) -> None:
    assert nfc_path(raw) == want
    assert nfc_path(raw) == nfc_path(nfc_path(raw))


@pytest.mark.parametrize(
    ("path", "root", "want"),
    [
        ("/lib/show/a.mp4", "/lib/show", True),
        ("/lib/show", "/lib/show", True),
        ("/lib/show/nested/a.mp4", "/lib/show", True),
        ("/lib/show2/a.mp4", "/lib/show", False),
        ("/lib/showcase/a.mp4", "/lib/show", False),
        ("/lib/a.mp4", "/lib/show", False),
        ("/lib/show", "/lib/show/nested", False),
        (f"/lib/{_NFD_JI}/a.mp4", f"/lib/{_NFC_JI}", True),
    ],
)
def test_path_is_under(path: str, root: str, want: bool) -> None:
    assert path_is_under(path, root) is want


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("/a/foo.mp4", ("/a/foo.mp4",)),
        (f"/a/{_NFC_JI}.mp4", (f"/a/{_NFC_JI}.mp4", f"/a/{_NFD_JI}.mp4")),
        (f"/a/{_NFD_JI}.mp4", (f"/a/{_NFD_JI}.mp4", f"/a/{_NFC_JI}.mp4")),
    ],
)
def test_path_forms(raw: str, want: tuple[str, ...]) -> None:
    assert tuple(p.as_posix() for p in path_forms(raw)) == want


def test_existing_disk_path_tries_nfd(tmp_path: Path) -> None:
    """磁盘为 NFD 时, 用 NFC 查询仍返回可打开的路径."""
    nfd = tmp_path / f"{_NFD_JI}.mp4"
    nfd.write_bytes(b"x")
    nfc = tmp_path / f"{_NFC_JI}.mp4"
    found = existing_disk_path(nfc)
    assert found is not None
    assert found.read_bytes() == b"x"
    assert existing_disk_path(tmp_path / "missing.mp4") is None


class TestResolvedPath:
    @requires_symlink
    def test_alias_resolves_to_target(self, tmp_path: Path) -> None:
        real = tmp_path / "real"
        real.mkdir()
        alias = tmp_path / "alias"
        alias.symlink_to(real, target_is_directory=True)

        assert resolved_path(alias) == real
        assert is_resolved_path(alias) is False
        assert is_resolved_path(real) is True

    def test_missing_path_folds_literal_segments(self, tmp_path: Path) -> None:
        """缺失路径仍做字面归一: ``..`` 被折叠, 不抛异常."""
        missing = tmp_path / "gone" / ".." / "gone"

        assert resolved_path(missing) == tmp_path / "gone"
        assert is_resolved_path(missing) is True

    def test_resolution_error_falls_back_to_literal(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """规范化查询失败 (断连网络盘 / 虚拟卷) 时按字面绝对路径回退, 不抛异常."""
        # 路径须是平台绝对路径: 回退用 ``abspath``, 而 Windows 的 ntpath 会给 ``/vault/...`` 补上当前盘符.
        literal = tmp_path / "vault" / "media" / "gone"

        def fake_realpath(path, *, strict=False):
            raise OSError(1, "Incorrect function")

        monkeypatch.setattr(os.path, "realpath", fake_realpath)

        assert resolved_path(literal) == literal
        assert is_resolved_path(literal) is True


class TestNameSurrogate:
    def test_plain_directory_is_not_surrogate(self, tmp_path: Path) -> None:
        directory = tmp_path / "dir"
        directory.mkdir()

        assert is_name_surrogate(directory.lstat()) is False
        assert is_name_surrogate_dir(directory) is False

    @requires_symlink
    def test_symlinked_directory_is_not_surrogate(self, tmp_path: Path) -> None:
        """目录符号链接由 ``S_ISLNK`` 覆盖, 不走这一支."""
        real = tmp_path / "real"
        real.mkdir()
        link = tmp_path / "link"
        link.symlink_to(real, target_is_directory=True)

        assert is_name_surrogate_dir(link) is False

    def test_missing_path_is_not_surrogate(self, tmp_path: Path) -> None:
        assert is_name_surrogate_dir(tmp_path / "gone") is False

    @pytest.mark.skipif(sys.platform != "win32", reason="junction 是 Windows 专有")
    def test_junction_is_surrogate(self, tmp_path: Path) -> None:
        real = tmp_path / "real"
        real.mkdir()
        link = tmp_path / "junction"
        make_junction(link, real)

        assert is_name_surrogate(link.lstat()) is True
        assert is_name_surrogate_dir(link) is True


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (r"\\?\C:\a\b", r"C:\a\b"),
        (r"\\?\UNC\host\share\f", r"\\host\share\f"),
        (r"\\?\Volume{1234}\f", r"\\?\Volume{1234}\f"),
        (r"C:\a\b", r"C:\a\b"),
        ("/usr/lib", "/usr/lib"),
        ("rel/target", "rel/target"),
    ],
)
def test_strip_extended_prefix(text: str, expected: str) -> None:
    assert strip_extended_prefix(text) == expected


@pytest.mark.skipif(sys.platform != "win32", reason="junction 是 Windows 专有")
def test_link_target_of_junction_has_no_extended_prefix(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "jn"
    make_junction(link, real)

    assert link_target(link) == real


@requires_symlink
def test_link_target_of_symlink_equals_given_target(tmp_path: Path) -> None:
    real = tmp_path / "real.bin"
    real.write_bytes(b"x")
    link = tmp_path / "link.bin"
    link.symlink_to(real)

    assert link_target(link) == real


@pytest.mark.skipif(sys.platform != "win32", reason="映射盘只在 Windows 上有")
def test_stored_forms_add_the_share_of_a_mapped_drive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("amane.utils.path.mapped_target", lambda _: None)
    assert stored_forms("S:\\待弃置") == ("S:\\待弃置",)
    monkeypatch.setattr("amane.utils.path.mapped_target", lambda _: "\\\\server\\share\\")
    assert stored_forms("S:\\待弃置") == ("S:\\待弃置", "\\\\server\\share\\待弃置")


@pytest.mark.parametrize(
    ("connection", "remembered", "expected", "warned"),
    [
        pytest.param((0, "\\\\server\\share"), None, "\\\\server\\share", False, id="连着"),
        pytest.param((1201, "\\\\server\\share"), None, "\\\\server\\share", False, id="断开, 带回了目标"),
        pytest.param((1201, ""), "\\\\server\\share", "\\\\server\\share", False, id="断开, 查记住的映射"),
        pytest.param((2250, ""), None, None, False, id="本地盘"),
        pytest.param((1201, ""), None, None, True, id="认不出"),
    ],
)
def test_mapped_target_knows_a_disconnected_drive(
    monkeypatch: pytest.MonkeyPatch,
    connection: tuple[int, str],
    remembered: str | None,
    expected: str | None,
    warned: bool,
) -> None:
    logged: list[str] = []
    monkeypatch.setattr("amane.utils.path._connection", lambda _: connection)
    monkeypatch.setattr("amane.utils.path._remembered_target", lambda _: remembered)
    monkeypatch.setattr("amane.utils.path.logger.warning", lambda event, **_: logged.append(event))
    monkeypatch.setattr("amane.utils.path._WARNED_DRIVES", set())
    assert mapped_target("S:") == expected
    assert bool(logged) is warned


def test_mapped_target_warns_once_per_drive_and_code(monkeypatch: pytest.MonkeyPatch) -> None:
    codes = {"S:": 1222, "T:": 1222}
    logged: list[tuple[str, int]] = []
    monkeypatch.setattr("amane.utils.path._connection", lambda letter: (codes[letter.upper()], ""))
    monkeypatch.setattr("amane.utils.path._remembered_target", lambda _: None)
    monkeypatch.setattr("amane.utils.path.logger.warning", lambda _, **kw: logged.append((kw["drive"], kw["code"])))
    monkeypatch.setattr("amane.utils.path._WARNED_DRIVES", set())
    for letter in ("S:", "S:", "s:", "T:"):
        mapped_target(letter)
    codes["S:"] = 53
    mapped_target("S:")
    assert logged == [("S:", 1222), ("T:", 1222), ("S:", 53)]
