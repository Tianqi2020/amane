"""旧 NFO 来源: 解析 MDCx 风格 NFO, 以及按视频路径定位旧 NFO (备份优先 / 多分集共用)."""

from pathlib import Path

import pytest

from amane.config import NfoConfig, NfoTagRule
from amane.crawlers.http import HttpClient
from amane.crawlers.models import SearchQuery
from amane.crawlers.sites.local_nfo import LocalNfoCrawler, find_legacy_nfo, parse_nfo
from amane.enums import NfoTagCategory, NfoTagElement

MDCX_NFO = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<movie>
  <plot><![CDATA[手动修改过的简介 & 第二句]]></plot>
  <outline>大纲</outline>
  <originalplot>原始简介</originalplot>
  <premiered>2021-03-05</premiered>
  <releasedate>2021-03-06</releasedate>
  <num>ABC-123</num>
  <title>ABC-123 中文标题</title>
  <originaltitle>ABC-123 日本語タイトル</originaltitle>
  <rating>8.6</rating>
  <criticrating>86</criticrating>
  <actor><name>演员甲</name><type>Actor</type><thumb>https://example.com/a.jpg</thumb></actor>
  <actor><name>演员乙</name><type>Actor</type></actor>
  <actor><name>演员甲</name><type>Actor</type></actor>
  <runtime>120分钟</runtime>
  <set><name>系列名</name></set>
  <maker>片商</maker>
  <label>厂牌</label>
  <tag>中文字幕</tag>
  <tag>巨乳</tag>
  <genre>巨乳</genre>
  <genre>单体作品</genre>
  <director>导演</director>
  <website>https://example.com/abc-123</website>
  <poster>ABC-123-poster.jpg</poster>
