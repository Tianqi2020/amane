"""NFO 原地改名: 片商 / 发行商 / 系列 / 演员的名字换成新名, 其它字节不变."""

from collections.abc import Callable
from pathlib import Path

import pytest

from amane.config import NfoConfig
from amane.db.models import FacetKind
from amane.db.repo_types import FacetRename
from amane.library.journal import ChangeJournal
from amane.media.nfo_marks import FileMarksNfoOutcome, PatchOutcome, patch_nfo_facet_renames, rename_facets_in_text

OLD_STUDIO = "SWITCH（SWITCH）"
NEW_STUDIO = "SWITCH(SWITCH)"

NFO = f"""<?xml version="1.0" encoding="utf-8"?>
<movie>
  <title>标题</title>
  <actor>
    <name>三上 悠亜</name>
    <type>Actor</type>
  </actor>
  <actor>
    <name>Other</name>
    <type>Actor</type>
  </actor>
  <series>旧系列</series>
  <set>
    <name>旧系列</name>
  </set>
  <studio>{OLD_STUDIO}</studio>
  <maker>{OLD_STUDIO}</maker>
  <publisher>Old Pub</publisher>
  <label>Old Pub</label>
  <genre>剧情</genre>
  <tag>片商:{OLD_STUDIO}</tag>
  <tag>发行商:Old Pub</tag>
</movie>
"""


def _rename(kind: FacetKind, old: str, new: str) -> FacetRename:
    return FacetRename(kind=kind, old=old, new=new)


def _cfg(**kw: object) -> NfoConfig:
    return NfoConfig.model_validate({"backup_existing": False, **kw})


def _patch(text: str, *renames: FacetRename, options: NfoConfig | None = None) -> str:
    result = rename_facets_in_text(text, renames, options or _cfg())
    assert result.outcome in (PatchOutcome.CHANGED, PatchOutcome.UNCHANGED)
    return result.text


@pytest.mark.parametrize(
    ("rename", "replacements"),
    [
        pytest.param(
            _rename(FacetKind.STUDIO, OLD_STUDIO, NEW_STUDIO),
            [
                (f"<studio>{OLD_STUDIO}</studio>", f"<studio>{NEW_STUDIO}</studio>"),
                (f"<maker>{OLD_STUDIO}</maker>", f"<maker>{NEW_STUDIO}</maker>"),
                (f"<tag>片商:{OLD_STUDIO}</tag>", f"<tag>片商:{NEW_STUDIO}</tag>"),
            ],
            id="片商含 maker 与标签",
        ),
        pytest.param(
            _rename(FacetKind.STUDIO, "switch (switch)", NEW_STUDIO),
            [
                (f"<studio>{OLD_STUDIO}</studio>", f"<studio>{NEW_STUDIO}</studio>"),
                (f"<maker>{OLD_STUDIO}</maker>", f"<maker>{NEW_STUDIO}</maker>"),
                (f"<tag>片商:{OLD_STUDIO}</tag>", f"<tag>片商:{NEW_STUDIO}</tag>"),
            ],
            id="旧名按比对键命中",
        ),
        pytest.param(
            _rename(FacetKind.PUBLISHER, "Old Pub", "New Pub"),
            [
                ("<publisher>Old Pub</publisher>", "<publisher>New Pub</publisher>"),
                ("<label>Old Pub</label>", "<label>New Pub</label>"),
                ("<tag>发行商:Old Pub</tag>", "<tag>发行商:New Pub</tag>"),
            ],
            id="发行商含 label 与标签",
        ),
        pytest.param(
            _rename(FacetKind.SERIES, "旧系列", "新系列"),
            [
                ("<series>旧系列</series>", "<series>新系列</series>"),
                ("<name>旧系列</name>", "<name>新系列</name>"),
            ],
            id="系列含 set 里的 name",
        ),
        pytest.param(_rename(FacetKind.ACTOR, "三上悠亜", "三上悠亜"), [], id="旧名新名相同不动"),
        pytest.param(
            _rename(FacetKind.ACTOR, "三上悠亜", "三上悠亜 (新)"),
            [("<name>三上 悠亜</name>", "<name>三上悠亜 (新)</name>")],
            id="演员只改命中的块",
        ),
        pytest.param(_rename(FacetKind.STUDIO, "不存在", "X"), [], id="没命中不动"),
    ],
)
def test_rename_by_kind(rename: FacetRename, replacements: list[tuple[str, str]]) -> None:
    expected = NFO
    for old, new in replacements:
        assert old in expected
        expected = expected.replace(old, new)
    assert _patch(NFO, rename) == expected


