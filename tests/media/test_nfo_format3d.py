"""NFO 的 3D 格式 (``<fileinfo><streamdetails><video><format3d>``): 新写出与原地补丁 (逐字节比对)."""

from pathlib import Path

import pytest

from amane.config import NfoConfig
from amane.db.models import Metadata
from amane.media import write_nfo
from amane.media.nfo_marks import FileMarksNfoOutcome, PatchOutcome, patch_nfo_file_marks, patch_tags

EMBY_VIDEO = (
    "  <fileinfo>\n"
    "    <streamdetails>\n"
    "      <video>\n"
    "        <codec>h264</codec>\n"
    "        <width>1920</width>\n"
    "        <height>1080</height>\n"
    "      </video>\n"
    "      <audio>\n"
    "        <codec>aac</codec>\n"
    "      </audio>\n"
    "    </streamdetails>\n"
    "  </fileinfo>\n"
)
EMBY_VIDEO_WITH_3D = EMBY_VIDEO.replace("      </video>\n", "        <format3d>FSBS</format3d>\n      </video>\n", 1)
AMANE_BLOCK = (
    "  <fileinfo>\n"
    "    <streamdetails>\n"
    "      <video>\n"
    "        <format3d>HSBS</format3d>\n"
    "      </video>\n"
    "    </streamdetails>\n"
    "  </fileinfo>\n"
)


def _movie(body: str) -> str:
    return "<movie>\n  <title>T</title>\n" + body + "</movie>\n"


# (名称, 原文, format3d, 期望文本, 期望 added, 期望 removed)
PATCH_CASES: list[tuple[str, str, str | None, str, list[str], list[str]]] = [
    ("无段: 插入整段", _movie(""), "HSBS", _movie(AMANE_BLOCK), ["format3d:HSBS"], []),
    (
        "无段: 缩进跟随上一行 (制表符)",
        "<movie>\n\t<title>T</title>\n</movie>\n",
        "FTAB",
        "<movie>\n\t<title>T</title>\n"
        "\t<fileinfo>\n\t  <streamdetails>\n\t    <video>\n\t      <format3d>FTAB</format3d>\n"
        "\t    </video>\n\t  </streamdetails>\n\t</fileinfo>\n</movie>\n",
        ["format3d:FTAB"],
        [],
    ),
    (
        "已有 video 段: 只在最后一个子元素后插一行",
        _movie(EMBY_VIDEO),
        "FSBS",
        _movie(EMBY_VIDEO_WITH_3D),
        ["format3d:FSBS"],
        [],
    ),
    (
        "替换旧值: 原行删去, 新值落在段尾",
        _movie(EMBY_VIDEO_WITH_3D),
        "HTAB",
        _movie(EMBY_VIDEO_WITH_3D.replace("FSBS", "HTAB")),
        ["format3d:HTAB"],
        ["format3d:FSBS"],
    ),
    ("已是该值: 不变", _movie(EMBY_VIDEO_WITH_3D), "FSBS", _movie(EMBY_VIDEO_WITH_3D), [], []),
    ("格式为 NONE 且没有该行: 不变", _movie(EMBY_VIDEO), "NONE", _movie(EMBY_VIDEO), [], []),
    ("格式为 None 且没有该行: 不变", _movie(""), None, _movie(""), [], []),
    ("格式未知 (None): 不碰已有的值", _movie(EMBY_VIDEO_WITH_3D), None, _movie(EMBY_VIDEO_WITH_3D), [], []),
    ("格式未知 (None): 不删只含 format3d 的整段", _movie(AMANE_BLOCK), None, _movie(AMANE_BLOCK), [], []),
    ("格式未知 (None): 没有 fileinfo 也不插入", _movie(EMBY_VIDEO), None, _movie(EMBY_VIDEO), [], []),
    ("删除: 段里还有别的行只删一行", _movie(EMBY_VIDEO_WITH_3D), "NONE", _movie(EMBY_VIDEO), [], ["format3d:FSBS"]),
    ("删除: 段变空整段删去 (NONE)", _movie(AMANE_BLOCK), "NONE", _movie(""), [], ["format3d:HSBS"]),
    (
        "删除: 只有 video 变空时保留不空的外层",
        _movie(
            AMANE_BLOCK.replace("    </streamdetails>", "      <audio><codec>aac</codec></audio>\n    </streamdetails>")
        ),
        "NONE",
        _movie(
            "  <fileinfo>\n    <streamdetails>\n      <audio><codec>aac</codec></audio>\n    </streamdetails>\n  </fileinfo>\n"
        ),
        [],
        ["format3d:HSBS"],
    ),
    (
        "删除: 本来就空的其它段不动",
        _movie("  <fileinfo>\n  </fileinfo>\n"),
        "NONE",
        _movie("  <fileinfo>\n  </fileinfo>\n"),
        [],
        [],
    ),
    (
        "单行 NFO: 就地插入整段",
        "<movie><title>T</title></movie>",
        "FSBS",
        "<movie><title>T</title><fileinfo><streamdetails><video><format3d>FSBS</format3d></video></streamdetails></fileinfo></movie>",
        ["format3d:FSBS"],
        [],
    ),
    (
        "单行 video 段: 就地插入",
        "<movie><fileinfo><streamdetails><video><codec>h264</codec></video></streamdetails></fileinfo></movie>",
        "FSBS",
        "<movie><fileinfo><streamdetails><video><codec>h264</codec><format3d>FSBS</format3d></video></streamdetails></fileinfo></movie>",
        ["format3d:FSBS"],
        [],
    ),
    (
        "空 video 段: 缩进为开始标签加两格",
        _movie(
            "  <fileinfo>\n    <streamdetails>\n      <video>\n      </video>\n    </streamdetails>\n  </fileinfo>\n"
        ),
        "MVC",
        _movie(
            "  <fileinfo>\n    <streamdetails>\n      <video>\n        <format3d>MVC</format3d>\n      </video>\n"
            "    </streamdetails>\n  </fileinfo>\n"
        ),
        ["format3d:MVC"],
        [],
    ),
    (
        "CRLF: 整段用 CRLF",
        _movie("").replace("\n", "\r\n"),
        "HSBS",
        _movie(AMANE_BLOCK).replace("\n", "\r\n"),
        ["format3d:HSBS"],
        [],
    ),
    ("值需要转义", _movie(""), "A&B", _movie(AMANE_BLOCK.replace("HSBS", "A&amp;B")), ["format3d:A&B"], []),
    (
        "有 fileinfo 但缺 video: 失败且不改",
        _movie("  <fileinfo>\n    <streamdetails>\n    </streamdetails>\n  </fileinfo>\n"),
        "FSBS",
        _movie("  <fileinfo>\n    <streamdetails>\n    </streamdetails>\n  </fileinfo>\n"),
        [],
        [],
    ),
    ("没有根闭合标签: 失败且不改", "<movie>\n  <title>T</title>\n", "FSBS", "<movie>\n  <title>T</title>\n", [], []),
]