</movie>
"""


def test_parse_mdcx_nfo() -> None:
    meta = parse_nfo(MDCX_NFO.encode(), "ABC-123")
    assert meta is not None
    assert meta.title == "中文标题"
    assert meta.plot == "手动修改过的简介 & 第二句"
    assert meta.release == "2021-03-05"
    assert meta.runtime == 120
    assert [a.name for a in meta.actors] == ["演员甲", "演员乙"]
    # 文件属性标记 (中文字幕) 由整理按实际文件生成, 不从旧 NFO 导回.
    assert meta.tags == ["巨乳", "单体作品"]
    assert meta.series == "系列名"
    assert meta.studio == "片商"
    assert meta.publisher == "厂牌"
    assert meta.directors == ["导演"]
    assert meta.score == 8.6
    assert meta.source_url == "https://example.com/abc-123"
    # 图片由整理时只补缺保留在原处, 来源不输出本地文件名.
    assert meta.poster_urls == []


_GENERATED_BODY = (
    "<genre>MIDE</genre><genre>ハイビジョン</genre><genre>OL·4P</genre><genre>单体作品</genre>"
    "<genre>片商: MOODYZ</genre><genre>发行商: MOODYZ DIVA</genre>"
    "<tag>中文字幕</tag><tag>分辨率:1080P</tag><tag>帧率:60FPS</tag><tag>4K</tag>"
    "<tag>50％OFFセール第7弾</tag><tag>淫乱·ハード系·4P</tag><tag>3P・4P</tag>"
)


def test_parse_drops_generated_tags_and_splits_glued_ones() -> None:
    meta = parse_nfo(f"<movie>{_GENERATED_BODY}</movie>".encode(), "MIDE-907")
    assert meta is not None
    # 4K 是 DMM 的分类, 不是我们写的 (分辨率:{value}); 拼坏的 X·4P 拆回 X 与 3P・4P.
    assert meta.tags == ["4K", "淫乱·ハード系", "3P・4P", "ハイビジョン", "OL", "单体作品"]
    assert meta.studio == "MOODYZ"
    assert meta.publisher == "MOODYZ DIVA"


def test_parse_drops_number_prefix_with_digits() -> None:
    body = "<genre>116SHN</genre><genre>美腿</genre><genre>T28</genre>"
    meta = parse_nfo(f"<movie>{body}</movie>".encode(), "116SHN-040")
    assert meta is not None
    assert meta.tags == ["美腿", "T28"]
    meta = parse_nfo(f"<movie>{body}</movie>".encode(), "T28-595")
    assert meta is not None
    assert meta.tags == ["116SHN", "美腿"]


@pytest.mark.parametrize(
    ("template", "tag", "kept"),
    [
        ("[制作]{value}", "[制作]某片商", False),
        ("[制作]{value}", "片商:某片商", False),
        ("[制作]{value}", "巨乳", True),
    ],
)
def test_parse_uses_configured_templates(template: str, tag: str, kept: bool) -> None:
    rules = {
        NfoTagCategory.STUDIO: NfoTagRule(element=NfoTagElement.TAG, template=template),
        NfoTagCategory.GENRES: NfoTagRule(element=NfoTagElement.BOTH, template="{value}"),
    }
    # 当前设置里片商写法是 [制作]{value}; 旧 NFO 按默认写法 片商:{value} 的也要认.
    meta = parse_nfo(f"<movie><tag>{tag}</tag></movie>".encode(), "ABC-123", tag_rules=[rules, NfoConfig().tags])
    assert meta is not None
    assert (meta.tags == [tag]) is kept


@pytest.mark.parametrize(
    ("body", "expected_title"),
    [
        # 番号与标题之间的分隔符一并去掉.
        ("<title>abc-123 - 标题</title>", "标题"),
        # 更长番号的前缀不是本番号.
        ("<title>ABC-1234 标题</title>", "ABC-1234 标题"),
        ("<title>没有番号的标题</title>", "没有番号的标题"),
        # 只有番号时视为无标题, 改取 originaltitle.
        ("<title>ABC-123</title>", None),
        # 结尾的 ㊥ 连同前后空白一并去掉 (可能有多个); 只作用于结尾.
        ("<title>ABC-123 蒸れ蒸れ 木下ひまり ㊥</title>", "蒸れ蒸れ 木下ひまり"),
        ("<title>ABC-123 标题 ㊥ ㊥　</title>", "标题"),
        ("<title>ABC-123 标题㊥</title>", "标题"),
        ("<title>ABC-123 ㊥ 标题</title>", "㊥ 标题"),
        ("<title>ABC-123 ㊥</title>", None),
        ("<title>  </title><originaltitle>原标题</originaltitle>", "原标题"),
        ("", None),
    ],
)
def test_parse_title(body: str, expected_title: str | None) -> None:
    meta = parse_nfo(f"<movie>{body}</movie>".encode(), "ABC-123")
    assert meta is not None
    assert meta.title == expected_title


@pytest.mark.parametrize(
    ("body", "field", "expected"),
    [
        ("<series>系列</series><set><name>合集</name></set>", "series", "系列"),
        ("<studio>制作商</studio><maker>片商</maker>", "studio", "制作商"),
        ("<rating>abc</rating>", "score", None),
        ("<rating>0</rating>", "score", None),
        ("<runtime>未知</runtime>", "runtime", None),
        ("<releasedate>2020/1/2</releasedate>", "release", "2020-01-02"),
        ("<premiered>not a date</premiered>", "release", None),
        # 「标签名: 值」伪标签拆回字段, 文件属性与番号前缀标记丢弃, 未知标签名原样保留.
        (
            "<genre>ABC</genre><genre>巨乳</genre><genre>片商: 某片商</genre><genre>发行商：某发行</genre>"
            "<tag>分辨率:2160P</tag><tag>系列: 某系列</tag><tag>备注: 自定义</tag>",
            "tags",
            ["备注: 自定义", "巨乳"],
        ),
        ("<genre>片商: 某片商</genre>", "studio", "某片商"),
        ("<studio>元素优先</studio><genre>片商: 某片商</genre>", "studio", "元素优先"),
        ("<genre>发行: 某发行</genre>", "publisher", "某发行"),
        ("<tag>导演: 某导演</tag><director>某导演</director>", "directors", ["某导演"]),
        ("<genre>系列: 某系列</genre><set><name>合集</name></set>", "series", "某系列"),
        # <set> 与发行商相同时只是被当作合集的发行商, 不是系列.
        ("<genre>发行商: 某发行</genre><set><name>某发行</name></set>", "series", None),
        ("<label>某发行</label><set><name>某合集</name></set>", "series", "某合集"),
        # 标签名为空值时既不当字段也不留作标签.
        ("<genre>片商: </genre>", "studio", None),
        # 「中文译文 + 日文原文 + 署名」: 只留开头的中文段, 原文与署名都去掉; <br> 前后空白、转义与 CDATA 写法都认.
        (
            "<plot><![CDATA[机翻译文。<br>  <br>原文のあらすじです。<br>  <br>由 Google 提供翻译]]></plot>",
            "plot",
            "机翻译文。",
        ),
        (
            "<plot>机翻译文。&lt;br&gt;  &lt;br&gt;原文のあらすじです。&lt;br&gt;  &lt;br&gt;由 Google 提供翻译</plot>",
            "plot",
            "机翻译文。",
        ),
        ("<plot><![CDATA[机翻译文。<br><br>原文のあらすじです。]]></plot>", "plot", "机翻译文。"),
        # 开头就是日文 (没有译文): 保持原状 (只有一段时取该段原文).
        (
            "<plot><![CDATA[原文のあらすじです。<br>  <br>由 Google 提供翻译]]></plot>",
            "plot",
            "原文のあらすじです。",
        ),
        ("<plot>第一段&lt;br/&gt;第二段</plot>", "plot", "第一段\n第二段"),
        # 开头连续的中文段全部保留, 遇到第一段日文才停; 分段写法: 空白夹 <br>、<br> 夹换行、空行.
        ("<plot>中文一段&lt;br&gt;&lt;BR&gt;中文二段</plot>", "plot", "中文一段\n\n中文二段"),
        (
            "<plot><![CDATA[中文一段<br>  <br>中文二段<br>  <br>日本語の原文です。<br>  <br>由 Google 提供翻译]]></plot>",
            "plot",
            "中文一段\n\n中文二段",
        ),
        ("<plot><![CDATA[中文一段\n<br>\n<br>\n日本語の原文です。]]></plot>", "plot", "中文一段"),
        (
            "<plot><![CDATA[中文一段\n\n中文二段\n\n日本語の原文です。]]></plot>",
            "plot",
            "中文一段\n\n中文二段",
        ),
        # 中文里的片假名人名 / 拟声词不算日文: 译文整段保留, 日文原文被去掉.
        (
            "<plot><![CDATA[丈夫被シュウ强行带走, 传来ダスッ的闷响。<br>  <br>夫は連れ去られ、ダスッという音がした。<br>  <br>由 Google 提供翻译]]></plot>",
            "plot",
            "丈夫被シュウ强行带走, 传来ダスッ的闷响。",
        ),
        ("<plot><![CDATA[<br>由 Google 提供翻译]]></plot><outline>大纲</outline>", "plot", None),
        # 多段都含假名时无从分辨原文, 原样保留各段.
        ("<plot><![CDATA[あ<br><br>い]]></plot>", "plot", "あ\n\nい"),
        # 未转义的 & 按字面字符读入, 已转义的实体照常解码.
        ("<title>A & B &amp; C &#169;</title>", "title", "A & B & C ©"),
        ("<website>https://example.com/?a=1&b=2</website>", "source_url", "https://example.com/?a=1&b=2"),
        (
            "<website>https://example.com/?a=1\\u0026b=2</website>",
            "source_url",
            "https://example.com/?a=1&b=2",
        ),
    ],
)
def test_parse_fallbacks_and_invalid_values(body: str, field: str, expected: object) -> None:
    meta = parse_nfo(f"<movie>{body}</movie>".encode(), "ABC-123")
    assert meta is not None
    assert meta.model_dump()[field] == expected


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"not xml",
        b"<movie><title>unclosed</movie>",
        b"<tvshow><title>x</title></tvshow>",
    ],
)
def test_parse_rejects_invalid(content: bytes) -> None:
    assert parse_nfo(content, "ABC-123") is None


def test_parse_emby_saved_nfo_with_bom() -> None:
    """Emby 回写过的 NFO: 带 BOM、<lockdata>、空 <outline/> 与 <fileinfo>, 仍按条目字段读取."""
    content = (
        '\ufeff<?xml version="1.0" encoding="utf-8" standalone="yes"?>\n'
        "<movie><outline /><lockdata>true</lockdata><title>ABC-123 标题</title>"
        "<fileinfo><streamdetails><video><duration>59</duration></video></streamdetails></fileinfo>"
        "<runtime>60</runtime><num>ABC-123</num></movie>"
    ).encode()
    meta = parse_nfo(content, "ABC-123")
    assert meta is not None
    assert (meta.title, meta.runtime, meta.plot) == ("标题", 60, None)


def _write(path: Path, num: str) -> None:
    path.write_text(f"<movie><num>{num}</num><title>标题</title></movie>", encoding="utf-8")


@pytest.mark.parametrize(
    ("files", "video", "expected"),
    [
        # 同名备份优先于同名 NFO: 备份才是最早的原件.
        ({"ABC-123.nfo": "ABC-123", "ABC-123.nfo.bak": "ABC-123"}, "ABC-123.mp4", "ABC-123.nfo.bak"),
        ({"ABC-123.nfo": "ABC-123"}, "ABC-123.mp4", "ABC-123.nfo"),
        # 同名文件不校验 <num>: 旧 NFO 的番号本身可能写错.
        ({"ABC-123.nfo": "ABC-999"}, "ABC-123.mp4", "ABC-123.nfo"),
        # 多分集共用一份 NFO: 按 <num> 在同目录里找 (忽略大小写与分隔符), 备份优先.
        ({"ABC-123.nfo": "abc123"}, "ABC-123-CD1.mp4", "ABC-123.nfo"),
        ({"ABC-123.nfo": "ABC-123", "ABC-123.nfo.bak": "ABC-123"}, "ABC-123-cd2.mp4", "ABC-123.nfo.bak"),
        # 同目录里别的番号、没有 <num> 的都不算.
        ({"XYZ-999.nfo": "XYZ-999", "movie.nfo": ""}, "ABC-123-CD1.mp4", None),
        ({}, "ABC-123.mp4", None),
    ],
)
@pytest.mark.asyncio
async def test_find_legacy_nfo(tmp_path: Path, files: dict[str, str], video: str, expected: str | None) -> None:
    for name, num in files.items():
        _write(tmp_path / name, num)
    (tmp_path / video).write_bytes(b"")

    found = await find_legacy_nfo(tmp_path / video, "ABC-123")

    if expected is None:
        assert found is None
    else:
        assert found is not None
        assert found.path.name == expected


@pytest.mark.asyncio
async def test_find_legacy_nfo_missing_directory(tmp_path: Path) -> None:
    assert await find_legacy_nfo(tmp_path / "gone" / "ABC-123.mp4", "ABC-123") is None


@pytest.mark.asyncio
async def test_crawler_fetch(tmp_path: Path, http_client: HttpClient) -> None:
    crawler = LocalNfoCrawler(client=http_client)
    video = tmp_path / "ABC-123.mp4"
    video.write_bytes(b"")
    (tmp_path / "ABC-123.nfo").write_text(MDCX_NFO, encoding="utf-8")

    # 无视频路径 (按番号刮削) 时本源不可用.
    assert await crawler.fetch(SearchQuery("ABC-123")) is None

    meta = await crawler.fetch(SearchQuery("ABC-123", str(video)))
    assert meta is not None
    assert meta.title == "中文标题"

    (tmp_path / "ABC-123.nfo").write_text("<movie><title>broken", encoding="utf-8")
    assert await crawler.fetch(SearchQuery("ABC-123", str(video))) is None


@pytest.mark.parametrize(
    "plot",
    [
        "中文一段<br>  <br>中文二段<br>  <br>日本語の原文です。<br>  <br>由 Google 提供翻译",
        "日本語の原文です。<br>  <br>由 Google 提供翻译",
        "丈夫被シュウ强行带走<br><br>夫は連れ去られた。",
    ],
)
def test_clean_plot_is_idempotent(plot: str) -> None:
    first = parse_nfo(f"<movie><plot><![CDATA[{plot}]]></plot></movie>".encode(), "ABC-123")
    assert first is not None
    second = parse_nfo(f"<movie><plot><![CDATA[{first.plot}]]></plot></movie>".encode(), "ABC-123")
    assert second is not None and second.plot == first.plot


@pytest.mark.parametrize(
    ("plot", "expected"),
    [
        # 日文在前、中文在后: 只留中文, 署名去掉.
        ("日本語の原文のあらすじです。<br>  <br>中文译文。<br>  <br>由 Google 提供翻译", "中文译文。"),
        # 中文夹在两段日文之间.
        ("日本語の一段目です。<br><br>中文译文。<br><br>日本語の二段目です。", "中文译文。"),
        # 多段中文都保留, 顺序不变.
        ("日本語の原文です。<br><br>中文一段<br><br>中文二段", "中文一段\n\n中文二段"),
        # 真实旧 NFO (SAME-113): 中文 + 配信声明在前, 日文在后; 声明由 strip_promo_boilerplate 去掉.
        (
            "在职业生涯中期加入公司。然而，经理介入了…！ *根据分发方式，内容可能会有所不同。 特辑 点击这里查看《ATTACKERS》，"
            "这里充满了最新作品和促销商品等精彩信息！<br>  <br>中途入社で男ばかりの部署に配属されたひまりは、先輩に恋をした。"
            "※ 配信方法によって収録内容が異なる場合があります。<br>  <br>由 Google 提供翻译",
            "在职业生涯中期加入公司。然而，经理介入了…！",
        ),
        # 全是日文: 一段取原文, 多段原样保留.
        ("日本語の原文です。<br>  <br>由 Google 提供翻译", "日本語の原文です。"),
        ("あ<br><br>い", "あ\n\nい"),
    ],
)
def test_clean_plot_keeps_only_non_japanese_paragraphs(plot: str, expected: str) -> None:
    meta = parse_nfo(f"<movie><plot><![CDATA[{plot}]]></plot></movie>".encode(), "ABC-123")
    assert meta is not None
    assert meta.plot == expected


def test_clean_plot_drops_standalone_headword_paragraphs() -> None:
    """只有「特集」之类栏目词的短段落不是正文 (旧 NFO 机翻拆出来的入口标题)."""
    plot = "中文译文。<br><br>特集<br><br>日本語の原文です。<br><br>由 Google 提供翻译"
    meta = parse_nfo(f"<movie><plot><![CDATA[{plot}]]></plot></movie>".encode(), "ABC-123")
    assert meta is not None and meta.plot == "中文译文。"
    only = parse_nfo("<movie><plot><![CDATA[特集]]></plot></movie>".encode(), "ABC-123")
    assert only is not None and only.plot == "特集"


@pytest.mark.asyncio
async def test_crawler_fetch_applies_configured_tag_rules(tmp_path: Path, http_client: HttpClient) -> None:
    """经爬虫来源读旧 NFO 时, 标签同样按当前与默认写法过滤."""
    custom = {
        NfoTagCategory.STUDIO: NfoTagRule(element=NfoTagElement.TAG, template="[制作]{value}"),
        NfoTagCategory.GENRES: NfoTagRule(element=NfoTagElement.BOTH, template="{value}"),
    }
    crawler = LocalNfoCrawler(client=http_client, tag_rules=[custom, NfoConfig().tags])
    video = tmp_path / "ABC-123.mp4"
    video.write_bytes(b"")
    (tmp_path / "ABC-123.nfo").write_text(
        "<movie><tag>[制作]某片商</tag><tag>中文字幕</tag><tag>巨乳</tag><tag>OL·4P</tag></movie>", encoding="utf-8"
    )

    meta = await crawler.fetch(SearchQuery("ABC-123", str(video)))

    assert meta is not None
    assert meta.tags == ["巨乳", "OL", "3P・4P"]


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", ["listing", "file"])
async def test_find_legacy_nfo_unreadable_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken: str) -> None:
    """(fork) 读不到不能记成「没有旧 NFO」."""
    name = "ABC-123.nfo" if broken == "file" else "other.nfo"
    (tmp_path / name).write_text("<movie><num>ABC-123</num></movie>", encoding="utf-8")

    def offline(_self: Path) -> object:
        raise PermissionError("offline")

    monkeypatch.setattr(Path, "iterdir" if broken == "listing" else "read_bytes", offline)
    with pytest.raises(OSError, match="offline"):
        await find_legacy_nfo(tmp_path / "ABC-123.mp4", "ABC-123")
