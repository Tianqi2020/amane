"""百度二维码解码: 图片 -> 分享链接与提取码; 入库时解、存量补解 (幂等); 不采用的只记原因."""

from __future__ import annotations

import io
from typing import TYPE_CHECKING

import pytest
import segno
import structlog

from amane.db.repos import LinkRow
from amane.enums import ForumSource
from amane.forum.extract import ExtractedImage, Extraction
from amane.forum.hub import DOWNLOADS_SUBDIR
from amane.forum.ingest import store_extraction
from amane.forum.qr_decode import DECODE_FAILED, DECODE_OK, DECODE_REJECTED, decode_baidu_qr
from amane.forum.qr_links import decode_pending

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository

SECRET_TEXT = "https://pan.baidu.com/s/1FAKE-SHARE-ID"


def qr_png(text: str, *, scale: int = 6) -> bytes:
    buffer = io.BytesIO()
    segno.make(text).save(buffer, kind="png", scale=scale, border=4)
    return buffer.getvalue()


@pytest.mark.parametrize(
    ("text", "status", "url", "code", "reason"),
    [
        ("https://pan.baidu.com/s/1abcDEF?pwd=ab12", DECODE_OK, "https://pan.baidu.com/s/1abcDEF?pwd=ab12", "ab12", ""),
        ("https://pan.baidu.com/s/1abcDEF", DECODE_OK, "https://pan.baidu.com/s/1abcDEF", None, ""),
        ("https://yun.baidu.com/s/1abcDEF?pwd=Zz9Q", DECODE_OK, "https://yun.baidu.com/s/1abcDEF?pwd=Zz9Q", "Zz9Q", ""),
        ("https://PAN.BAIDU.COM/s/1abc?pwd=toolong", DECODE_OK, "https://PAN.BAIDU.COM/s/1abc?pwd=toolong", None, ""),
        ("https://evil.example/s/1abc?pwd=ab12", DECODE_REJECTED, None, None, "foreign_domain"),
        ("https://pan.baidu.com.evil.example/s/1abc", DECODE_REJECTED, None, None, "foreign_domain"),
        ("https://pan.baidu.com@evil.example/s/1abc", DECODE_REJECTED, None, None, "foreign_domain"),
        ("https://user:pw@pan.baidu.com/s/1abc", DECODE_REJECTED, None, None, "foreign_domain"),
        ("https://pan.baidu.com:8443/s/1abc", DECODE_REJECTED, None, None, "foreign_domain"),
        ("https://pan.baidu.com/s/1abc\u200b?pwd=ab12", DECODE_REJECTED, None, None, "not_a_url"),  # 零宽字符
        ("https://pan.baidu.com/s/1abc\u202e", DECODE_REJECTED, None, None, "not_a_url"),  # 双向控制符
        (
            "https://pan.baidu.com/share/init?surl=abc_D-1&pwd=ab12",
            DECODE_OK,
            "https://pan.baidu.com/share/init?surl=abc_D-1&pwd=ab12",
            "ab12",
            "",
        ),
        ("https://pan.baidu.com/share/init", DECODE_REJECTED, None, None, "unsupported_path"),
        ("https://pan.baidu.com/disk/home", DECODE_REJECTED, None, None, "unsupported_path"),
        ("https://pan.baidu.com/s/", DECODE_REJECTED, None, None, "unsupported_path"),
        ("javascript:alert(1)", DECODE_REJECTED, None, None, "not_a_url"),
        ("ftp://pan.baidu.com/s/1abc", DECODE_REJECTED, None, None, "not_a_url"),
        ("hello world", DECODE_REJECTED, None, None, "not_a_url"),
    ],
)
def test_decode_the_share_link(text: str, status: str, url: str | None, code: str | None, reason: str) -> None:
    result = decode_baidu_qr(qr_png(text))
    assert (result.status, result.url, result.code, result.reason) == (status, url, code, reason)


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        (b"", "image_size"),
        (b"\x89PNG\r\n\x1a\nxx", "unreadable_image"),  # 文件头对但图片坏
        (b"not an image at all", "unreadable_image"),
        (qr_png("https://pan.baidu.com/s/1abc")[:60], "unreadable_image"),  # 截断
    ],
)
def test_broken_images_fail_without_raising(data: bytes, reason: str) -> None:
    result = decode_baidu_qr(data)
    assert (result.status, result.reason, result.url) == (DECODE_FAILED, reason, None)


