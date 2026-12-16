"""附件解析: zip / 文本都在测试里现造; 覆盖繁体字段、多种 ed2k、百度二维码文件名、GBK 与恶意压缩包."""

from __future__ import annotations

import io
import zipfile

import pytest

from amane.enums import ForumSource
from amane.forum.extract import (
    MAX_ENTRIES,
    MAX_FILE_BYTES,
    MAX_TOTAL_BYTES,
    ArchiveRejected,
    decode_text,
    extract_attachment,
    extract_text,
    extract_zip,
)

HASH = "0123456789ABCDEF0123456789ABCDEF"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 16
MAGNET = "magnet:?xt=urn:btih:" + "a" * 40

TEXT = f"""名稱：SSIS-961
解壓密碼：https://example.invalid/pw
115壓縮包格式離綫下載地址：
ed2k://|file|SSIS-961.rar|1000|{HASH}|/
115視頻格式離綫下載地址：
ed2k://|file|ssis-961.mp4|2000|{HASH.lower()}|h=ABCDEF|/
1fichier下载地址：
https://1fichier.com/?abc123xyz
{MAGNET}
"""


def make_zip(entries: dict[str, bytes], *, utf8: bool = True) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            info = zipfile.ZipInfo(name)
            if utf8:
                info.flag_bits |= 0x800
            archive.writestr(info, data)
    return buffer.getvalue()


def test_text_links_by_section_and_password() -> None:
    links, password = extract_text(TEXT)
    by_source = {link.source: link.value for link in links}
    assert by_source[ForumSource.ED2K_115_ARCHIVE].startswith("ed2k://|file|SSIS-961.rar|")
    assert by_source[ForumSource.ED2K_115_VIDEO].startswith("ed2k://|file|ssis-961.mp4|")
    assert by_source[ForumSource.FICHIER] == "https://1fichier.com/?abc123xyz"
    assert by_source[ForumSource.MAGNET] == MAGNET
    assert password == "https://example.invalid/pw"


def test_ed2k_classified_by_suffix_then_section() -> None:
    text = f"""115視頻格式離綫下載地址：
ed2k://|file|a.rar|1|{HASH}|/
ed2k://|file|b.bin|1|{HASH}|/
115壓縮包格式離綫下載地址：
ed2k://|file|c.mkv|1|{HASH}|/
ed2k://|file|d.bin|1|{HASH}|/
"""
    links, _ = extract_text(text)
    assert [(link.value.split("|")[2], link.source) for link in links] == [
        ("a.rar", ForumSource.ED2K_115_ARCHIVE),
        ("b.bin", ForumSource.ED2K_115_VIDEO),
        ("c.mkv", ForumSource.ED2K_115_VIDEO),
        ("d.bin", ForumSource.ED2K_115_ARCHIVE),
    ]


def test_duplicates_collapsed_and_garbage_ignored() -> None:
    links, password = extract_text(f"{MAGNET}\n{MAGNET}\nmagnet:?xt=urn:btih:short\nhttp://1fichier.com/\n")
    assert [link.value for link in links] == [MAGNET]
    assert password is None


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ("https://pan.baidu.com/s/1AbC_dEf?pwd=ab12", "ab12"),
        ("https://pan.baidu.com/s/1AbC_dEf 提取碼：zz99", "zz99"),
        ("https://pan.baidu.com/s/1AbC_dEf", None),
    ],
)
def test_baidu_link_extract_code(text: str, code: str | None) -> None:
    links, _ = extract_text(text)
    assert [(link.source, link.extract_code) for link in links] == [(ForumSource.BAIDU_LINK, code)]


def test_zip_with_text_and_qr_image_named_with_code() -> None:
    data = make_zip(
        {
            "ssis00961.txt": TEXT.encode("utf-8"),
            "百度轉存二維碼,提取碼(注意區分數字1和字母l)：82af.png": PNG,
            "封面.jpg": JPG,  # 名字不像二维码: 不收
            "解壓密碼.txt": "解壓密碼：abc".encode(),
        }
    )
    result = extract_zip(data)
    assert len(result.images) == 1
    assert result.images[0].extract_code == "82af" and result.images[0].filename == "qr.png"
    assert result.unzip_password == "https://example.invalid/pw"
    assert any(link.source is ForumSource.MAGNET for link in result.links)
    assert result.skipped >= 1


