"""不下载整个压缩包就读出 rar 的文件清单: 只读每个块的头, 按块长跳过数据. 支持 RAR 4 与 RAR 5 格式.

用来在下载之前判断压缩包是否加密、是不是分卷、里面有哪些文件. 解压与校验由 rar 程序完成, 不在这里.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

_MARK_4 = b"Rar!\x1a\x07\x00"
_MARK_5 = b"Rar!\x1a\x07\x01\x00"
_WINDOW = 16 * 1024
_MAX_HEADER = 2 * 1024 * 1024
_MAX_BLOCKS = 5000


class RarHeaderError(ValueError):
    """不是 rar, 或者头部损坏、不完整."""


@dataclass(frozen=True, slots=True)
class RarItem:
    name: str
    """包内路径, 用 ``/`` 分隔."""
    size: int
    is_dir: bool = False
    encrypted: bool = False
    from_previous: bool = False
    """从上一个分卷接过来的."""
    to_next: bool = False
    """没放完, 接着在下一个分卷."""


@dataclass(slots=True)
class RarListing:
    version: int
    names_encrypted: bool = False
    """连文件名都加密, 没有密码时列不出内容 (``items`` 为空)."""
    is_volume: bool = False
    first_volume: bool = True
    more_volumes: bool = False
    items: list[RarItem] = field(default_factory=list)

    @property
    def encrypted(self) -> bool:
        return self.names_encrypted or any(item.encrypted for item in self.items)


class _Reader:
    """按位置读取, 一次多取一些, 相邻的几个头只请求一次."""

    def __init__(self, read: Callable[[int, int], Awaitable[bytes]], size: int) -> None:
        self._read = read
        self.size = size
        self._start = 0
        self._data = b""

    async def at(self, offset: int, length: int) -> bytes:
        if offset + length > self.size:
            raise RarHeaderError("压缩包不完整")
        inside = offset - self._start
        if inside < 0 or inside + length > len(self._data):
            want = min(max(length, _WINDOW), self.size - offset)
            self._data = await self._read(offset, want)
            self._start, inside = offset, 0
            if len(self._data) < length:
                raise RarHeaderError("压缩包读不完整")
        return self._data[inside : inside + length]


class _Cursor:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.pos = 0

    def take(self, length: int) -> bytes:
        piece = self.data[self.pos : self.pos + length]
        if len(piece) < length:
            raise RarHeaderError("rar 的头部不完整")
        self.pos += length
        return piece

    def vint(self) -> int:
        value = shift = 0
        while True:
            byte = self.take(1)[0]
            value |= (byte & 0x7F) << shift
            if not byte & 0x80:
                return value
            shift += 7
            if shift > 63:
                raise RarHeaderError("rar 的头部损坏")


type HeaderReader = Callable[[Callable[[int, int], Awaitable[bytes]], int], Awaitable[RarListing]]
"""``read_rar`` 的形状; 测试用假的压缩包时换掉."""


async def read_rar(read: Callable[[int, int], Awaitable[bytes]], size: int) -> RarListing:
    """``read(位置, 长度)`` 返回压缩包里的一段."""
    reader = _Reader(read, size)
    mark = await reader.at(0, min(len(_MARK_5), size))
    if mark == _MARK_5:
        return await _read_5(reader)
    if mark.startswith(_MARK_4):
        return await _read_4(reader)
    raise RarHeaderError("不是 rar 压缩包")


# --- RAR 5 ---


async def _read_5(reader: _Reader) -> RarListing:
    listing = RarListing(version=5)
    offset = len(_MARK_5)
    for _ in range(_MAX_BLOCKS):
        if offset >= reader.size:
            return listing
        # CRC32 (4 字节) 之后是变长的头长度, 最多 3 字节
        lead = _Cursor(await reader.at(offset, min(7, reader.size - offset)))
        lead.take(4)
        length = lead.vint()
        if not 0 < length <= _MAX_HEADER:
            raise RarHeaderError("rar 的头部损坏")
        body = _Cursor(await reader.at(offset + lead.pos, length))
        kind, flags = body.vint(), body.vint()
        extra = body.vint() if flags & 0x01 else 0
        data = body.vint() if flags & 0x02 else 0
        if kind == 4:
            listing.names_encrypted = True
            return listing
        if kind == 1:
            archive = body.vint()
            listing.is_volume = bool(archive & 0x01)
            listing.first_volume = not archive & 0x02 or body.vint() == 0
        elif kind == 2:
            listing.items.append(_file_5(body, flags, extra))
        elif kind == 5:
            listing.more_volumes = bool(body.vint() & 0x01)
            return listing
        offset += lead.pos + length + data
    raise RarHeaderError("rar 里的文件太多")


def _file_5(body: _Cursor, flags: int, extra: int) -> RarItem:
    kind = body.vint()
    size = body.vint()
    body.vint()  # 属性
    if kind & 0x02:
        body.take(4)
    if kind & 0x04:
        body.take(4)
    body.vint()  # 压缩方式
    body.vint()  # 系统
    name = body.take(body.vint()).decode("utf-8", errors="replace")
    records = _Cursor(body.data[len(body.data) - extra :] if extra else b"")
    encrypted = False
    while records.pos < len(records.data):
        length = records.vint()
        record = _Cursor(records.take(length))
        encrypted = encrypted or record.vint() == 0x01
    return RarItem(
        name=name,
        size=0 if kind & 0x08 else size,
        is_dir=bool(kind & 0x01),
        encrypted=encrypted,
        from_previous=bool(flags & 0x08),
        to_next=bool(flags & 0x10),
    )


# --- RAR 4 ---


async def _read_4(reader: _Reader) -> RarListing:
    listing = RarListing(version=4)
    offset = len(_MARK_4)
    for _ in range(_MAX_BLOCKS):
        if offset + 7 > reader.size:
            return listing
        _, kind, flags, length = struct.unpack("<HBHH", await reader.at(offset, 7))
        if length < 7:
            raise RarHeaderError("rar 的头部损坏")
        body = _Cursor(await reader.at(offset, length))
        body.take(7)
        data = 0
        if kind == 0x73:
            listing.is_volume = bool(flags & 0x0001)
            listing.first_volume = not listing.is_volume or bool(flags & 0x0100)
            if flags & 0x0080:
                listing.names_encrypted = True
                return listing
        elif kind in (0x74, 0x7A):
            data, item = _file_4(body, flags)
            if kind == 0x74:
                listing.items.append(item)
        elif kind == 0x7B:
            listing.more_volumes = bool(flags & 0x0001)
            return listing
        elif flags & 0x8000:
            data = int.from_bytes(body.take(4), "little")
        offset += length + data
    raise RarHeaderError("rar 里的文件太多")


def _file_4(body: _Cursor, flags: int) -> tuple[int, RarItem]:
    packed, size, _, _, _, _, _, name_length, _ = struct.unpack("<IIBIIBBHI", body.take(25))
    if flags & 0x0100:
        high_packed, high_size = struct.unpack("<II", body.take(8))
        packed |= high_packed << 32
        size |= high_size << 32
    raw = body.take(name_length)
    name = _name_4(raw) if flags & 0x0200 else raw.decode("utf-8", errors="replace")
    return packed, RarItem(
        name=name.replace("\\", "/"),
        size=size,
        is_dir=flags & 0xE0 == 0xE0,
        encrypted=bool(flags & 0x0004),
        from_previous=bool(flags & 0x0001),
        to_next=bool(flags & 0x0002),
    )


def _name_4(raw: bytes) -> str:
    """RAR 4 的 Unicode 文件名: 前半是本地编码, 后半是相对前半的压缩编码; 没有后半时整个是 UTF-8."""
    plain, separator, packed = raw.partition(b"\x00")
    if not separator:
        return raw.decode("utf-8", errors="replace")
    encoded = _Cursor(packed)
    high = encoded.take(1)[0]
    out = bytearray()
    flags = bits = 0
    while encoded.pos < len(packed):
        if not bits:
            flags, bits = encoded.take(1)[0], 8
            if encoded.pos >= len(packed):
                break
        bits -= 2
        kind = flags >> bits & 3
        if kind == 0:
            out += bytes((encoded.take(1)[0], 0))
        elif kind == 1:
            out += bytes((encoded.take(1)[0], high))
        elif kind == 2:
            out += encoded.take(2)
        else:
            count = encoded.take(1)[0]
            fix = encoded.take(1)[0] if count & 0x80 else 0
            top = high if count & 0x80 else 0
            for _ in range((count & 0x7F) + 2):
                index = len(out) // 2
                if index >= len(plain):
                    raise RarHeaderError("rar 的文件名损坏")
                out += bytes(((plain[index] + fix) & 0xFF, top))
    return out.decode("utf-16-le", errors="replace")
