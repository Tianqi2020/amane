"""测试 NFO 附属文件生成"""

import xml.etree.ElementTree as ET
from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from amane.config import NfoConfig, NfoTagRule
from amane.db.models import Metadata
from amane.enums import NfoTagCategory, NfoTagElement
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
    """未传 options 时: 影片类型两种元素都写, 片商额外写成 <tag>, 写 <set> 与 <mpaa>, 不写 <lockdata>."""
    nfo_path = tmp_path / "MIDV-123.nfo"
    assert await write_nfo(metadata, nfo_path) is True

    root = ET.fromstring(nfo_path.read_text(encoding="utf-8"))
    assert [e.text for e in root.findall("tag")] == ["Drama", "Romance", "片商:Studio X"]
    assert [e.text for e in root.findall("genre")] == ["Drama", "Romance"]
    assert root.findtext("studio") == "Studio X"
    assert root.findtext("set/name") == "Series Y"
    assert root.findtext("mpaa") == "JP-18+"
    assert root.find("lockdata") is None


ELEMENTS = [NfoTagElement.BOTH, NfoTagElement.GENRE, NfoTagElement.TAG, NfoTagElement.NONE]
# 各类别的写入参数与默认写法下的标签文本 (类别, write_nfo 的关键字入参, 期望文本)
CATEGORY_CASES: list[tuple[NfoTagCategory, dict[str, object], str]] = [
    (NfoTagCategory.GENRES, {}, "Drama"),
    (NfoTagCategory.STUDIO, {}, "片商:Studio X"),
    (NfoTagCategory.PUBLISHER, {}, "发行商:Pub Z"),
    (NfoTagCategory.DEFINITION, {"definition_label": "1080P"}, "分辨率:1080P"),
    (NfoTagCategory.FRAME_RATE, {"frame_rate_label": "60fps"}, "帧率:60fps"),
    (NfoTagCategory.SUBTITLE, {"has_subtitle": True}, "中文字幕"),
]


def _only(category: NfoTagCategory, element: NfoTagElement, template: str | None = None) -> NfoConfig:
    """只有 ``category`` 写入 (其余类别都不写)."""
    tags = {c: {"element": "none", "template": r.template} for c, r in NfoConfig().tags.items()}
    tags[category] = {"element": element.value, "template": template or NfoConfig().tags[category].template}
    return NfoConfig.model_validate({"tags": tags})


@pytest.mark.parametrize("element", ELEMENTS)
@pytest.mark.parametrize(("category", "kwargs", "text"), CATEGORY_CASES, ids=[c[0].value for c in CATEGORY_CASES])
@pytest.mark.asyncio(loop_scope="function")
async def test_write_nfo_tag_category_by_element(
    tmp_path: Path, category: NfoTagCategory, kwargs: dict[str, object], text: str, element: NfoTagElement
) -> None:
    meta = Metadata(number="A-1", title="T", tags=["Drama"], studio="Studio X", publisher="Pub Z")
    nfo_path = tmp_path / "A-1.nfo"
    assert await write_nfo(meta, nfo_path, _only(category, element), **kwargs) is True  # type: ignore[arg-type]

    root = ET.fromstring(nfo_path.read_text(encoding="utf-8"))
    assert [e.text for e in root.findall("tag")] == (
        [text] if element in (NfoTagElement.BOTH, NfoTagElement.TAG) else []
    )
    assert [e.text for e in root.findall("genre")] == (
        [text] if element in (NfoTagElement.BOTH, NfoTagElement.GENRE) else []
    )
    # 原有的 <studio> / <publisher> 元素与写入位置无关
    assert root.findtext("studio") == "Studio X"
    assert root.findtext("publisher") == "Pub Z"