def test_an_image_without_a_qr_code_fails() -> None:
    from PIL import Image

    blank = io.BytesIO()
    Image.new("RGB", (64, 64), "white").save(blank, format="PNG")
    assert decode_baidu_qr(blank.getvalue()).reason == "no_qr_code"


@pytest.mark.asyncio(loop_scope="function")
async def test_ingest_decodes_when_the_image_is_written(tmp_path: Path) -> None:
    extraction = Extraction(
        images=[
            ExtractedImage("a.png", qr_png("https://pan.baidu.com/s/1abc?pwd=ab12"), "zz11"),
            ExtractedImage("b.png", qr_png(SECRET_TEXT.replace("pan.baidu.com", "evil.example"))),
            ExtractedImage("c.png", b"\x89PNG\r\n\x1a\nxx"),
        ]
    )
    dest = tmp_path / DOWNLOADS_SUBDIR
    dest.mkdir()
    with structlog.testing.capture_logs() as logs:
        rows = await store_extraction(
            extraction, number_key="SSIS-961", resource_id="r1", dest_dir=dest, data_dir=tmp_path
        )
    qr_rows = [row for row in rows if row.source == ForumSource.BAIDU_QR.value]
    assert [(r.decode_status, r.decoded_url, r.decoded_code, r.extract_code) for r in qr_rows] == [
        (DECODE_OK, "https://pan.baidu.com/s/1abc?pwd=ab12", "ab12", "zz11"),  # 帖子里的提取码与二维码里的各存各的
        (DECODE_REJECTED, None, None, None),
        (DECODE_FAILED, None, None, None),
    ]
    info = [entry for entry in logs if entry["event"] == "forum qr not adopted"]
    assert [entry["reason"] for entry in info] == ["foreign_domain", "unreadable_image"]
    assert all(entry["log_level"] == "info" and entry["resource_id"] == "r1" for entry in info)
    assert "evil.example" not in str(logs)  # 日志里没有解出的内容


async def _seed_undecoded(repo: Repository, root: Path) -> list[int]:
    folder = root / DOWNLOADS_SUBDIR / "SSIS-961" / "r1"
    folder.mkdir(parents=True)
    (folder / "qr-1.png").write_bytes(qr_png("https://pan.baidu.com/s/1abc?pwd=ab12"))
    (folder / "qr-2.png").write_bytes(b"\x89PNG\r\n\x1a\nxx")
    await repo.forum_links_add(
        [
            LinkRow("SSIS-961", "r1", "baidu_qr", f"{DOWNLOADS_SUBDIR}/SSIS-961/r1/qr-1.png"),
            LinkRow("SSIS-961", "r1", "baidu_qr", f"{DOWNLOADS_SUBDIR}/SSIS-961/r1/qr-2.png"),
            LinkRow("SSIS-961", "r1", "baidu_qr", f"{DOWNLOADS_SUBDIR}/SSIS-961/r1/missing.png"),
            LinkRow("SSIS-961", "r1", "baidu_qr", f"{DOWNLOADS_SUBDIR}/../outside.png"),
            LinkRow("SSIS-961", "r1", "magnet", "magnet:?xt=urn:btih:" + "c" * 40),
        ]
    )
    rows, _ = await repo.forum_links_page(number=None, sources=None, limit=10, offset=0)
    return [row.id for row in rows if row.id is not None]


@pytest.mark.asyncio(loop_scope="function")
async def test_pending_rows_are_decoded_once_and_failures_are_marked(repo: Repository, tmp_path: Path) -> None:
    (tmp_path / "outside.png").write_bytes(qr_png("https://pan.baidu.com/s/1outside"))
    await _seed_undecoded(repo, tmp_path)
    rows, _ = await repo.forum_links_page(number=None, sources=None, limit=10, offset=0)
    with structlog.testing.capture_logs() as logs:
        done = await decode_pending(repo, rows, tmp_path)
    by_name = {row.value.rsplit("/", 1)[-1]: row for row in done}
    assert (by_name["qr-1.png"].decode_status, by_name["qr-1.png"].decoded_url) == (
        DECODE_OK,
        "https://pan.baidu.com/s/1abc?pwd=ab12",
    )
    assert by_name["qr-1.png"].decoded_code == "ab12"
    assert by_name["qr-2.png"].decode_status == DECODE_FAILED
    assert by_name["missing.png"].decode_status == DECODE_FAILED
    assert by_name["outside.png"].decode_status == DECODE_FAILED  # 跑出 forum-downloads 的路径不读
    assert by_name["outside.png"].decoded_url is None
    assert [row.decode_status for row in done if row.source == "magnet"] == [None]
    assert {entry["link_id"] for entry in logs if entry["event"] == "forum qr not adopted"} == {
        by_name[name].id for name in ("qr-2.png", "missing.png", "outside.png")
    }

    # 幂等: 再来一遍 (含失败的行) 不再读图片也不再改库
    (tmp_path / DOWNLOADS_SUBDIR / "SSIS-961" / "r1" / "qr-2.png").write_bytes(qr_png("https://pan.baidu.com/s/1new"))
    again_rows, _ = await repo.forum_links_page(number=None, sources=None, limit=10, offset=0)
    with structlog.testing.capture_logs() as second_logs:
        again = await decode_pending(repo, again_rows, tmp_path)
    assert [(r.id, r.decode_status, r.decoded_url) for r in again] == [
        (r.id, r.decode_status, r.decoded_url) for r in done
    ]
    assert not second_logs


