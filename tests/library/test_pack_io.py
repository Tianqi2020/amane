"""(fork) 写包与解包的同步核心: 临时名、核对、改正式名、撤掉、``SHA1SUMS``."""

from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path

import pytest

from amane.library import pack_io
from amane.library.pack_io import (
    SUMS_NAME,
    PackDraft,
    PackMember,
    RarSum,
    content_entries,
    draft_pack,
    drop_drafts,
    extract_pack,
    parse_sums,
    place_drafts,
    render_sums,
    verify_entries,
    write_draft,
)
from amane.library.rar import RarCancelled, RarEntry, RarError, RarTool

VIDEO = b"v" * 5000


class _World:
    def __init__(self, tmp: Path, rar: str) -> None:
        self.tmp = tmp
        self.src = tmp / "src"
        self.src.mkdir()
        self.root = tmp / "upload"
        self.root.mkdir()
        self.tool = RarTool(rar)
        self.cancel = threading.Event()
        self.video = self.src / "ABC-123.mp4"
        self.video.write_bytes(VIDEO)

    def draft(self, name: str = "ABC-123", members: tuple[PackMember, ...] | None = None) -> PackDraft:
        entries = members or (("ABC-123.mp4", self.video), ("note.txt", b"hi"))
        return draft_pack(self.root / "lib" / "x" / f"{name}.rar", entries, root=self.root)

    def write(self, draft: PackDraft) -> None:
        write_draft(draft, self.tool, cancel=self.cancel, log=lambda _: None)

    def leftovers(self) -> list[Path]:
        return list(self.root.iterdir())


@pytest.fixture
def world(tmp_path: Path, fake_rar: str) -> _World:
    return _World(tmp_path, fake_rar)


def _content(archive: Path) -> dict[str, bytes]:
    return {k: bytes.fromhex(v) for k, v in json.loads(archive.read_text(encoding="utf-8"))["files"].items()}