def test_other_kinds_untouched() -> None:
    result = _patch(NFO, _rename(FacetKind.STUDIO, OLD_STUDIO, "New Studio"))
    assert "<series>旧系列</series>" in result
    assert "<publisher>Old Pub</publisher>" in result
    assert "<name>三上 悠亜</name>" in result


def test_set_text_form() -> None:
    nfo = "<movie>\n  <set>旧系列</set>\n  <series>旧系列</series>\n</movie>\n"
    assert _patch(nfo, _rename(FacetKind.SERIES, "旧系列", "新系列")) == (
        "<movie>\n  <set>新系列</set>\n  <series>新系列</series>\n</movie>\n"
    )


def test_duplicate_actor_blocks_collapse_to_first() -> None:
    nfo = (
        "<movie>\n"
        "  <actor>\n    <name>甲</name>\n    <type>Actor</type>\n  </actor>\n"
        "  <actor>\n    <name>乙</name>\n    <type>Actor</type>\n  </actor>\n"
        "  <actor>\n    <name>丙</name>\n    <type>Actor</type>\n  </actor>\n"
        "</movie>\n"
    )
    result = _patch(nfo, _rename(FacetKind.ACTOR, "乙", "甲"))
    assert result == (
        "<movie>\n"
        "  <actor>\n    <name>甲</name>\n    <type>Actor</type>\n  </actor>\n"
        "  <actor>\n    <name>丙</name>\n    <type>Actor</type>\n  </actor>\n"
        "</movie>\n"
    )


def test_duplicate_tags_collapse_but_genre_and_tag_stay_separate() -> None:
    nfo = (
        "<movie>\n"
        "  <tag>片商:甲</tag>\n  <tag>片商:乙</tag>\n"
        "  <genre>片商:甲</genre>\n  <genre>片商:乙</genre>\n"
        "  <studio>甲</studio>\n  <maker>乙</maker>\n"
        "</movie>\n"
    )
    result = _patch(nfo, _rename(FacetKind.STUDIO, "乙", "甲"))
    assert result == (
        "<movie>\n  <tag>片商:甲</tag>\n  <genre>片商:甲</genre>\n  <studio>甲</studio>\n  <maker>甲</maker>\n</movie>\n"
    )


def test_escapes_new_name_and_reads_escaped_old_name() -> None:
    nfo = "<movie>\n  <studio>A &amp; B</studio>\n  <maker>A & B</maker>\n</movie>\n"
    result = _patch(nfo, _rename(FacetKind.STUDIO, "A&B", "C & <D>"))
    assert result == "<movie>\n  <studio>C &amp; &lt;D&gt;</studio>\n  <maker>C &amp; &lt;D&gt;</maker>\n</movie>\n"


def test_cdata_and_comments_are_left_alone() -> None:
    nfo = "<movie>\n  <!-- <studio>旧</studio> -->\n  <plot><![CDATA[<studio>旧</studio>]]></plot>\n  <studio>旧</studio>\n</movie>\n"
    result = _patch(nfo, _rename(FacetKind.STUDIO, "旧", "新"))
    assert result == nfo.replace("  <studio>旧</studio>\n</movie>", "  <studio>新</studio>\n</movie>")


def test_tag_template_follows_config_and_empty_template_skips_tags() -> None:
    nfo = "<movie>\n  <tag>Studio=旧</tag>\n  <tag>片商:旧</tag>\n</movie>\n"
    custom = _cfg(tags={"studio": {"element": "tag", "template": "Studio={value}"}})
    assert _patch(nfo, _rename(FacetKind.STUDIO, "旧", "新"), options=custom) == (
        "<movie>\n  <tag>Studio=新</tag>\n  <tag>片商:旧</tag>\n</movie>\n"
    )
    off = _cfg(tags={"studio": {"element": "none", "template": ""}})
    assert _patch(nfo, _rename(FacetKind.STUDIO, "旧", "新"), options=off) == nfo


def test_genre_tags_are_renamed_by_key_and_collapse_per_element() -> None:
    """影片类型标签: 默认写法 ``{value}`` 同时写 genre 与 tag; 写法只差标点或繁简的命中, 同元素重复只留第一个."""
    nfo = (
        "<movie>\n"
        "  <genre>3P、4P</genre>\n  <genre>剧情</genre>\n  <genre>3P・4P</genre>\n"
        "  <tag>3P、4P</tag>\n  <tag>4時間以上作品</tag>\n  <tag>片商:3P、4P</tag>\n"
        "</movie>\n"
    )
    result = _patch(nfo, _rename(FacetKind.TAG, "3P、4P", "3P・4P"), _rename(FacetKind.TAG, "4时间以上作品", "长时间"))
    assert result == (
        "<movie>\n"
        "  <genre>3P・4P</genre>\n  <genre>剧情</genre>\n"
        "  <tag>3P・4P</tag>\n  <tag>长时间</tag>\n  <tag>片商:3P、4P</tag>\n"
        "</movie>\n"
    )


