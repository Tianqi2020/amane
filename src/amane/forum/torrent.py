"""``.torrent`` 附件 → 磁力链接 (纯函数, 最小 bencode 解析, 不引入依赖).

**种子文件是不可信数据**: 限制大小 (``MAX_TORRENT_BYTES``)、嵌套深度 (``MAX_DEPTH``)、整数位数、元素个数, 超限一律当解析失败.
只取顶层 ``info`` 字典的**原始字节**算 SHA-1 (infohash), 与 ``info.name`` 拼出 ``magnet:?xt=urn:btih:<40 位 hex>&dn=<编码后的名字>``.
"""

from __future__ import annotations

import codecs
import hashlib
from dataclasses import dataclass
from urllib.parse import quote

MAX_TORRENT_BYTES = 1024 * 1024
MAX_DEPTH = 16
MAX_INT_DIGITS = 20
MAX_ITEMS = 1_000_000
"""整个文件里最多解析多少个元素 (多文件种子的 files 列表可能很长, 但不会超过文件大小)."""


class TorrentError(Exception):
    """种子数据不合法或超限."""


@dataclass(frozen=True, slots=True)
class TorrentInfo:
    info_hash: str
    name: str | None

    @property
    def magnet(self) -> str:
        link = f"magnet:?xt=urn:btih:{self.info_hash}"
        return f"{link}&dn={quote(self.name, safe='')}" if self.name else link


class _Parser:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.items = 0

    def value(self, pos: int, depth: int) -> tuple[object, int]:
        if depth > MAX_DEPTH:
            raise TorrentError("too_deep")
        self.items += 1
        if self.items > MAX_ITEMS:
            raise TorrentError("too_many_items")
        head = self.data[pos : pos + 1]
        if head == b"i":
            end = self.data.find(b"e", pos + 1)
            if end < 0 or end - pos - 1 > MAX_INT_DIGITS:
                raise TorrentError("bad_int")
            try:
                return int(self.data[pos + 1 : end]), end + 1
            except ValueError as exc:
                raise TorrentError("bad_int") from exc
        if head == b"l":
            pos += 1
            items: list[object] = []
            while self.data[pos : pos + 1] != b"e":
                item, pos = self.value(pos, depth + 1)
                items.append(item)
            return items, pos + 1
        if head == b"d":
            result, pos, _ = self.dictionary(pos, depth)
            return result, pos
        if head.isdigit():
            return self.string(pos)
        raise TorrentError("bad_token")

    def string(self, pos: int) -> tuple[bytes, int]:
        colon = self.data.find(b":", pos)
        if colon < 0 or colon - pos > MAX_INT_DIGITS or not self.data[pos:colon].isdigit():
            raise TorrentError("bad_string")
        length = int(self.data[pos:colon])
        begin = colon + 1
        if begin + length > len(self.data):
            raise TorrentError("truncated")
        return self.data[begin : begin + length], begin + length

    def dictionary(
        self, pos: int, depth: int, *, capture: bytes | None = None
    ) -> tuple[dict[bytes, object], int, tuple[int, int] | None]:
        """解析字典; ``capture`` 给了就记下该键对应值的 (起, 止) 字节位置."""
        pos += 1
        result: dict[bytes, object] = {}
        span: tuple[int, int] | None = None
        while self.data[pos : pos + 1] != b"e":
            key, pos = self.string(pos)
            begin = pos
            item, pos = self.value(pos, depth + 1)
            if capture is not None and key == capture:
                span = (begin, pos)
            result[key] = item
        return result, pos + 1, span


_ALLOWED_ENCODINGS = frozenset(
    codecs.lookup(name).name
    for name in ("utf-8", "gbk", "gb2312", "gb18030", "big5", "shift_jis", "cp932", "euc-jp", "euc-kr", "latin-1")
)
MAX_NAME_CHARS = 255


def _allowed_encoding(declared: bytes) -> str | None:
    """种子声明的 ``encoding`` 只认白名单 (不让种子挑 punycode、rot13 之类的编解码器); 认不出为 ``None``."""
    try:
        name = codecs.lookup(declared.decode("ascii").strip()).name
    except LookupError, UnicodeError, ValueError:  # 含 NUL 的名字 lookup 会抛 ValueError
        return None
    return name if name in _ALLOWED_ENCODINGS else None


def _decode_name(raw: bytes, declared: bytes | None) -> str | None:
    """种子名: 先按种子声明 (白名单内) 的 ``encoding`` 解, 再试 UTF-8, 再回退 GB18030; 都不行时用替换符. 名字只用来做展示名, 解不出就是 ``None``."""
    candidates: list[str] = []
    if declared:
        allowed = _allowed_encoding(declared)
        if allowed:
            candidates.append(allowed)
    candidates += ["utf-8", "gb18030"]
    try:
        for encoding in candidates:
            try:
                text = raw.decode(encoding)
            except UnicodeError:
                continue
            return text.replace("\x00", "").strip()[:MAX_NAME_CHARS]
        return raw.decode("utf-8", errors="replace").replace("\x00", "").strip()[:MAX_NAME_CHARS]
    except LookupError, UnicodeError, ValueError:
        return None


def parse_torrent(data: bytes) -> TorrentInfo:
    """种子字节 → infohash 与名字. 任何不合法 / 超限都抛 ``TorrentError``."""
    if len(data) > MAX_TORRENT_BYTES or not data.startswith(b"d"):
        raise TorrentError("not_torrent")
    parser = _Parser(data)
    try:
        top, end, span = parser.dictionary(0, 0, capture=b"info")
    except RecursionError as exc:
        raise TorrentError("too_deep") from exc
    if data[end:].strip():
        raise TorrentError("trailing_data")
    info = top.get(b"info")
    if span is None or not isinstance(info, dict):
        raise TorrentError("no_info")
    encoding = top.get(b"encoding")
    utf8_name, plain_name = info.get(b"name.utf-8"), info.get(b"name")
    decoded: str | None = None
    if isinstance(utf8_name, bytes) and utf8_name:
        decoded = _decode_name(utf8_name, b"utf-8")
    elif isinstance(plain_name, bytes):
        decoded = _decode_name(plain_name, encoding if isinstance(encoding, bytes) else None)
    return TorrentInfo(hashlib.sha1(data[span[0] : span[1]]).hexdigest(), decoded or None)