def test_pack_has_a_sums_file_and_sources_are_read_once(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    reads: list[Path] = []
    original = pack_io._digest  # pyright: ignore[reportPrivateUsage]

    def counting(source: Path, *args: object, **kwargs: object) -> RarSum:
        reads.append(source)
        return original(source, *args, **kwargs)  # pyright: ignore[reportArgumentType]

    monkeypatch.setattr(pack_io, "_digest", counting)
    renamed = world.src / "cover-original.jpg"
    renamed.write_bytes(b"jpg")
    draft = world.draft(members=(("ABC-123.mp4", world.video), ("cover.jpg", renamed), ("note.txt", b"hi")))

    world.write(draft)

    assert draft.partial.is_file() and not draft.path.exists()
    assert draft.partial.name.startswith(".ABC-123.") and draft.partial.name.endswith(".partial.rar")
    place_drafts([draft])
    packed = _content(draft.path)
    assert packed[SUMS_NAME].decode() == "".join(
        f"{hashlib.sha1(data).hexdigest().upper()} {len(data)} {name}\n"
        for name, data in (("ABC-123.mp4", VIDEO), ("cover.jpg", b"jpg"), ("note.txt", b"hi"))
    )
    assert {n: d for n, d in packed.items() if n != SUMS_NAME} == {
        "ABC-123.mp4": VIDEO,
        "cover.jpg": b"jpg",
        "note.txt": b"hi",
    }
    assert reads == [world.video, renamed]
    assert world.video.read_bytes() == VIDEO
    listed = content_entries(world.tool, draft.path, cancel=world.cancel)
    assert sorted(entry.name for entry in listed) == ["ABC-123.mp4", "cover.jpg", "note.txt"]


def test_tree_keeps_folders_and_is_left_as_it_was(world: _World) -> None:
    cover = world.src / "图" / "note.txt"
    cover.parent.mkdir()
    cover.write_bytes(b"jpg")
    members: tuple[PackMember, ...] = (("ABC-123.mp4", world.video), ("图/note.txt", cover), ("note.txt", b"hi"))
    draft = draft_pack(world.root / "a.rar", members, root=world.root, tree=world.src)
    world.write(draft)
    place_drafts([draft])
    packed = _content(draft.path)
    assert packed.pop(SUMS_NAME).decode().splitlines()[1].endswith(" 3 图/note.txt")
    assert packed == {"ABC-123.mp4": VIDEO, "图/note.txt": b"jpg", "note.txt": b"hi"}
    assert {path.name for path in world.src.iterdir()} == {"ABC-123.mp4", "图"}

    out = world.tmp / "out"
    out.mkdir()
    extract_pack(draft.path, out, world.tool, require_sums=True)
    assert (out / "图" / "note.txt").read_bytes() == b"jpg"
    assert {path.name for path in out.iterdir()} == {"ABC-123.mp4", "图", "note.txt"}


@pytest.mark.parametrize(
    "name", ["../a.mp4", "/a.mp4", "sub//a.mp4", "sub/./a.mp4", "sub\\a.mp4", "sub/a\nb", "SHA1SUMS"]
)
def test_tree_refuses_names_outside_it(world: _World, name: str) -> None:
    with pytest.raises(RarError):
        draft_pack(world.root / "a.rar", ((name, b"x"),), tree=world.src)


def test_tree_wants_sources_in_place_and_never_overwrites(world: _World) -> None:
    with pytest.raises(RarError, match="不在包内路径"):
        draft_pack(world.root / "a.rar", (("图/ABC-123.mp4", world.video),), tree=world.src)
    (world.src / SUMS_NAME).write_bytes(b"mine")
    draft = draft_pack(world.root / "a.rar", (("ABC-123.mp4", world.video),), tree=world.src)
    with pytest.raises(RarError, match="已有"):
        world.write(draft)
    assert (world.src / SUMS_NAME).read_bytes() == b"mine" and world.leftovers() == []


@pytest.mark.parametrize(
    "name",
    [
        "sub/a.mp4",
        "sub\\a.mp4",
        "",
        "SHA1SUMS",
        "sha1sums",
        "a\nb",
        "a\rb",
        "a\x85b",
        "a\u2028b",
        "a\u2029b",
        "NOTE.TXT",
    ],
)
def test_member_names_that_cannot_be_checked_are_refused(world: _World, name: str) -> None:
    with pytest.raises(RarError):
        world.draft(members=(("note.txt", b"1"), (name, b"2")))


def test_an_existing_file_is_never_touched(world: _World) -> None:
    first, second = world.draft("A1"), world.draft("A2")
    for draft in (first, second):
        world.write(draft)
    second.path.write_bytes(b"someone else's archive")

    with pytest.raises(OSError):
        place_drafts([first, second])

    assert second.path.read_bytes() == b"someone else's archive"
    assert [p.name for p in second.path.parent.iterdir()] == ["A2.rar"]
    with pytest.raises(FileExistsError):
        world.draft("A2")


def test_dropping_removes_placed_packs_and_new_folders_only(world: _World) -> None:
    drafts = [world.draft("A1"), world.draft("A2")]
    for draft in drafts:
        world.write(draft)
    place_drafts(drafts)
    assert all(draft.path.is_file() for draft in drafts)

    assert drop_drafts(drafts) == []

    assert world.leftovers() == [] and world.root.is_dir()


@pytest.mark.parametrize(
    ("mode", "message"),
    [
        ("pack_fails", "退出码 5"),
        ("test_fails", "退出码 3"),
        ("list_wrong_size", "字节数"),
        ("list_extra", "内容与原文件不符"),
        ("list_missing", "内容与原文件不符"),
        ("list_garbage", "没有条目"),
        ("mutate_source", "字节数|被改动"),
    ],
)
def test_failure_leaves_no_partial_file(
    world: _World, monkeypatch: pytest.MonkeyPatch, mode: str, message: str
) -> None:
    draft = world.draft()
    monkeypatch.setenv("FAKE_RAR_MODE", mode)

    with pytest.raises(RarError, match=message):
        world.write(draft)

    assert not draft.partial.exists() and not draft.path.exists()
    drop_drafts([draft])
    assert world.leftovers() == []


def test_cancel_stops_rar(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    draft = world.draft()
    monkeypatch.setenv("FAKE_RAR_MODE", "slow")
    threading.Timer(0.8, world.cancel.set).start()

    with pytest.raises(RarCancelled):
        world.write(draft)

    assert not draft.partial.exists()


def test_cancel_stops_hashing(world: _World) -> None:
    world.cancel.set()

    with pytest.raises(RarCancelled, match="SHA-1"):
        world.write(world.draft())


@pytest.mark.parametrize(
    ("listed", "message"),
    [
        ([("a", 1), ("b", 8)], None),
        ([("b", 8), ("a", 1)], None),
        ([("a", 2), ("b", 8)], "字节数"),
        ([("a", 1)], "内容与原文件不符"),
        ([("a", 1), ("b", 8), ("c", 1)], "内容与原文件不符"),
        ([("a", 1), ("a", 1), ("b", 8)], "重复"),
        ([], "内容与原文件不符"),
    ],
)
def test_verify_entries(listed: list[tuple[str, int]], message: str | None) -> None:
    entries = [RarEntry(name, size) for name, size in listed]
    if message is None:
        verify_entries({"a": 1, "b": 8}, entries)
    else:
        with pytest.raises(RarError, match=message):
            verify_entries({"a": 1, "b": 8}, entries)


def test_sums_round_trip_and_garbage() -> None:
    sums = {"带 空格 的.mp4": RarSum("A" * 40, 12), "b.srt": RarSum("B" * 40, 0)}
    assert parse_sums(render_sums(sums.items())) == sums
    line = f"{'A' * 40} 1 a\n".encode()
    for bad in (b"\xff", b"abc 1 a\n", b"A" * 40 + b" x a\n", line + line, b"A" * 40 + b" 1\n"):
        with pytest.raises(RarError, match=SUMS_NAME):
            parse_sums(bad)


def _tampered(world: _World, change: dict[str, bytes | None]) -> Path:
    """替身包内容可改: 模拟内容坏了、但 rar 自己的校验没发现."""
    draft = world.draft()
    world.write(draft)
    place_drafts([draft])
    data = json.loads(draft.path.read_text(encoding="utf-8"))
    for name, body in change.items():
        if body is None:
            del data["files"][name]
        else:
            data["files"][name] = body.hex()
    draft.path.write_text(json.dumps(data), encoding="utf-8")
    return draft.path


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({}, None),
        ({SUMS_NAME: None}, "没有 SHA1SUMS"),
        ({"ABC-123.mp4": b"w" * 5000}, "SHA-1"),
        ({"ABC-123.mp4": b"v"}, "字节数"),
        ({"note.txt": None}, "不符"),
        ({"extra.bin": b"x"}, "不符"),
        ({SUMS_NAME: b"garbage"}, "看不懂"),
        ({"note.txt": None, "note.txt/inner.bin": b"hi"}, "不符"),
        ({"dir/inner.bin": b"x"}, "不符"),
    ],
)
def test_extracting_checks_against_the_sums_file(
    world: _World, change: dict[str, bytes | None], message: str | None
) -> None:
    archive = _tampered(world, change)
    out = world.tmp / "out"
    out.mkdir()

    if message is not None:
        with pytest.raises(RarError, match=message):
            extract_pack(archive, out, world.tool, require_sums=True)
        return
    extract_pack(archive, out, world.tool, require_sums=True)

    assert sorted(p.name for p in out.iterdir()) == ["ABC-123.mp4", "note.txt"]