def test_qr_image_needs_matching_magic_bytes() -> None:
    result = extract_zip(make_zip({"二维码.png": b"not a png at all"}))
    assert result.images == []


def test_zip_gbk_text_and_gbk_entry_names() -> None:
    body = "解壓密碼：口令12\n115視頻格式離綫下載地址：\ned2k://|file|a.bin|1|" + HASH + "|/\n"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            zipfile.ZipInfo("說明.txt".encode("gbk", "ignore").decode("cp437")), body.encode("gbk", "ignore")
        )
    result = extract_zip(buffer.getvalue())
    assert result.links and result.links[0].source is ForumSource.ED2K_115_VIDEO


def test_decode_text_encodings() -> None:
    assert decode_text("繁體".encode("utf-8-sig")) == "繁體"
    assert decode_text("简体中文".encode("gb18030")) == "简体中文"
    assert isinstance(decode_text(b"\xff\xfe\x00bad"), str)


@pytest.mark.parametrize("name", ["../evil.txt", "..\\evil.txt", "/abs.txt", "C:/win.txt", "a/../../b.txt"])
def test_path_traversal_entries_ignored(name: str) -> None:
    result = extract_zip(make_zip({name: MAGNET.encode(), "ok.txt": b"nothing here"}))
    assert result.links == []
    assert result.skipped >= 1


def test_unknown_suffixes_and_directories_ignored() -> None:
    result = extract_zip(make_zip({"run.exe": b"MZ", "dir/": b"", "x.txt": MAGNET.encode()}))
    assert [link.value for link in result.links] == [MAGNET]


def test_too_many_entries_rejects_whole_archive() -> None:
    data = make_zip({f"{i}.txt": b"x" for i in range(MAX_ENTRIES + 1)})
    with pytest.raises(ArchiveRejected) as raised:
        extract_zip(data)
    assert raised.value.reason == "too_many_entries"


def test_oversized_file_skipped_but_rest_kept() -> None:
    data = make_zip({"big.txt": b"a" * (MAX_FILE_BYTES + 1), "ok.txt": MAGNET.encode()})
    result = extract_zip(data)
    assert [link.value for link in result.links] == [MAGNET]
    assert result.skipped == 1


def test_total_size_over_limit_rejects() -> None:
    chunk = b"a" * MAX_FILE_BYTES
    data = make_zip({f"{i}.txt": chunk for i in range(MAX_TOTAL_BYTES // MAX_FILE_BYTES + 1)})
    with pytest.raises(ArchiveRejected) as raised:
        extract_zip(data)
    assert raised.value.reason == "too_large"


def test_not_a_zip_and_encrypted_entries() -> None:
    with pytest.raises(ArchiveRejected) as raised:
        extract_zip(b"PK\x03\x04garbage")
    assert raised.value.reason == "bad_archive"
    encrypted = bytearray(make_zip({"a.txt": MAGNET.encode()}))
    # 改写本地头与中央目录的通用标志位, 把条目标成「加密」
    for marker in (b"PK\x03\x04", b"PK\x01\x02"):
        offset = encrypted.find(marker) + (6 if marker == b"PK\x03\x04" else 8)
        encrypted[offset] |= 0x1
    assert extract_zip(bytes(encrypted)).links == []


def test_attachment_plain_text_and_unsupported() -> None:
    assert extract_attachment("links.txt", MAGNET.encode()).links[0].source is ForumSource.MAGNET
    with pytest.raises(ArchiveRejected) as raised:
        extract_attachment("movie.rar", b"Rar!\x1a\x07")
    assert raised.value.reason == "unsupported"
    with pytest.raises(ArchiveRejected) as big:
        extract_attachment("big.txt", b"a" * (MAX_FILE_BYTES + 1))
    assert big.value.reason == "too_large"


def test_attachment_zip_detected_by_content_not_name() -> None:
    result = extract_attachment("noext", make_zip({"a.txt": MAGNET.encode()}))
    assert [link.value for link in result.links] == [MAGNET]
