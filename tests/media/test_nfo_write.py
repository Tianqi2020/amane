"""测试 NFO 附属文件生成"""

import xml.etree.ElementTree as ET
from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from amane.config import NfoConfig
from amane.db.models import Metadata
from amane.enums import NfoTagElement
from amane.media import write_nfo

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def metadata() -> Metadata:
    return Metadata(
        number="MIDV-123",
        title="Test Title",
        actors=["Actor A", "Actor B"],
        studio="Studio X",
        release="2026-01-15",
        runtime=120,
        tags=["Drama", "Romance"],
        series="Series Y",
        scores={"javdb": 85.0},
        directors=["Director Z"],
    )


@pytest.mark.asyncio(loop_scope="function")
async def test_write_nfo_has_required_fields(tmp_path: Path, metadata: Metadata):
    nfo_path = tmp_path / "MIDV-123.nfo"
    ok = await write_nfo(metadata, nfo_path)
    assert ok is True
    assert nfo_path.exists()
    content = nfo_path.read_text(encoding="utf-8")
    assert "<title>MIDV-123 Test Title</title>" in content
    assert "<num>MIDV-123</num>" in content
    assert "<actor>" in content
    assert "<name>Actor A</name>" in content
    assert "<studio>Studio X</studio>" in content
    assert "<genre>Drama</genre>" in content
    assert "<director>Director Z</director>" in content
    assert "<rating>85.00</rating>" in content
    # 项目没有影评人评分来源, 不写 <criticrating>.
    assert "<criticrating>" not in content
    # 系列使用规范嵌套: <set><name>…</name></set>
    assert "<series>Series Y</series>" in content
    assert "<set>" in content
    assert "<name>Series Y</name>" in content


@pytest.mark.asyncio(loop_scope="function")
async def test_write_nfo_plot_is_plain_text(tmp_path: Path):
    """长文本按纯文本写出: 无 CDATA, HTML 转义, 非法字符剥离, 换行原样保留."""
    plot = "结尾 ]]> 之后 & <标签>\n\n第二段\x0b"
    nfo_path = tmp_path / "PLOT-1.nfo"

    assert await write_nfo(Metadata(number="PLOT-1", title="T", plot=plot), nfo_path) is True

    content = nfo_path.read_text(encoding="utf-8")
    assert "<![CDATA[" not in content
    assert "]]>" not in content
    assert "\x0b" not in content

    root = ET.fromstring(content)
    assert root.findtext("plot") == "结尾 ]]> 之后 & <标签>\n\n第二段"
    assert root.findtext("outline") == root.findtext("plot")


TITLE_CASES: list[tuple[str, str, str]] = [
    ("MIDV-123", "Test Title", "MIDV-123 Test Title"),
    # 来源标题自带番号前缀: 不再重复拼接, 番号统一为条目写法
    ("MIDV-123", "MIDV-123 Test Title", "MIDV-123 Test Title"),
    ("MIDV-123", "midv-123 Test Title", "MIDV-123 Test Title"),
    ("MIDV-123", "MIDV-123【限定】Test", "MIDV-123 【限定】Test"),
    ("MIDV-123", "MIDV-123", "MIDV-123"),
    ("MIDV-123", " MIDV-123   Test Title ", "MIDV-123 Test Title"),
    # 番号后紧跟字母数字: 不是该番号的前缀
    ("ABF-06", "ABF-062 別作品", "ABF-06 ABF-062 別作品"),
    # 清理后的标题仍要转义
    ("MIDV-123", "MIDV-123 A & B", "MIDV-123 A & B"),
]


@pytest.mark.parametrize(("number", "title", "expected"), TITLE_CASES)
@pytest.mark.asyncio(loop_scope="function")
async def test_write_nfo_title_keeps_number_once(tmp_path: Path, number: str, title: str, expected: str) -> None:
    nfo_path = tmp_path / f"{number}.nfo"

    assert await write_nfo(Metadata(number=number, title=title), nfo_path) is True

    root = ET.fromstring(nfo_path.read_text(encoding="utf-8"))
    assert [root.findtext(tag) for tag in ("title", "originaltitle", "sorttitle")] == [expected] * 3