@pytest.mark.parametrize("change", [{}, {"ABC-123.mp4": b"other", "dir/inner.bin": b"x"}])
def test_old_packs_without_a_sums_file_are_extracted_as_before(world: _World, change: dict[str, bytes | None]) -> None:
    archive = _tampered(world, {SUMS_NAME: None, **change})
    out = world.tmp / "out"
    out.mkdir()

    extract_pack(archive, out, world.tool, require_sums=False)

    assert (out / "ABC-123.mp4").is_file() and not (out / SUMS_NAME).exists()


def test_members_that_differ_only_in_unicode_form_are_not_merged(world: _World) -> None:
    """两个文件名只差 NFC / NFD 写法: 归一后是同一个名字, 不能拿其中一个顶两个."""
    nfc_name, nfd_name = "\u304c.txt", "\u304b\u3099.txt"
    with pytest.raises(RarError):
        world.draft(members=((nfc_name, b"1"), (nfd_name, b"2")))
    sums = render_sums([("ABC-123.mp4", RarSum(hashlib.sha1(VIDEO).hexdigest().upper(), len(VIDEO)))])
    good = hashlib.sha1(b"right").hexdigest().upper()
    sums += f"{good} 5 {nfc_name}\n".encode()
    archive = _tampered(world, {SUMS_NAME: sums, "note.txt": None, nfd_name: b"wrong", nfc_name: b"right"})
    out = world.tmp / "out"
    out.mkdir()

    with pytest.raises(RarError, match="不符"):
        extract_pack(archive, out, world.tool, require_sums=True)


@pytest.mark.parametrize("name", ["ABC-123\u3000日本語.mp4", "\u3000ABC-123.mp4", "ABC-123\u00a0x.mp4"])
def test_full_width_and_no_break_spaces_in_names_survive(world: _World, name: str) -> None:
    source = world.src / name
    source.write_bytes(b"jp")
    draft = world.draft(members=((name, source), ("note.txt", b"hi")))
    world.write(draft)
    place_drafts([draft])
    out = world.tmp / "out"
    out.mkdir()

    extract_pack(draft.path, out, world.tool, require_sums=True)

    assert (out / name).read_bytes() == b"jp"
