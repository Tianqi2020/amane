"""NFO 评分原地补丁: 纯文本变换 (逐字节比对) 与视频旁 NFO 的读写."""

import os
from pathlib import Path

import pytest

from amane.config import NfoConfig
from amane.media.nfo_marks import (
    NfoRatingOutcome,
    PatchOutcome,
    format_rating,
    patch_nfo_rating,
    patch_rating,
)

MDCX = (
    '<?xml version="1.0" encoding="UTF-8" ?>\r\n'
    "<movie>\r\n"
    "  <plot><![CDATA[简介里的 <rating>1</rating> 不是评分]]></plot>\r\n"
    "  <title>ABC-123 标题 & 副标题</title>\r\n"
    "  <!-- <rating>2</rating> -->\r\n"
    "  <actor>\r\n"
    "    <name>演员</name>\r\n"
    "  </actor>\r\n"
    "  <runtime>120</runtime>\r\n"
    "</movie>\r\n"
)


@pytest.mark.parametrize(
    ("rating", "expected"),
    [(8.5, "8.50"), (0, "0.00"), (10, "10.00"), (7.005, "7.00"), (7.999, "8.00"), (0.1 + 0.2, "0.30")],
)
def test_format_rating_two_decimals(rating: float, expected: str) -> None:
    assert format_rating(rating) == expected


@pytest.mark.parametrize(
    ("text", "rating", "outcome", "expected"),
    [
        pytest.param(
            "<movie>\n  <rating>7.00</rating>\n  <runtime>1</runtime>\n</movie>\n",
            8.5,
            PatchOutcome.CHANGED,
            "<movie>\n  <rating>8.50</rating>\n  <runtime>1</runtime>\n</movie>\n",
            id="replace",
        ),
        pytest.param(
            '<movie><rating max="10" name="x">6</rating></movie>',
            9,
            PatchOutcome.CHANGED,
            '<movie><rating max="10" name="x">9.00</rating></movie>',
            id="replace-keeps-attributes",
        ),
        pytest.param(
            "<movie>\n  <rating>\n    6.5\n  </rating>\n</movie>\n",
            7,
            PatchOutcome.CHANGED,
            "<movie>\n  <rating>7.00</rating>\n</movie>\n",
            id="replace-multiline-content",
        ),
        pytest.param(
            "<movie>\n  <rating>8.5</rating>\n</movie>\n",
            8.5,
            PatchOutcome.UNCHANGED,
            None,
            id="same-number-other-form",
        ),
        pytest.param(
            "<movie>\n  <rating>8.50</rating>\n</movie>\n", 8.5, PatchOutcome.UNCHANGED, None, id="same-formatted"
        ),
        pytest.param(
            "<movie>\n  <rating>abc</rating>\n</movie>\n",
            8.5,
            PatchOutcome.CHANGED,
            "<movie>\n  <rating>8.50</rating>\n</movie>\n",
            id="non-numeric-replaced",
        ),
        pytest.param(
            "<movie>\n  <rating></rating>\n</movie>\n",
            0,
            PatchOutcome.CHANGED,
            "<movie>\n  <rating>0.00</rating>\n</movie>\n",
            id="empty-element",
        ),
        pytest.param(
            "<movie>\n  <rating>1</rating>\n  <rating>2</rating>\n</movie>\n",
            5,
            PatchOutcome.CHANGED,
            "<movie>\n  <rating>5.00</rating>\n  <rating>2</rating>\n</movie>\n",
            id="only-first-of-duplicates",
        ),
        pytest.param(
            "<movie>\n  <actor>\n    <name>A</name>\n  </actor>\n  <actor>\n    <name>B</name>\n  </actor>\n"
            "  <runtime>9</runtime>\n</movie>\n",
            6.25,
            PatchOutcome.CHANGED,
            "<movie>\n  <actor>\n    <name>A</name>\n  </actor>\n  <actor>\n    <name>B</name>\n  </actor>\n"
            "  <rating>6.25</rating>\n  <runtime>9</runtime>\n</movie>\n",
            id="insert-after-last-actor",
        ),
        pytest.param(
            "<movie>\n  <title>T</title>\n  <runtime>9</runtime>\n</movie>\n",
            6,
            PatchOutcome.CHANGED,
            "<movie>\n  <title>T</title>\n  <rating>6.00</rating>\n  <runtime>9</runtime>\n</movie>\n",
            id="insert-before-runtime",
        ),
        pytest.param(
            "<movie>\n  <title>T</title>\n</movie>\n",
            6,
            PatchOutcome.CHANGED,
            "<movie>\n  <title>T</title>\n  <rating>6.00</rating>\n</movie>\n",
            id="insert-before-root-close",
        ),
        pytest.param(
            "<movie>\r\n\t<title>T</title>\r\n</movie>\r\n",
            6,
            PatchOutcome.CHANGED,
            "<movie>\r\n\t<title>T</title>\r\n\t<rating>6.00</rating>\r\n</movie>\r\n",
            id="insert-keeps-crlf-and-tab",
        ),
        pytest.param(
            "<movie><title>T</title></movie>",
            6,
            PatchOutcome.CHANGED,
            "<movie><title>T</title><rating>6.00</rating></movie>",
            id="insert-inline",
        ),
        pytest.param(
            "<movie>\n  <actor><name>A</name></actor><runtime>9</runtime>\n</movie>\n",
            6,
            PatchOutcome.CHANGED,
            "<movie>\n  <actor><name>A</name></actor><rating>6.00</rating><runtime>9</runtime>\n</movie>\n",
            id="insert-after-actor-inline",
        ),
        pytest.param(
            '<movie>\n  <ratings>\n    <rating name="imdb" max="10">\n      <value>7</value>\n    </rating>\n'
            "  </ratings>\n  <userrating>3</userrating>\n  <criticrating>50</criticrating>\n</movie>\n",
            8,
            PatchOutcome.CHANGED,
            '<movie>\n  <ratings>\n    <rating name="imdb" max="10">\n      <value>7</value>\n    </rating>\n'
            "  </ratings>\n  <userrating>3</userrating>\n  <criticrating>50</criticrating>\n  <rating>8.00</rating>\n</movie>\n",
            id="nested-and-sibling-kinds-untouched",
        ),
        pytest.param(
            "<movie>\n  <userrating>3</userrating>\n  <rating>5</rating>\n</movie>\n",
            8,
            PatchOutcome.CHANGED,
            "<movie>\n  <userrating>3</userrating>\n  <rating>8.00</rating>\n</movie>\n",
            id="userrating-not-confused",
        ),
        pytest.param(
            MDCX,
            9.1,
            PatchOutcome.CHANGED,
            MDCX.replace("  <runtime>", "  <rating>9.10</rating>\r\n  <runtime>").replace(
                "  </actor>\r\n  <rating>", "  </actor>\r\n  <rating>"
            ),
            id="mdcx-cdata-comment-bare-ampersand",
        ),
    ],
)
def test_patch_rating_text(text: str, rating: float, outcome: PatchOutcome, expected: str | None) -> None:
    patch = patch_rating(text, rating)

    assert patch.outcome is outcome
    if outcome is PatchOutcome.UNCHANGED:
        assert patch.text == text
    elif expected is not None:
        assert patch.text == expected