# (名称, 配置, write_nfo 入参, metadata.tags, 期望 <tag>, 期望 <genre>)
TAG_CASES: list[tuple[str, NfoConfig, dict[str, object], list[str], list[str], list[str]]] = [
    ("无字幕不写字幕标签", NfoConfig(), {}, ["A"], ["A", "片商:S"], ["A"]),
    ("有字幕追加在片商之后", NfoConfig(), {"has_subtitle": True}, ["A"], ["A", "片商:S", "中文字幕"], ["A"]),
    (
        "metadata.tags 已含同文本: 同一元素内只写一次",
        NfoConfig(),
        {"has_subtitle": True},
        ["中文字幕", "A"],
        ["中文字幕", "A", "片商:S"],
        ["中文字幕", "A"],
    ),
    ("没有值的类别不写", NfoConfig(), {"definition_label": None, "frame_rate_label": None}, [], ["片商:S"], []),
    (
        "分辨率与帧率都写",
        NfoConfig(),
        {"definition_label": "2160P", "frame_rate_label": "30fps"},
        [],
        ["片商:S", "分辨率:2160P", "帧率:30fps"],
        [],
    ),
    (
        "模板为空不写",
        NfoConfig.model_validate({"tags": {"studio": {"element": "tag", "template": "  "}}}),
        {},
        ["A"],
        ["A"],
        ["A"],
    ),
    (
        "自定义写法按 XML 转义",
        NfoConfig.model_validate({"tags": {"studio": {"element": "genre", "template": "厂 & {value}"}}}),
        {},
        [],
        [],
        ["厂 & S"],
    ),
    (
        "影片类型改写法",
        NfoConfig.model_validate({"tags": {"genres": {"element": "genre", "template": "类型:{value}"}}}),
        {},
        ["A"],
        ["片商:S"],
        ["类型:A"],
    ),
]


@pytest.mark.parametrize(
    ("name", "options", "kwargs", "tags", "want_tags", "want_genres"), TAG_CASES, ids=[c[0] for c in TAG_CASES]
)
@pytest.mark.asyncio(loop_scope="function")
async def test_write_nfo_tags(
    tmp_path: Path,
    name: str,
    options: NfoConfig,
    kwargs: dict[str, object],
    tags: list[str],
    want_tags: list[str],
    want_genres: list[str],
) -> None:
    nfo_path = tmp_path / "A-1.nfo"
    meta = Metadata(number="A-1", title="T", tags=tags, studio="S")
    assert await write_nfo(meta, nfo_path, options, **kwargs) is True  # type: ignore[arg-type]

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