def test_genre_tag_template_follows_config() -> None:
    nfo = "<movie>\n  <genre>类型=旧</genre>\n  <genre>旧</genre>\n</movie>\n"
    custom = _cfg(tags={"genres": {"element": "genre", "template": "类型={value}"}})
    assert _patch(nfo, _rename(FacetKind.TAG, "旧", "新"), options=custom) == (
        "<movie>\n  <genre>类型=新</genre>\n  <genre>旧</genre>\n</movie>\n"
    )
    off = _cfg(tags={"genres": {"element": "none", "template": ""}})
    assert _patch(nfo, _rename(FacetKind.TAG, "旧", "新"), options=off) == nfo


def test_tag_split_writes_extra_names_after_the_new_name_per_element() -> None:
    """拼坏的 OL·4P 拆成 OL 与 3P・4P: 每个写着它的元素里新名后紧跟其余名字, 已有的不重复写."""
    nfo = (
        "<movie>\n"
        "  <genre>ハイビジョン</genre>\n  <genre>OL·4P</genre>\n  <genre>单体作品</genre>\n"
        "  <tag>OL·4P</tag>\n  <tag>3P・4P</tag>\n  <tag>中文字幕</tag>\n"
        "</movie>\n"
    )
    rename = FacetRename(kind=FacetKind.TAG, old="OL·4P", new="OL", extra=["3P・4P"])
    result = _patch(nfo, rename)
    assert result == (
        "<movie>\n"
        "  <genre>ハイビジョン</genre>\n  <genre>OL</genre>\n  <genre>3P・4P</genre>\n  <genre>单体作品</genre>\n"
        "  <tag>OL</tag>\n  <tag>3P・4P</tag>\n  <tag>中文字幕</tag>\n"
        "</movie>\n"
    )
    assert _patch(result, rename) == result


def test_tag_split_inline_and_crlf() -> None:
    nfo = "<movie>\r\n  <tag>OL·4P</tag>\r\n</movie>\r\n"
    result = _patch(nfo, FacetRename(kind=FacetKind.TAG, old="OL·4P", new="OL", extra=["3P・4P", "4K"]))
    assert result == "<movie>\r\n  <tag>OL</tag>\r\n  <tag>3P・4P</tag>\r\n  <tag>4K</tag>\r\n</movie>\r\n"
    inline = "<movie><genre>OL·4P</genre></movie>"
    assert _patch(inline, FacetRename(kind=FacetKind.TAG, old="OL·4P", new="OL", extra=["3P・4P"])) == (
        "<movie><genre>OL</genre><genre>3P・4P</genre></movie>"
    )


def test_tag_removal_drops_only_matching_tag_elements() -> None:
    """新名为空表示删除: 只删影片类型标签里命中的元素, 其它写法 (片商标签、简介里的文字) 不碰."""
    nfo = (
        "<movie>\n"
        "  <plot>50％OFFセール第7弾</plot>\n"
        "  <genre>50％OFFセール第7弾</genre>\n  <genre>剧情</genre>\n"
        "  <tag>50％OFFセール第7弾</tag>\n  <tag>中文字幕</tag>\n"
        "</movie>\n"
    )
    removal = FacetRename(kind=FacetKind.TAG, old="50％OFFセール第7弾", new="")
    result = _patch(nfo, removal)
    assert (
        result == "<movie>\n  <plot>50％OFFセール第7弾</plot>\n  <genre>剧情</genre>\n  <tag>中文字幕</tag>\n</movie>\n"
    )
    assert _patch(result, removal) == result


def test_renames_apply_in_order() -> None:
    nfo = "<movie>\n  <studio>甲</studio>\n</movie>\n"
    result = _patch(nfo, _rename(FacetKind.STUDIO, "甲", "乙"), _rename(FacetKind.STUDIO, "乙", "丙"))
    assert result == "<movie>\n  <studio>丙</studio>\n</movie>\n"


def test_unchanged_reports_unchanged() -> None:
    result = rename_facets_in_text(NFO, [_rename(FacetKind.STUDIO, "没有", "X")], _cfg())
    assert result.outcome is PatchOutcome.UNCHANGED and result.text == NFO