@pytest.mark.parametrize(
    "text",
    ["", "not xml at all", "<movie>\n  <title>T</title>\n", "<movie><rating>5</rating>", "</movie>"],
    ids=["empty", "plain-text", "truncated", "truncated-with-rating", "close-only"],
)
def test_patch_rating_rejects_broken_documents(text: str) -> None:
    patch = patch_rating(text, 8)

    assert patch.outcome is PatchOutcome.FAILED
    assert patch.reason is not None and "根元素" in patch.reason
    assert patch.text == text


def _video(tmp_path: Path, name: str = "ABC-123.mp4") -> Path:
    video = tmp_path / name
    video.write_bytes(b"v")
    return video


def _cfg(*, backup_existing: bool = False) -> NfoConfig:
    return NfoConfig.model_validate({"backup_existing": backup_existing})


@pytest.mark.parametrize(
    ("raw", "outcome", "expected_bytes"),
    [
        pytest.param(
            b"<movie>\n  <rating>5</rating>\n</movie>\n",
            NfoRatingOutcome.CHANGED,
            b"<movie>\n  <rating>8.50</rating>\n</movie>\n",
            id="changed",
        ),
        pytest.param(
            b"\xef\xbb\xbf" + b"<movie>\n  <rating>5</rating>\n</movie>\n",
            NfoRatingOutcome.CHANGED,
            b"\xef\xbb\xbf" + b"<movie>\n  <rating>8.50</rating>\n</movie>\n",
            id="bom-kept",
        ),
        pytest.param(
            b"<movie>\n  <rating>8.5</rating>\n</movie>\n",
            NfoRatingOutcome.UNCHANGED,
            b"<movie>\n  <rating>8.5</rating>\n</movie>\n",
            id="unchanged",
        ),
        pytest.param(
            "<movie>\n  <title>坏掉".encode(),
            NfoRatingOutcome.FAILED,
            "<movie>\n  <title>坏掉".encode(),
            id="broken-xml",
        ),
        pytest.param(
            "<movie>\n</movie>".encode("gbk") + "字".encode("gbk"),
            NfoRatingOutcome.FAILED,
            "<movie>\n</movie>".encode("gbk") + "字".encode("gbk"),
            id="not-utf8",
        ),
    ],
)
@pytest.mark.asyncio
async def test_patch_nfo_rating_file(
    tmp_path: Path, raw: bytes, outcome: NfoRatingOutcome, expected_bytes: bytes
) -> None:
    video = _video(tmp_path)
    nfo = tmp_path / "ABC-123.nfo"
    nfo.write_bytes(raw)
    os.utime(nfo, (1_000_000, 1_000_000))

    result = await patch_nfo_rating(video, rating=8.5, options=_cfg())

    assert result.outcome is outcome
    assert result.path == nfo
    assert (result.reason is not None) is (outcome is NfoRatingOutcome.FAILED)
    assert nfo.read_bytes() == expected_bytes
    if outcome is not NfoRatingOutcome.CHANGED:
        assert nfo.stat().st_mtime == 1_000_000
    assert not (tmp_path / "ABC-123.nfo.bak").exists()
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.asyncio
async def test_patch_nfo_rating_reports_old_and_new(tmp_path: Path) -> None:
    video = _video(tmp_path)
    (tmp_path / "ABC-123.nfo").write_text("<movie>\n  <rating>5</rating>\n</movie>\n", encoding="utf-8")

    changed = await patch_nfo_rating(video, rating=8.5, options=_cfg())
    same = await patch_nfo_rating(video, rating=8.5, options=_cfg())

    assert (changed.outcome, changed.old, changed.new) == (NfoRatingOutcome.CHANGED, "5", "8.50")
    assert (same.outcome, same.old, same.new) == (NfoRatingOutcome.UNCHANGED, "8.50", "8.50")