@pytest.mark.parametrize(
    "payload",
    [
        {"write_set": "maybe"},
        {"tag_elements": "keywords"},
        {"tags": {"genres": {"element": "keywords", "template": "{value}"}}},
        {"tags": {"genres": {"template": "{value}"}}},
        {"tags": {"studio": {"element": "tag", "template": "片商"}}},
        {"tags": {"studio": {"element": "tag", "template": "{value}{value}"}}},
        {"tags": {"definition": {"element": "tag", "template": "分辨率:"}}},
        {"tags": {"subtitle": {"element": "tag", "template": "{definition}"}}},
        {"tags": "genre"},
    ],
)
def test_nfo_config_rejects_invalid_values(payload: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        NfoConfig.model_validate(payload)


@pytest.mark.parametrize(
    ("payload", "category"),
    [
        ({"tags": {"studio": {"element": "tag", "template": "片商"}}}, "studio"),
        ({"tags": {"frame_rate": {"element": "none", "template": "{value}{value}"}}}, "frame_rate"),
        ({"tags": {"subtitle": {"element": "tag", "template": "字幕 {lang}"}}}, "subtitle"),
    ],
)
def test_nfo_config_template_errors_name_the_category(payload: dict[str, object], category: str) -> None:
    with pytest.raises(ValidationError, match=category):
        NfoConfig.model_validate(payload)


def test_nfo_config_tags_complete_defaults_and_drop_unknown() -> None:
    config = NfoConfig.model_validate(
        {"tags": {"studio": {"element": "genre", "template": "厂:{value}"}, "unknown": {"element": "tag"}}}
    )
    assert list(config.tags) == list(NfoTagCategory)
    assert config.tags[NfoTagCategory.STUDIO].element is NfoTagElement.GENRE
    assert config.tags[NfoTagCategory.STUDIO].template == "厂:{value}"
    assert config.tags[NfoTagCategory.PUBLISHER].template == "发行商:{value}"
    # 模板两侧空白被去掉; 空模板与 none 都表示不写
    assert (
        NfoConfig.model_validate({"tags": {"studio": {"element": "tag", "template": " a{value} "}}})
        .tags[NfoTagCategory.STUDIO]
        .template
        == "a{value}"
    )
    assert not NfoTagRule(element=NfoTagElement.TAG, template="  ").active
    assert not NfoTagRule(element=NfoTagElement.NONE, template="{value}").active
    assert NfoTagRule(element=NfoTagElement.GENRE, template="{value}").active


@pytest.mark.parametrize(
    ("payload", "genres_element", "genres_template"),
    [
        ({"tag_elements": "genre"}, NfoTagElement.GENRE, "{value}"),
        ({"tag_elements": "none"}, NfoTagElement.NONE, "{value}"),
        # tags 里已显式给出 genres: 以它为准, 旧键丢弃
        (
            {"tag_elements": "genre", "tags": {"genres": {"element": "tag", "template": "类型:{value}"}}},
            NfoTagElement.TAG,
            "类型:{value}",
        ),
        # tags 里没有 genres: 旧值补进去, 其它类别不受影响
        (
            {"tag_elements": "tag", "tags": {"studio": {"element": "none", "template": "{value}"}}},
            NfoTagElement.TAG,
            "{value}",
        ),
    ],
)
def test_nfo_config_migrates_legacy_tag_elements(
    payload: dict[str, object], genres_element: NfoTagElement, genres_template: str
) -> None:
    config = NfoConfig.model_validate(payload)
    assert config.tags[NfoTagCategory.GENRES] == NfoTagRule(element=genres_element, template=genres_template)
    assert "tag_elements" not in config.model_dump(mode="json")
    # 保存后再读: 结果不变, 旧键不再出现
    assert NfoConfig.model_validate(config.model_dump(mode="json")) == config
    if "tags" in payload and "studio" in payload["tags"]:  # type: ignore[operator]
        assert config.tags[NfoTagCategory.STUDIO].element is NfoTagElement.NONE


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


@pytest.mark.asyncio(loop_scope="function")
async def test_write_nfo_skips_male_actors_by_default(tmp_path: Path, metadata: Metadata):
    """默认只写女演员与性别未知者, 男优不写."""
    from amane.enums import ActorGender

    nfo_path = tmp_path / "MIDV-123.nfo"
    metadata.actors = ["Actor A", "Actor B", "Actor C"]
    genders = {"Actor A": ActorGender.FEMALE, "Actor B": ActorGender.MALE}  # C 未入表 = 未知
    assert await write_nfo(metadata, nfo_path, actor_genders=genders)
    names = [e.text for e in ET.parse(nfo_path).getroot().iter("name")]
    assert "Actor A" in names
    assert "Actor C" in names
    assert "Actor B" not in names


@pytest.mark.asyncio(loop_scope="function")
async def test_write_nfo_male_actors_setting_true_writes_all(tmp_path: Path, metadata: Metadata):
    from amane.enums import ActorGender

    nfo_path = tmp_path / "MIDV-123.nfo"
    genders = {"Actor A": ActorGender.FEMALE, "Actor B": ActorGender.MALE}
    assert await write_nfo(metadata, nfo_path, NfoConfig(male_actors=True), actor_genders=genders)
    content = nfo_path.read_text(encoding="utf-8")
    assert "<name>Actor A</name>" in content
    assert "<name>Actor B</name>" in content


def test_nfo_config_male_actors_defaults_false():
    assert NfoConfig().male_actors is False


@pytest.mark.asyncio(loop_scope="function")
async def test_render_nfo_text_is_what_write_nfo_writes(tmp_path: Path) -> None:
    """(fork) ``render_nfo_text`` 与 ``write_nfo`` 落盘的是同一份文本 (弃置片 .data 包里的 NFO 依据它)."""
    from amane.media.nfo import render_nfo_text

    metadata = Metadata(
        number="ABC-123", title="标题", plot="简介", actors=["演员甲"], studio="片商甲", series="系列甲"
    )
    target = tmp_path / "ABC-123.nfo"

    assert await write_nfo(metadata, target) is True

    assert target.read_text(encoding="UTF-8") == render_nfo_text(metadata)
