"""种子附件 → 磁力: 手写最小 torrent 夹具 (不含真实站点内容)."""

from __future__ import annotations

import hashlib

import pytest

from amane.forum.extract import ArchiveRejected, extract_attachment
from amane.forum.torrent import MAX_DEPTH, MAX_TORRENT_BYTES, TorrentError, parse_torrent


def bstr(value: bytes | str) -> bytes:
    raw = value.encode() if isinstance(value, str) else value
    return str(len(raw)).encode() + b":" + raw


SINGLE_INFO = b"d6:lengthi1234e4:name8:SSIS-96112:piece lengthi16384e6:pieces20:" + b"x" * 20 + b"e"
SINGLE = b"d8:announce" + bstr("http://tracker.invalid/a") + b"4:info" + SINGLE_INFO + b"e"
MULTI_INFO = (
    b"d5:filesld6:lengthi5e4:pathl5:a.mp4eed6:lengthi7e4:pathl3:sub5:b.srteee4:name"
    + bstr("多文件 SSIS-961")
    + b"12:piece lengthi16384e6:pieces20:"
    + b"y" * 20
    + b"e"
)
MULTI = b"d4:info" + MULTI_INFO + b"13:creation datei1700000000ee"


def test_single_file_infohash_and_magnet() -> None:
    info = parse_torrent(SINGLE)
    assert info.info_hash == hashlib.sha1(SINGLE_INFO).hexdigest()
    assert info.magnet == f"magnet:?xt=urn:btih:{info.info_hash}&dn=SSIS-961"


def test_multi_file_infohash_uses_raw_info_bytes_and_encodes_name() -> None:
    info = parse_torrent(MULTI)
    assert info.info_hash == hashlib.sha1(MULTI_INFO).hexdigest()
    assert info.magnet.endswith("&dn=%E5%A4%9A%E6%96%87%E4%BB%B6%20SSIS-961")
    assert len(info.info_hash) == 40


def test_name_without_name_field_gives_plain_magnet() -> None:
    data = b"d4:infod6:lengthi1eee"
    assert parse_torrent(data).magnet == f"magnet:?xt=urn:btih:{hashlib.sha1(b'd6:lengthi1ee').hexdigest()}"


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"not a torrent",
        b"d",
        b"d4:info",
        b"d4:infod4:name3:abc",  # 截断
        b"d4:info4:abcde",  # info 不是字典
        b"de",  # 没有 info
        b"d4:infod4:name99:abce",  # 声明长度超出
        b"d4:infoi" + b"9" * 40 + b"ee",  # 超长整数
        b"d4:infod1:ai1eeXXXX",  # 尾部垃圾
        b"d4:infoleee",  # 垃圾 token
        b"l4:infoe",  # 不是字典
    ],
)
def test_bad_data_raises_torrent_error_not_crash(data: bytes) -> None:
    with pytest.raises(TorrentError):
        parse_torrent(data)


def test_deep_nesting_and_size_limits() -> None:
    deep = b"d4:info" + b"l" * (MAX_DEPTH + 5) + b"e" * (MAX_DEPTH + 5) + b"e"
    with pytest.raises(TorrentError):
        parse_torrent(deep)
    with pytest.raises(TorrentError):
        parse_torrent(b"d4:info" + b"d1:a" + b"0:" * 1 + b"e" + b"x" * MAX_TORRENT_BYTES + b"e")


def test_extract_attachment_torrent_gives_magnet_link() -> None:
    result = extract_attachment("SSIS-961_CH.HD.torrent", SINGLE)
    assert [(link.source.value, link.value.startswith("magnet:?xt=urn:btih:")) for link in result.links] == [
        ("magnet", True)
    ]


def test_extract_attachment_bad_torrent_is_rejected_with_reason() -> None:
    with pytest.raises(ArchiveRejected) as raised:
        extract_attachment("x.torrent", b"d4:info")
    assert raised.value.reason == "torrent_unparsable"
    with pytest.raises(ArchiveRejected) as big:
        extract_attachment("x.torrent", b"d" + b"x" * MAX_TORRENT_BYTES)
    assert big.value.reason == "torrent_unparsable"


def _torrent_with(name: bytes, *, encoding: bytes | None = None, utf8_name: bytes | None = None) -> bytes:
    info = b"d6:lengthi1e4:name" + bstr(name)
    if utf8_name is not None:
        info += b"10:name.utf-8" + bstr(utf8_name)
    info += b"e"
    return b"d" + (b"8:encoding" + bstr(encoding) if encoding else b"") + b"4:info" + info + b"e"


def test_name_decoded_with_declared_encoding_then_gb18030_fallback() -> None:
    gbk = "中文片名".encode("gbk")
    declared = parse_torrent(_torrent_with(gbk, encoding=b"GBK"))
    assert declared.name == "中文片名"
    undeclared = parse_torrent(_torrent_with(gbk))  # 没声明: utf-8 解不了, 回退 gb18030
    assert undeclared.name == "中文片名"
    assert parse_torrent(_torrent_with(b"x", utf8_name="日本語".encode())).name == "日本語"  # name.utf-8 优先
    bogus = parse_torrent(_torrent_with(b"abc", encoding=b"no-such-codec"))
    assert bogus.name == "abc"  # 声明了不认识的编码: 往下回退


def test_many_small_items_under_the_size_limit_still_parse() -> None:
    files = b"l" + b"".join(b"d6:lengthi1e4:pathl1:aee" for _ in range(20_000)) + b"e"
    data = b"d4:infod5:files" + files + b"4:name1:xee"
    assert len(data) < MAX_TORRENT_BYTES
    assert parse_torrent(data).name == "x"


@pytest.mark.parametrize(
    "encoding", [b"punycode", b"rot13", b"utf-8\x00", b"GBK\x00x", "编码".encode(), b"", b"unicode_escape", b"hex"]
)
def test_declared_encoding_outside_the_whitelist_never_fails_the_parse(encoding: bytes) -> None:
    info = parse_torrent(_torrent_with(b"abc-xyz", encoding=encoding))
    assert info.name == "abc-xyz"  # 解名字用不了声明的编码时回退 utf-8, 整个解析不受影响
    assert len(info.info_hash) == 40


def test_whitelisted_encodings_are_matched_by_codec_name() -> None:
    sjis = "日本語".encode("shift_jis")
    assert parse_torrent(_torrent_with(sjis, encoding=b"Shift_JIS")).name == "日本語"
    assert parse_torrent(_torrent_with(sjis, encoding=b"cp932")).name == "日本語"
    big5 = "繁體".encode("big5")
    assert parse_torrent(_torrent_with(big5, encoding=b"BIG5")).name == "繁體"


def test_very_long_name_is_truncated_not_rejected() -> None:
    info = parse_torrent(_torrent_with(b"a" * 100_000))
    assert info.name is not None and len(info.name) == 255


def test_nul_in_name_is_dropped() -> None:
    assert parse_torrent(_torrent_with(b"ab\x00cd")).name == "abcd"