@pytest.mark.asyncio
async def test_patch_nfo_rating_no_nfo_and_ambiguous(tmp_path: Path) -> None:
    video = _video(tmp_path)
    assert (await patch_nfo_rating(video, rating=8, options=_cfg())).outcome is NfoRatingOutcome.NO_NFO

    # 目录里还有别的视频时, 唯一的别名 NFO 不能当作本视频的 NFO.
    _video(tmp_path, "OTHER-1.mp4")
    (tmp_path / "other.nfo").write_text("<movie>\n</movie>\n", encoding="utf-8")
    result = await patch_nfo_rating(video, rating=8, options=_cfg())
    assert result.outcome is NfoRatingOutcome.AMBIGUOUS
    assert (tmp_path / "other.nfo").read_text(encoding="utf-8") == "<movie>\n</movie>\n"


@pytest.mark.asyncio
async def test_patch_nfo_rating_prefers_template_path(tmp_path: Path) -> None:
    video = _video(tmp_path)
    (tmp_path / "ABC-123.nfo").write_text("<movie>\n</movie>\n", encoding="utf-8")
    templated = tmp_path / "movie.nfo"
    templated.write_text("<movie>\n</movie>\n", encoding="utf-8")

    result = await patch_nfo_rating(video, rating=8, options=_cfg(), nfo_path=templated)

    assert result.outcome is NfoRatingOutcome.CHANGED and result.path == templated
    assert (tmp_path / "ABC-123.nfo").read_text(encoding="utf-8") == "<movie>\n</movie>\n"


@pytest.mark.parametrize("backup_existing", [False, True])
@pytest.mark.asyncio
async def test_patch_nfo_rating_backup_once(tmp_path: Path, backup_existing: bool) -> None:
    video = _video(tmp_path)
    original = "<movie>\n  <rating>5</rating>\n</movie>\n"
    nfo = tmp_path / "ABC-123.nfo"
    nfo.write_text(original, encoding="utf-8")

    await patch_nfo_rating(video, rating=6, options=_cfg(backup_existing=backup_existing))
    await patch_nfo_rating(video, rating=7, options=_cfg(backup_existing=backup_existing))

    backup = tmp_path / "ABC-123.nfo.bak"
    assert backup.exists() is backup_existing
    if backup_existing:
        assert backup.read_text(encoding="utf-8") == original  # 只备份一次, 留的是最初的原件
    assert "<rating>7.00</rating>" in nfo.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_patch_nfo_rating_write_failure_keeps_original(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    video = _video(tmp_path)
    original = "<movie>\n  <rating>5</rating>\n</movie>\n"
    nfo = tmp_path / "ABC-123.nfo"
    nfo.write_text(original, encoding="utf-8")

    def refuse(self: Path, target: object) -> Path:
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "replace", refuse)

    result = await patch_nfo_rating(video, rating=8, options=_cfg())

    assert result.outcome is NfoRatingOutcome.FAILED
    assert result.reason is not None and "写入 NFO 失败" in result.reason
    assert nfo.read_text(encoding="utf-8") == original
    assert not list(tmp_path.glob("*.tmp"))
