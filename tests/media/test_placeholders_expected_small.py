"""待审清单不收按网址就认得出的预览缩略图与「无图」名字 (台账 Q212 追加); 存量启动时清."""

import json
from pathlib import Path

import pytest

from amane.media.placeholder_scan import RowInfo, evaluate_rows
from amane.media.placeholders import (
    PlaceholderLedger,
    SizePolicy,
    is_no_image_name,
    is_placeholder_url,
    is_preview_thumb_url,
    not_reviewable_reason,
)

PS_PICS = "https://pics.dmm.co.jp/digital/video/mide00443/mide00443ps.jpg"
PS_AWS = "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/mide00443/mide00443ps.jpg"
PL_AWS = "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/mide00443/mide00443pl.jpg"
JB_THUMB = "https://www.javbus.com/pics/thumb/abcd.jpg"
JB_COVER = "https://www.javbus.com/pics/cover/abcd_b.jpg"
WAAP_NO = "https://www.waap.co.jp/img/IMG_NO.JPG"
JDB = "https://c0.jdbstatic.com/covers/ab/AbCd.jpg"


@pytest.mark.parametrize(
    ("url", "thumb"),
    [(PS_PICS, True), (PS_AWS, True), (PL_AWS, False), (JB_THUMB, True), (JB_COVER, False), (JDB, False)],
)
def test_preview_thumb_by_url(url: str, thumb: bool) -> None:
    assert is_preview_thumb_url(url) is thumb


@pytest.mark.parametrize(
    "name",
    [
        "img_no.jpg",
        "IMG_NO.JPG",
        "noimage.png",
        "No_Image.gif",
        "nowprinting.jpg",
        "now_printing.jpg",
        "NOW-PRINTING.jpg",
    ],
)
def test_no_image_names(name: str) -> None:
    url = f"https://example.com/x/{name}"
    assert is_no_image_name(url)
    assert is_placeholder_url(url)  # 直接当占位图处理 (不采用)


@pytest.mark.parametrize("name", ["img_normal.jpg", "snow_image.jpg", "no.jpg", "abc.jpg"])
def test_ordinary_names_are_not_no_image(name: str) -> None:
    assert not is_no_image_name(f"https://example.com/{name}")


def test_new_suspects_are_not_recorded(tmp_path: Path) -> None:
    ledger = PlaceholderLedger(tmp_path)
    for url in (PS_PICS, PS_AWS, JB_THUMB):
        ledger.add_suspect(url, "poster", 3000, "a" * 64, "min_bytes")
    assert ledger.snapshot()["suspects"] == {}
    ledger.add_suspect(JDB, "cover", 14480, "b" * 64, "uncalibrated_small")
    ledger.add_suspect(WAAP_NO, "cover", 2089, "c" * 64, "min_bytes")  # 「无图」名字的不在此列, 留在待审让用户看见
    assert set(ledger.snapshot()["suspects"]) == {JDB, WAAP_NO}


def test_existing_preview_thumbs_are_purged_on_startup(tmp_path: Path) -> None:
    entries = {
        url: {"url": url, "kind": "poster", "size": 3000, "sha256": f"{i:064x}", "seen_at": "t", "reason": "min_bytes"}
        for i, url in enumerate((PS_PICS, PS_AWS, JB_THUMB, WAAP_NO, JDB))
    }
    path = tmp_path / PlaceholderLedger.FILENAME
    path.write_text(
        json.dumps({"suspects": entries, "confirmed_placeholder": {"c" * 64: {"at": "t"}}, "confirmed_normal": {}}),
        encoding="utf-8",
    )
    ledger = PlaceholderLedger(tmp_path)
    ledger.sweep()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert set(data["suspects"]) == {WAAP_NO, JDB}  # 只清预览缩略图; 「无图」名字与 jdbstatic 的留着
    assert list(data["confirmed_placeholder"]) == ["c" * 64]  # 用户裁决不动
    assert not_reviewable_reason(JDB) is None


def test_sweep_survives_unwritable_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / PlaceholderLedger.FILENAME
    entry = {"url": PS_PICS, "kind": "poster", "size": 1, "sha256": "d" * 64, "seen_at": "t", "reason": "min_bytes"}
    path.write_text(json.dumps({"suspects": {PS_PICS: entry}}), encoding="utf-8")
    ledger = PlaceholderLedger(tmp_path)

    def boom(_data: object) -> None:
        raise PermissionError("locked")

    monkeypatch.setattr(ledger, "_save", boom)
    ledger.sweep()  # 只告警, 不抛
    assert PS_PICS in ledger.snapshot()["suspects"]


def test_scan_flags_no_image_named_rows() -> None:
    """已存的资源行网址是「无图」名字: 占位图扫描打占位标记 (同哈希表命中一样)."""
    row = RowInfo(url=WAAP_NO, size=2089, content_hash="e" * 64)
    report = evaluate_rows([row], {}, policy=SizePolicy())
    assert [hit.url for hit in report.placeholders] == [WAAP_NO]