@pytest.mark.asyncio(loop_scope="function")
async def test_write_nfo_defaults_keep_kodi_layout(tmp_path: Path, metadata: Metadata) -> None:
    """未传 options 时: 标签两种元素都写, 写 <set> 与 <mpaa>, 不写 <lockdata>."""
    nfo_path = tmp_path / "MIDV-123.nfo"
    assert await write_nfo(metadata, nfo_path) is True

    root = ET.fromstring(nfo_path.read_text(encoding="utf-8"))
    assert [e.text for e in root.findall("tag")] == ["Drama", "Romance"]
    assert [e.text for e in root.findall("genre")] == ["Drama", "Romance"]
    assert root.findtext("set/name") == "Series Y"
    assert root.findtext("mpaa") == "JP-18+"
    assert root.find("lockdata") is None


@pytest.mark.parametrize(
    ("mode", "tags", "genres"),
    [
        (NfoTagElement.BOTH, ["Drama", "Romance"], ["Drama", "Romance"]),
        (NfoTagElement.GENRE, [], ["Drama", "Romance"]),
        (NfoTagElement.TAG, ["Drama", "Romance"], []),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_write_nfo_tag_elements(
    tmp_path: Path, metadata: Metadata, mode: NfoTagElement, tags: list[str], genres: list[str]
) -> None:
    nfo_path = tmp_path / "MIDV-123.nfo"
    assert await write_nfo(metadata, nfo_path, NfoConfig(tag_elements=mode)) is True

    root = ET.fromstring(nfo_path.read_text(encoding="utf-8"))
    assert [e.text for e in root.findall("tag")] == tags
    assert [e.text for e in root.findall("genre")] == genres


SUBTITLE_TAG_CASES: list[tuple[NfoTagElement, bool, str, list[str], list[str], list[str]]] = [
    # (tag_elements, has_subtitle, subtitle_tag, metadata.tags, 期望 <tag>, 期望 <genre>)
    (NfoTagElement.BOTH, True, "中文字幕", ["A"], ["A", "中文字幕"], ["A", "中文字幕"]),
    (NfoTagElement.GENRE, True, "中文字幕", ["A"], [], ["A", "中文字幕"]),
    (NfoTagElement.TAG, True, "中文字幕", ["A"], ["A", "中文字幕"], []),
    # 无字幕不写
    (NfoTagElement.BOTH, False, "中文字幕", ["A"], ["A"], ["A"]),
    # subtitle_tag 为空不写 (构造时已 strip)
    (NfoTagElement.BOTH, True, "  ", ["A"], ["A"], ["A"]),
    # metadata.tags 已含同名: 不重复
    (NfoTagElement.BOTH, True, "中文字幕", ["中文字幕", "A"], ["中文字幕", "A"], ["中文字幕", "A"]),
    # 没有任何其它标签时也写
    (NfoTagElement.BOTH, True, "中文字幕", [], ["中文字幕"], ["中文字幕"]),
    # 自定义标签按 XML 转义
    (NfoTagElement.TAG, True, "字幕 & 中文", [], ["字幕 & 中文"], []),
]


@pytest.mark.parametrize(
    ("mode", "has_subtitle", "subtitle_tag", "tags", "want_tags", "want_genres"), SUBTITLE_TAG_CASES
)
@pytest.mark.asyncio(loop_scope="function")
async def test_write_nfo_subtitle_tag(
    tmp_path: Path,
    mode: NfoTagElement,
    has_subtitle: bool,
    subtitle_tag: str,
    tags: list[str],
    want_tags: list[str],
    want_genres: list[str],
) -> None:
    nfo_path = tmp_path / "MIDV-123.nfo"
    options = NfoConfig(tag_elements=mode, subtitle_tag=subtitle_tag)
    meta = Metadata(number="MIDV-123", title="T", tags=tags)
    assert await write_nfo(meta, nfo_path, options, has_subtitle=has_subtitle) is True

    root = ET.fromstring(nfo_path.read_text(encoding="utf-8"))
    assert [e.text for e in root.findall("tag")] == want_tags
    assert [e.text for e in root.findall("genre")] == want_genres
    assert meta.tags == tags  # 不改条目里的标签


@pytest.mark.asyncio(loop_scope="function")
async def test_write_nfo_emby_options(tmp_path: Path, metadata: Metadata) -> None:
    """关闭 <set> 时保留 <series>; 打开 lockdata; mpaa 留空不写."""
    nfo_path = tmp_path / "MIDV-123.nfo"
    options = NfoConfig(write_set=False, lockdata=True, mpaa="  ")
    assert await write_nfo(metadata, nfo_path, options) is True

    root = ET.fromstring(nfo_path.read_text(encoding="utf-8"))
    assert root.find("set") is None
    assert root.findtext("series") == "Series Y"
    assert root.findtext("lockdata") == "true"
    assert root.find("mpaa") is None


@pytest.mark.asyncio(loop_scope="function")
async def test_write_nfo_custom_mpaa_is_escaped(tmp_path: Path, metadata: Metadata) -> None:
    nfo_path = tmp_path / "MIDV-123.nfo"
    assert await write_nfo(metadata, nfo_path, NfoConfig(mpaa="R18+ & XXX")) is True

    root = ET.fromstring(nfo_path.read_text(encoding="utf-8"))
    assert root.findtext("mpaa") == "R18+ & XXX"


@pytest.mark.parametrize("payload", [{"tag_elements": "keywords"}, {"write_set": "maybe"}])
def test_nfo_config_rejects_invalid_values(payload: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        NfoConfig.model_validate(payload)


EXTERNAL_ID_CASES: list[tuple[dict[str, str], dict[str, str], list[str]]] = [
    # (external_ids, 期望写出的 元素名 -> 值, 不应出现的元素名)
    ({"dmm": "abc00001"}, {"dmmid": "abc00001"}, []),
    # 多语言来源的键带语言后缀: 元素名只取来源名, 不得出现未声明的命名空间前缀
    ({"r18dev:zh_cn": "1aiav001"}, {"r18devid": "1aiav001"}, ["r18dev:zh_cnid"]),
    # 同一来源多个语言: 只写第一个
    ({"r18dev:zh_cn": "a", "r18dev:en": "b"}, {"r18devid": "a"}, []),
    # 插件来源名含 XML 名称不允许的字符或以数字开头: 替换为下划线
    ({"my plugin/x": "v1", "1src": "v2"}, {"my_plugin_xid": "v1", "_1srcid": "v2"}, []),
    # 空来源名、空值: 不写
    ({"": "v", ":zh_cn": "v", "javbus": ""}, {}, ["id", "javbusid"]),
    # 值需要转义
    ({"javdb": "a&b<c>"}, {"javdbid": "a&b<c>"}, []),
]


@pytest.mark.parametrize(("external_ids", "expected", "absent"), EXTERNAL_ID_CASES)
@pytest.mark.asyncio(loop_scope="function")
async def test_write_nfo_external_ids_are_valid_xml(
    tmp_path: Path, external_ids: dict[str, str], expected: dict[str, str], absent: list[str]
) -> None:
    nfo_path = tmp_path / "EXT-1.nfo"
    assert await write_nfo(Metadata(number="EXT-1", title="T", external_ids=external_ids), nfo_path) is True

    # ElementTree 按命名空间解析, 与 Emby 的 XmlReader 一样拒绝未声明的前缀.
    root = ET.fromstring(nfo_path.read_text(encoding="utf-8"))
    written = {child.tag: child.text for child in root if child.tag.endswith("id")}
    assert written == expected
    for tag in absent:
        assert root.find(tag) is None