@pytest.mark.asyncio(loop_scope="function")
async def test_set_decoded_never_overwrites_an_earlier_result(repo: Repository) -> None:
    await repo.forum_links_add([LinkRow("SSIS-961", "r1", "baidu_qr", "forum-downloads/x.png")])
    (row,), _ = await repo.forum_links_page(number=None, sources=None, limit=10, offset=0)
    assert row.id is not None
    first = await repo.forum_link_set_decoded(row.id, status=DECODE_OK, url="https://pan.baidu.com/s/1a", code="ab12")
    second = await repo.forum_link_set_decoded(row.id, status=DECODE_FAILED)
    assert first == second and second is not None and second.decoded_url == "https://pan.baidu.com/s/1a"
    assert await repo.forum_link_set_decoded(99999, status=DECODE_FAILED) is None


def broken_png() -> bytes:
    """正常的 PNG, 把 IDAT 长度字段 (第 36 字节) 改坏: Pillow 解码时抛 ``SyntaxError: broken PNG file``."""
    data = bytearray(qr_png("https://pan.baidu.com/s/1abc?pwd=ab12"))
    data[36] ^= 0x55
    return bytes(data)


def test_a_corrupt_png_is_a_failed_decode_not_an_exception() -> None:
    result = decode_baidu_qr(broken_png())
    assert (result.status, result.reason) == (DECODE_FAILED, "unreadable_image")


def test_only_png_and_jpeg_are_opened() -> None:
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (64, 64), "white").save(buffer, format="GIF")
    assert decode_baidu_qr(buffer.getvalue()).reason == "unreadable_image"


@pytest.mark.asyncio(loop_scope="function")
async def test_a_corrupt_qr_does_not_cost_the_attachment_its_other_links(tmp_path: Path) -> None:
    from amane.forum.extract import ExtractedLink

    dest = tmp_path / DOWNLOADS_SUBDIR
    dest.mkdir()
    extraction = Extraction(
        links=[
            ExtractedLink(ForumSource.ED2K_115_VIDEO, "ed2k://|file|a.mp4|1|" + "A" * 32 + "|/"),
            ExtractedLink(ForumSource.MAGNET, "magnet:?xt=urn:btih:" + "c" * 40),
        ],
        images=[ExtractedImage("a.png", broken_png())],
    )
    rows = await store_extraction(extraction, number_key="SSIS-961", resource_id="r1", dest_dir=dest, data_dir=tmp_path)
    assert [r.source for r in rows] == ["ed2k_115_video", "magnet", "baidu_qr"]
    assert rows[2].decode_status == DECODE_FAILED


@pytest.mark.asyncio(loop_scope="function")
async def test_pending_decode_survives_a_row_that_raises(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed_undecoded(repo, tmp_path)
    rows, _ = await repo.forum_links_page(number=None, sources=None, limit=10, offset=0)

    def boom(_data: bytes) -> object:
        raise SyntaxError("broken PNG file")

    monkeypatch.setattr("amane.forum.qr_links.decode_baidu_qr", boom)
    with structlog.testing.capture_logs() as logs:
        out = await decode_pending(repo, rows, tmp_path)
    by_name = {row.value.rsplit("/", 1)[-1]: row for row in out}
    assert (
        by_name["qr-1.png"].decode_status is None and by_name["qr-2.png"].decode_status is None
    )  # 原样返回, 没标记 (下次再试)
    skipped = [e for e in logs if e["event"] == "forum qr decode skipped"]
    assert skipped and all(e["error"] == "SyntaxError" and e["log_level"] == "info" for e in skipped)