@pytest.mark.parametrize(
    ("name", "text", "format3d", "expected", "added", "removed"), PATCH_CASES, ids=[c[0] for c in PATCH_CASES]
)
def test_patch_format3d(
    name: str, text: str, format3d: str | None, expected: str, added: list[str], removed: list[str]
) -> None:
    result = patch_tags(text, [], format3d=format3d)
    assert result.text == expected
    if result.outcome is PatchOutcome.FAILED:
        assert result.reason
        return
    assert (result.added, result.removed) == (added, removed)
    assert result.outcome is (PatchOutcome.CHANGED if text != expected else PatchOutcome.UNCHANGED)


@pytest.mark.asyncio
async def test_patch_nfo_file_marks_format3d_file(tmp_path: Path) -> None:
    video = tmp_path / "ABC-123.mp4"
    video.write_bytes(b"v")
    nfo = tmp_path / "ABC-123.nfo"
    options = NfoConfig(backup_existing=False)
    nfo.write_bytes(_movie(EMBY_VIDEO).encode())

    first = await patch_nfo_file_marks(
        video, has_subtitle=False, definition_label=None, frame_rate_label=None, format3d="FSBS", options=options
    )
    assert first.outcome is FileMarksNfoOutcome.CHANGED
    assert first.added == ["format3d:FSBS"]
    assert nfo.read_bytes() == _movie(EMBY_VIDEO_WITH_3D).encode()

    # 无变化不写盘
    nfo.touch()
    before = nfo.stat().st_mtime_ns
    again = await patch_nfo_file_marks(
        video, has_subtitle=False, definition_label=None, frame_rate_label=None, format3d="FSBS", options=options
    )
    assert again.outcome is FileMarksNfoOutcome.UNCHANGED
    assert nfo.stat().st_mtime_ns == before


# ---------------------------------------------------------------- 新整理写出


@pytest.mark.parametrize(
    ("format3d", "expect_block"),
    [("FSBS", True), ("HTAB", True), ("NONE", False), (None, False), ("", False)],
)
@pytest.mark.asyncio
async def test_write_nfo_format3d(tmp_path: Path, format3d: str | None, expect_block: bool) -> None:
    nfo = tmp_path / "A-1.nfo"
    ok = await write_nfo(Metadata(number="A-1", title="T"), nfo, NfoConfig(), format3d=format3d)
    assert ok is True
    content = nfo.read_text(encoding="utf-8")
    block = (
        "  <fileinfo>\n    <streamdetails>\n      <video>\n"
        f"        <format3d>{format3d}</format3d>\n"
        "      </video>\n    </streamdetails>\n  </fileinfo>\n"
    )
    assert (block in content) is expect_block
    assert ("<fileinfo>" in content) is expect_block
    assert content.endswith("</movie>\n")