@pytest.mark.asyncio
@pytest.mark.parametrize("bom", [False, True])
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
async def test_file_patch_keeps_bom_and_newlines(tmp_path: Path, bom: bool, newline: str) -> None:
    video = tmp_path / "ABC-123.mp4"
    nfo = tmp_path / "ABC-123.nfo"
    body = f"<movie>\n  <studio>{OLD_STUDIO}</studio>\n</movie>\n".replace("\n", newline)
    nfo.write_bytes((b"\xef\xbb\xbf" if bom else b"") + body.encode())

    result = await patch_nfo_facet_renames(
        video, renames=[_rename(FacetKind.STUDIO, OLD_STUDIO, NEW_STUDIO)], options=_cfg(), library_root=tmp_path
    )

    assert result.outcome is FileMarksNfoOutcome.CHANGED
    assert nfo.read_bytes() == (b"\xef\xbb\xbf" if bom else b"") + body.replace(OLD_STUDIO, NEW_STUDIO).encode()


@pytest.mark.asyncio
async def test_file_unchanged_does_not_rewrite_or_backup(tmp_path: Path) -> None:
    video = tmp_path / "ABC-123.mp4"
    nfo = tmp_path / "ABC-123.nfo"
    nfo.write_text(NFO, encoding="utf-8")
    before = nfo.stat().st_mtime_ns

    result = await patch_nfo_facet_renames(
        video,
        renames=[_rename(FacetKind.STUDIO, "没有", "X")],
        options=_cfg(backup_existing=True),
        library_root=tmp_path,
    )

    assert result.outcome is FileMarksNfoOutcome.UNCHANGED
    assert nfo.stat().st_mtime_ns == before
    assert not list(tmp_path.glob("*.bak"))


@pytest.mark.asyncio
async def test_file_patch_backs_up_once_when_configured(tmp_path: Path) -> None:
    video = tmp_path / "ABC-123.mp4"
    nfo = tmp_path / "ABC-123.nfo"
    nfo.write_text(NFO, encoding="utf-8")

    result = await patch_nfo_facet_renames(
        video,
        renames=[_rename(FacetKind.STUDIO, OLD_STUDIO, NEW_STUDIO)],
        options=_cfg(backup_existing=True),
        library_root=tmp_path,
    )

    assert result.outcome is FileMarksNfoOutcome.CHANGED
    backups = list(tmp_path.glob("*.bak"))
    assert len(backups) == 1 and backups[0].read_text(encoding="utf-8") == NFO


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("setup", "outcome"),
    [
        pytest.param(lambda folder: None, FileMarksNfoOutcome.NO_NFO, id="没有 NFO"),
        pytest.param(
            lambda folder: (folder / "ABC-123.nfo").write_bytes(b"\xff\xfe\x00"),
            FileMarksNfoOutcome.FAILED,
            id="非 UTF-8",
        ),
        pytest.param(
            lambda folder: (folder / "ABC-123.nfo").write_text("<movie>\n<studio>旧</studio>\n", encoding="utf-8"),
            FileMarksNfoOutcome.CHANGED,
            id="根没闭合也能改名",
        ),
    ],
)
async def test_file_patch_outcomes(
    tmp_path: Path, setup: Callable[[Path], object], outcome: FileMarksNfoOutcome
) -> None:
    setup(tmp_path)
    result = await patch_nfo_facet_renames(
        tmp_path / "ABC-123.mp4",
        renames=[_rename(FacetKind.STUDIO, "旧", "新")],
        options=_cfg(),
        library_root=tmp_path,
    )
    assert result.outcome is outcome


@pytest.mark.asyncio
async def test_file_patch_in_test_mode_is_journaled(tmp_path: Path, test_mode_journal: ChangeJournal) -> None:
    video = tmp_path / "lib" / "ABC-123.mp4"
    video.parent.mkdir()
    nfo = video.with_suffix(".nfo")
    nfo.write_text(NFO, encoding="utf-8")

    result = await patch_nfo_facet_renames(
        video,
        renames=[_rename(FacetKind.STUDIO, OLD_STUDIO, NEW_STUDIO)],
        options=_cfg(backup_existing=True),
        library_root=video.parent,
    )

    assert result.outcome is FileMarksNfoOutcome.CHANGED
    assert NEW_STUDIO in nfo.read_text(encoding="utf-8")
    assert test_mode_journal.effective_entries()
    assert not list(video.parent.glob("*.tmp"))


