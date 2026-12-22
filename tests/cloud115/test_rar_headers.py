"""只凭头部读 rar 清单. ``rar_samples.json`` 是 rarfile (ISC, Copyright (c) 2005-2024 Marko Kreen) 测试样本中被读到的头部字节,

其余位置未保存: 读到没有保存的位置即为测试失败, 由此同时核对「不读文件数据」.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from amane.cloud115 import rar_headers
from amane.cloud115.rar_headers import RarHeaderError, RarListing, read_rar

SAMPLES = json.loads((Path(__file__).parent / "rar_samples.json").read_text(encoding="utf-8"))
pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _sample(name: str, monkeypatch: pytest.MonkeyPatch) -> RarListing:
    monkeypatch.setattr(rar_headers, "_WINDOW", 1)
    pieces = {int(start): bytes.fromhex(data) for start, data in SAMPLES[name]["pieces"].items()}

    async def read(offset: int, length: int) -> bytes:
        for start, data in pieces.items():
            if start <= offset and offset + length <= start + len(data):
                return data[offset - start : offset - start + length]
        raise AssertionError(f"读了文件数据: {offset}+{length}")

    return await read_rar(read, SAMPLES[name]["size"])


@pytest.mark.parametrize(
    ("name", "version", "names_encrypted", "files"),
    [
        ("rar5-psw", 5, False, [("stest1.txt", 2048), ("stest2.txt", 2048)]),
        ("rar5-hpsw", 5, True, []),
        ("rar3-comment-psw", 4, False, [("file1.txt", 0), ("file2.txt", 0)]),
        ("rar3-comment-hpsw", 4, True, []),
    ],
)
async def test_encrypted_archives(
    monkeypatch: pytest.MonkeyPatch, name: str, version: int, names_encrypted: bool, files: list[tuple[str, int]]
) -> None:
    listing = await _sample(name, monkeypatch)
    assert listing.encrypted
    assert (listing.version, listing.names_encrypted) == (version, names_encrypted)
    assert [(item.name, item.size) for item in listing.items] == files


@pytest.mark.parametrize("name", ["rar5-subdirs", "rar3-subdirs"])
async def test_folders_and_unicode_names(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    listing = await _sample(name, monkeypatch)
    assert not listing.encrypted and not listing.is_volume
    files = {item.name: item.size for item in listing.items if not item.is_dir}
    assert files == {
        "sub/dir1/file1.txt": 6,
        "sub/dir2/file2.txt": 6,
        "sub/with space/long fn.txt": 8,
        "sub/üȵĩöḋè/file.txt": 5,
    }
    assert {item.name.rstrip("/") for item in listing.items if item.is_dir} >= {"sub", "sub/dir1"}


@pytest.mark.parametrize("name", ["unicode", "unicode2"])
async def test_rar4_packed_unicode_names(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    listing = await _sample(name, monkeypatch)
    assert {item.name for item in listing.items} == {"уииоотивл.txt", "𝐀𝐁𝐁𝐂.txt"}


@pytest.mark.parametrize(
    ("name", "first", "more", "files"),
    [
        ("rar5-vols.part1", True, True, [("vols/bigfile.txt", False, True)]),
        ("rar5-vols.part2", False, True, [("vols/bigfile.txt", True, True)]),
        ("rar5-vols.part3", False, False, [("vols/bigfile.txt", True, False), ("vols/smallfile.txt", False, False)]),
        ("rar3-vols.part1", True, True, [("vols/bigfile.txt", False, True)]),
        ("rar3-vols.part3", False, False, [("vols/bigfile.txt", True, False), ("vols/smallfile.txt", False, False)]),
        ("rar3-old", True, True, [("vols/bigfile.txt", False, True)]),
        ("rar3-old.r01", False, False, [("vols/bigfile.txt", True, False), ("vols/smallfile.txt", False, False)]),
    ],
)
async def test_volumes(
    monkeypatch: pytest.MonkeyPatch, name: str, first: bool, more: bool, files: list[tuple[str, bool, bool]]
) -> None:
    listing = await _sample(name, monkeypatch)
    assert (listing.is_volume, listing.first_volume, listing.more_volumes) == (True, first, more)
    found = [(item.name, item.from_previous, item.to_next) for item in listing.items if not item.is_dir]
    assert found == files


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (b"", "不是 rar"),
        (b"PK\x03\x04" + bytes(40), "不是 rar"),
        (b"Rar!\x1a\x07\x01\x00" + bytes(4) + b"\x00\x00\x00", "损坏"),
        (b"Rar!\x1a\x07\x01\x00" + bytes(4) + b"\x30\x01\x00", "不完整"),
        (b"Rar!\x1a\x07\x01\x00" + bytes(4) + b"\xff\xff\xff\xff", "不完整"),
        (b"Rar!\x1a\x07\x00" + b"\x00\x00\x73\x00\x00\x03\x00", "损坏"),
        (b"Rar!\x1a\x07\x00" + b"\x00\x00\x74\x00\x00\x08\x00\x00", "不完整"),
    ],
    ids=["empty", "zip", "rar5-zero", "rar5-cut", "rar5-bad-length", "rar4-short", "rar4-cut"],
)
async def test_broken_input(content: bytes, message: str) -> None:
    async def read(offset: int, length: int) -> bytes:
        return content[offset : offset + length]

    with pytest.raises(RarHeaderError, match=message):
        await read_rar(read, len(content))


async def test_neighbouring_headers_share_one_request() -> None:
    sample = SAMPLES["rar3-comment-hpsw"]
    head = bytes.fromhex(sample["pieces"]["0"])
    calls: list[tuple[int, int]] = []

    async def read(offset: int, length: int) -> bytes:
        calls.append((offset, length))
        return (head + bytes(sample["size"] - len(head)))[offset : offset + length]

    assert (await read_rar(read, sample["size"])).names_encrypted
    assert calls == [(0, sample["size"])]