@pytest.mark.parametrize(
    ("genre", "rename", "expected"),
    [
        pytest.param("VR専用", ("ＶＲ専用", "ＶＲ专用"), "VR専用", id="VR 固定写法不动"),
        pytest.param("ＶＲ専用", ("ＶＲ専用", "ＶＲ专用"), "ＶＲ専用", id="全角 VR 写法也不动"),
        pytest.param("中出し", ("中出し", "内射"), "内射", id="普通标签照改"),
    ],
)
def test_tag_rename_never_touches_vr_spellings(genre: str, rename: tuple[str, str], expected: str) -> None:
    text = f"<movie>\n  <genre>{genre}</genre>\n</movie>\n"

    patched = _patch(text, _rename(FacetKind.TAG, *rename))

    assert f"<genre>{expected}</genre>" in patched


# ---- (Q37) 按实体不按比对键: 同键的另一个实体不能挡住加回, 也不能被连带改掉


@pytest.mark.parametrize("name", ["3P、4P", "3P・4P"])
def test_add_back_is_not_blocked_by_another_entity_with_the_same_key(name: str) -> None:
    """撤销合并: 两个实体比对键相同, NFO 里已有其中一个, 另一个照样加回."""
    other = "3P・4P" if name == "3P、4P" else "3P、4P"
    nfo = f"<movie>\n  <genre>{other}</genre>\n</movie>\n"
    rendered = f"<movie>\n  <genre>{other}</genre>\n  <genre>{name}</genre>\n</movie>\n"
    add = _rename(FacetKind.TAG, "", name)
    keep = {FacetKind.TAG: {other, name}}
    result = rename_facets_in_text(nfo, [add], _cfg(), keep, rendered).text
    assert result == f"<movie>\n  <genre>{other}</genre>\n  <genre>{name}</genre>\n</movie>\n"
    assert rename_facets_in_text(result, [add], _cfg(), keep, rendered).outcome is PatchOutcome.UNCHANGED


def test_add_back_skips_a_spelling_variant_the_film_does_not_hold() -> None:
    nfo = "<movie>\n  <genre>3P、4P</genre>\n</movie>\n"
    rendered = "<movie>\n  <genre>3P・4P</genre>\n</movie>\n"
    keep = {FacetKind.TAG: {"3P・4P"}}
    result = rename_facets_in_text(nfo, [_rename(FacetKind.TAG, "", "3P・4P")], _cfg(), keep, rendered)
    assert result.outcome is PatchOutcome.UNCHANGED


def test_split_back_writes_every_entity_even_when_keys_are_equal() -> None:
    """撤销合并: 一个名字拆回两个比对键相同的实体, 两个都写出."""
    nfo = "<movie>\n  <genre>3P4P合</genre>\n</movie>\n"
    rename = FacetRename(kind=FacetKind.TAG, old="3P4P合", new="3P、4P", extra=["3P・4P"])
    keep = {FacetKind.TAG: {"3P、4P", "3P・4P"}}
    result = rename_facets_in_text(nfo, [rename], _cfg(), keep).text
    assert result == "<movie>\n  <genre>3P、4P</genre>\n  <genre>3P・4P</genre>\n</movie>\n"
    assert rename_facets_in_text(result, [rename], _cfg(), keep).text == result


def test_split_back_from_a_name_with_the_same_key() -> None:
    nfo = "<movie>\n  <genre>3P·4P</genre>\n</movie>\n"
    rename = FacetRename(kind=FacetKind.TAG, old="3P·4P", new="3P、4P", extra=["3P・4P"])
    keep = {FacetKind.TAG: {"3P、4P", "3P・4P"}}
    result = rename_facets_in_text(nfo, [rename], _cfg(), keep).text
    assert result == "<movie>\n  <genre>3P、4P</genre>\n  <genre>3P・4P</genre>\n</movie>\n"


@pytest.mark.parametrize("new", ["字幕版", ""])
def test_renaming_a_tag_leaves_the_subtitle_mark_and_other_held_names(new: str) -> None:
    nfo = "<movie>\n  <tag>中文字幕</tag>\n  <tag>3P、4P</tag>\n  <tag>3P・4P</tag>\n</movie>\n"
    keep = {FacetKind.TAG: {"中文字幕", "3P、4P"}}
    renames = [_rename(FacetKind.TAG, "3P・4P", new)]
    result = rename_facets_in_text(nfo, renames, _cfg(), keep).text
    assert "<tag>中文字幕</tag>" in result and "<tag>3P、4P</tag>" in result and "3P・4P" not in result
