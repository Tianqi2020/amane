"""駿河屋 (suruga-ya.jp) 商品页: 影片兜底来源 (第三段), 补标题 / 片商 / 发售日 / 出演者 / 简介 / 竖版封面.

站点是中古品店: 同一部片有多个商品 (新品 / 中古 / レンタル落ち / 数量限定版 / BD), 商品 ID 与番号无关, 必须先检索. 2026-12-15 实测:

- **出口**: 必须日本出口. 直连是 Cloudflare 质询 (HTTP 403, ``Cf-Mitigated: challenge``); 经日本出口可直接取到页面 (封面图床 ``cdn.suruga-ya.jp`` 直连可下).
  默认设置不写死代理 (与 dmm / mgstage / prestige 一样走全局代理), 用户要在站点设置里填日本 HTTP 代理.
- **年龄确认**: 请求带 cookie ``safe_search_option=3`` 即可 (不走确认表单), 与 mgstage ``adc=1`` 同一做法. 不带它, 检索不返回成人商品 (RCTD-072 检索 0 件).
- **检索**: ``/search?category=307&search_word=<无短横线番号>&adult_s=1&ck=true&inStock=On``. 番号必须去掉短横线 (带横线会被拆词模糊匹配);
  ``ck=true&inStock=On`` 必须带 (否则隐藏品切れ商品, RCTD-072 只有品切れ商品); ``category=307`` 是成人. 结果列表 (``div.item``) 没有品番,
  只有标题 / 商品 ID / 片商 / 品种, 要进详情页核对. 空结果页面写「検索結果は０件です」.
- **详情页质询** (2026-12-20 起): 详情页对直连回 Cloudflare JS 质询 (403, ``cf-mitigated: challenge``), 检索页仍可直连. 照 javlibrary 声明 ``needs_browser``:
  详情页走 ``client.get_html`` (浏览器后端链, 过盾拿到的 clearance 直连复用, 跨重启保留); 检索页仍直连. 浏览器链取到的页面没有商品信息表时
  (solver 不转发年龄 cookie) 再取一次 (复用 clearance 时带 cookie), 仍没有按取页失败处理, 不当成「站内没有」.
- **solver 与站点代理**: solver 在别的机器上时, 本机回环地址的站点代理 (``127.0.0.1``) 它够不着, 不传给它 (``solver_skips_loopback_proxy``), 由它用自己的出口; 本机引擎与直连检索照旧走站点代理.
- **状态码怪癖**: 检索页与详情页有时回 HTTP 404 但页面完整, 所以请求时 404 按成功取回 (``ok_statuses``), 靠内容判断有没有; 拦截页 (质询 403 / 封禁页) 仍冒泡 ``SourceError``.
- **详情页** ``/product/detail/<商品ID>`` (UTF-8): ``table.tbl_product_info`` 里 th / td 成对平铺 (管理番号 / メーカー / 発売日 / 定価 / 型番 / 出演 (一人一对) / カテゴリ);
  ``<h3>備考</h3>`` 之后的 ``p.note`` 是備考 (在表格之外); ``<title>`` 是「駿河屋 -【アダルト】<中古>标题 / 出演者（ＡＶ）」. 没有出演栏的商品
  (旧片常见) 按标题末尾取出演者 (``cast_from_title``).

型番核对: 站点把厂商品番加前缀区分商品. 去掉 ``R-`` (レンタル落ち) 与前导单个数字 (``9SSIS-001`` / ``7SOE-001`` / ``4CAWD-001``) 之后与查询番号 ``is_same_number`` 才收;
其它字母前缀 (``K9`` / ``TK`` / ``SD`` / ``G`` / ``D`` / ``TS-`` 等, 是别的商品) 一律拒收. 同一作品的多个商品合并成一条 (优先无前缀、带発売日与出演的);
同号不同作品 (ONED-001 有 S1 与 モンスター) 先用参照发售日 (``date_conflicts``) 剔除, 再用参照片商筛, 筛完正好一部才收, 否则 ``None``.

備考不一定是简介 (见 ``plot_from_note``): 实测 11 个商品是作品简介, 1 个是中古状态说明 (「※パッケージ・ディスク…」), 1 个是品种标注 (「インディーズアダルトDVD」); 只有识别为简介的才产出 ``plot``.

(fork) **检索页不经浏览器 / 过盾服务**: solver 的 ``request.get`` 不转发请求里的 cookie, 不带年龄 cookie 的检索会隐藏成人商品、返回 0 件;
  网址里也没有已知的替代参数. 检索页被质询时按取页失败 (``cloudflare_challenge``, 可重试); 页面写着有商品被セーフサーチ排除时同样按失败, 不记成「站内没有」.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date
from typing import Any, override
from urllib.parse import quote, urlencode

from parsel import Selector

from ...enums import MetadataField, SiteName
from ...net.connectivity import ConnectivityOutcome
from ...net.errors import FailureReason, SourceError, classify_block
from ...parsing.file_info import ContentType
from ...plugins.models import SourceTrait
from ..base import Crawler, CrawlerProfile
from ..host_gate import paced, site_interval
from ..http import capture_detail, capture_response
from ..models import FetchOptions, FilmActor, MediaMetadata, SearchQuery
from ..parsing import fold_studio, is_same_number
from .javdatabase import date_conflicts, reference_dates

HOST = "www.suruga-ya.jp"
_PRODUCT_TABLE = "tbl_product_info"
MIN_INTERVAL = 6.0
"""同一主机相邻请求的最小间隔 (秒)."""
MAX_DETAILS = 4
"""一部片最多打开的商品详情页数."""
COVER_CDN = "https://cdn.suruga-ya.jp"
AGE_COOKIE = {"safe_search_option": "3"}

_PRODUCT_ID = re.compile(r"/product/detail/(\d+)")
_SEARCH_WORD = re.compile(r"[^0-9A-Za-z]")
_TITLE_PREFIX = re.compile(r"^\s*駿河屋\s*-\s*(?:【[^】]*】)?\s*(?:<[^>]*>)?\s*")
_TITLE_SUFFIX = re.compile(r"\s*[（(]\s*ＡＶ\s*[）)]\s*$")
_RANK_PREFIX = re.compile(r"^\s*ランク[A-DＡ-Ｄ]\s*[)）]\s*")
_LEADING_BRACKET = re.compile(r"^\s*【([^】]*)】\s*")
_ANNOTATIONS = frozenset(
    {
        "数量限定",
        "アウトレット",
        "プレコレ",
        "初回限定",
        "初回生産限定",
        "初回限定版",
        "限定版",
        "特典付",
        "特典付き",
        "新品",
        "中古",
        "廉価版",
        "再販",
        "再版",
        "再発売",
    }
)
_REISSUE_MARKS = frozenset({"アウトレット", "廉価版", "再販", "再版", "再発売"})
"""标题开头方括号标注里表示再版类商品的字样: 这类商品页上的発売日是再版日期, 不是作品的发售日 (实测 7SOE-001 的「【アウトレット】」商品写 2012-09-20, 原版 2008-06-19)."""
_RELEASE = re.compile(r"^(\d{4})/(\d{1,2})/(\d{1,2})$")
_PAREN_TAIL = re.compile(r"\s*[（(][^）)]*[）)]\s*$")
_NAME_SEP = re.compile(r"[・、,，\s]+")
_PERSON_NAME = re.compile(r"[\u3041-\u3096\u30a1-\u30fa\u30fc\u4e00-\u9fff々ヶ]{2,10}")
"""标题末尾取人名时一个名字的样子: 只有平假名 / 片假名 / 汉字 (含长音、々、ヶ), 2–10 字."""
_TAIL_CAST_MAX = 6
_NOT_NAMES = frozenset(
    {
        "総集編",
        "ベスト",
        "傑作選",
        "完全版",
        "特別編",
        "前編",
        "後編",
        "上巻",
        "下巻",
        "完結編",
        "素人",
        "その他",
        "ほか",
        "他多数",
    }
)
"""常见的非人名标题尾巴 (形状像名字): 有一个就整段不当出演者."""
_ANNOTATED_TITLE = re.compile(r"数量限定|アウトレット|プレコレ|^\s*ランク[A-D]|限定版|特典付|廉価版|再販|再版")
_VIDEO_KISHU = re.compile(r"DVD|BRD|Blu-?ray", re.IGNORECASE)

#: 備考に商品の状態 / 付属品 / 特典を書いた文面に現れる語. 作品簡介 (あらすじ) には出ない.
_CONDITION_WORDS = (
    "動作に支障",
    "傷・汚れ",
    "傷み",
    "付属品",
    "特典",
    "ジャケット",
    "ディスクに",
    "ケースに",
    "レンタル落ち",
    "レンタルアップ",
    "中古商品",
    "封入",
    "未開封",
    "ランク",
    "梱包",
)
_PLOT_MIN_LENGTH = 30
"""これより短い備考 (品種の注記など) は簡介としない."""


@dataclass(frozen=True)
class SearchItem:
    product_id: str
    title: str
    brand: str
    kishu: str

    @property
    def annotated(self) -> bool:
        return _ANNOTATED_TITLE.search(self.title) is not None

    @property
    def rental(self) -> bool:
        return "レンタル" in self.kishu or self.product_id.startswith("7")

    @property
    def video(self) -> bool:
        return _VIDEO_KISHU.search(self.kishu) is not None

    @property
    def priority(self) -> tuple[bool, bool, bool, bool]:
        # 普通品 < 带标注的限定品, 在库品 < レンタル落ち, 影碟 < 其它品种, DVD < BD (BD 商品的型番常带前导数字).
        return (
            self.annotated,
            self.rental,
            not self.video,
            re.search(r"Blu|BRD", self.kishu, re.IGNORECASE) is not None,
        )


@dataclass
class Product:
    """详情页解析结果 (一个商品)."""

    product_id: str
    url: str
    model: str
    maker: str
    release: str | None
    """発売日; 再版类商品 (``reissue``) 的是再版日期, 解析时就不给."""
    title: str | None
    actors: list[str] = field(default_factory=list)
    plot: str | None = None
    reissue: bool = False
    has_cover: bool = False
    rank: int = 0
    """型番前缀的轻重 (0 无前缀 / 1 前导数字 / 2 R- / 3 R- 且前导数字), 越小越优先."""


def search_word(number: str) -> str | None:
    """番号 → 检索词 (去掉短横线与空白, 只留字母数字); 拆不出「字母 + 数字」返回 ``None``."""
    word = _SEARCH_WORD.sub("", unicodedata.normalize("NFKC", number))
    return word.upper() if re.search(r"[A-Za-z]", word) and re.search(r"\d", word) else None


def search_url(base_url: str, number: str) -> str | None:
    word = search_word(number)
    if word is None:
        return None
    query = urlencode(
        {"category": "307", "search_word": word, "adult_s": "1", "ck": "true", "inStock": "On"}, quote_via=quote
    )
    return f"{base_url}/search?{query}"


def product_url(base_url: str, product_id: str) -> str:
    return f"{base_url}/product/detail/{product_id}"


_HIDDEN_BY_SAFE_SEARCH = "セーフサーチによって"
"""(fork) 检索页按セーフサーチ排除了商品时的提示 (「セーフサーチによって19件の商品が除外されています」)."""


def parse_search(text: str) -> list[SearchItem] | None:
    """检索页 → 商品列表 (同一商品去重); 页面明说 0 件返回空列表, 看不出是检索结果页返回 ``None``.

    (fork) 页面写着成人商品被セーフサーチ排除 (年龄 cookie 没生效) 时抛 ``AGE_VERIFICATION``: 那个「0 件」不是「站内没有」.
    """
    if _HIDDEN_BY_SAFE_SEARCH in text:
        raise SourceError(FailureReason.AGE_VERIFICATION, detail="检索页隐藏了成人商品 (年龄 cookie 没生效)")
    selector = Selector(text)
    items: list[SearchItem] = []
    seen: set[str] = set()
    for node in selector.css("div.item"):
        href = node.css(".title a::attr(href)").get() or ""
        found = _PRODUCT_ID.search(href)
        if found is None or found.group(1) in seen:
            continue
        seen.add(found.group(1))
        brand = (node.css("p.brand::text").get() or "").strip().strip("[]").strip()
        kishu = " ".join(node.css("p.condition.background-kishu::text").getall())
        items.append(
            SearchItem(
                product_id=found.group(1),
                title=_squash(node.css("h3.product-name::text").get() or ""),
                brand=brand,
                kishu=_squash(kishu),
            )
        )
    if items:
        return items
    if "検索結果は０件です" in text or "検索結果は0件です" in text or selector.css("div.hit"):
        return []
    return None


def _squash(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def search_order(items: list[SearchItem]) -> list[list[SearchItem]]:
    """检索结果 → 打开顺序: 同片商同标题的商品归一组 (组内先打开普通在库品, 再 レンタル / 带标注的), 组与组之间也先普通品."""
    groups: dict[tuple[str, str], list[SearchItem]] = {}
    for item in items:
        key = (fold_studio(_PAREN_TAIL.sub("", item.brand)), clean_title(item.title, []) or item.title)
        groups.setdefault(key, []).append(item)
    ordered = [sorted(members, key=lambda m: m.priority) for members in groups.values()]
    return sorted(ordered, key=lambda members: members[0].priority)


def _strip_annotations(raw: str) -> str:
    """去掉站点的商品标注 (【数量限定】【アウトレット】【プレコレ】 / ランクB) 与末尾「（ＡＶ）」."""
    title = _squash(_TITLE_SUFFIX.sub("", raw))
    while True:
        rank = _RANK_PREFIX.match(title)
        if rank is not None:
            title = title[rank.end() :]
            continue
        bracket = _LEADING_BRACKET.match(title)
        if bracket is not None and bracket.group(1).strip() in _ANNOTATIONS:
            title = title[bracket.end() :]
            continue
        return title


def cast_from_title(raw: str) -> list[str]:
    """没有出演栏的商品页: 按站点「标题 / 出演者」的写法取末尾的名字; 有一段不像人名 (含数字、字母、符号, 长度不在 2–10, 或是常见的非人名词) 就整段不取.

    取出的名字只用于身份核对 (与别站的演员比对), 不像人名的末尾宁可不取: 取错会被当成演员冲突.
    """
    head, sep, tail = _strip_annotations(raw).rpartition(" / ")
    if not sep or not head.strip():
        return []
    names = [n for n in _NAME_SEP.split(tail) if n]
    if not names or len(names) > _TAIL_CAST_MAX or any(not _PERSON_NAME.fullmatch(n) or n in _NOT_NAMES for n in names):
        return []
    return list(dict.fromkeys(names))


def clean_title(raw: str, cast: list[str]) -> str | None:
    """商品标题 → 作品标题: 去掉站点的商品标注 / 末尾「 / 出演者」(只在与出演栏一致时)."""
    title = _strip_annotations(raw)
    head, sep, tail = title.rpartition(" / ")
    if sep and cast:
        names = [n for n in _NAME_SEP.split(tail) if n]
        if names and set(names) <= set(cast):
            title = head
    return title.strip() or None


def is_reissue(raw_title: str) -> bool:
    """商品标题 (去掉「駿河屋 -【アダルト】<中古>」之后, 清标注之前) 开头的方括号标注里有再版类字样."""
    title = _TITLE_SUFFIX.sub("", raw_title)
    while True:
        rank = _RANK_PREFIX.match(title)
        if rank is not None:
            title = title[rank.end() :]
            continue
        bracket = _LEADING_BRACKET.match(title)
        if bracket is None:
            return False
        if bracket.group(1).strip() in _REISSUE_MARKS:
            return True
        title = title[bracket.end() :]


def plot_from_note(note: str) -> str | None:
    """備考 → 作品简介; 是商品状态 / 付属品 / 特典 / 品种注记的返回 ``None`` (只留在快照里).

    判据 (依据 2026-12-15 的 13 个商品页, 见测试): 以「※」开头、含状态与特典用语 (``_CONDITION_WORDS``)、或不足 30 字 (如「インディーズアダルトDVD」) 的都不是简介.
    """
    text = _squash(note)
    if len(text) < _PLOT_MIN_LENGTH or text.startswith("※"):
        return None
    if any(word in text for word in _CONDITION_WORDS):
        return None
    return text


def model_rank(model: str, number: str) -> int | None:
    """型番 → 与查询番号同一部时的前缀轻重 (见 ``Product.rank``); 不是同一部 (别的字母前缀等) 返回 ``None``."""
    value = unicodedata.normalize("NFKC", model).strip().upper()
    rental = value.startswith("R-")
    stripped = value[2:] if rental else value
    if is_same_number(stripped, number):
        return 2 if rental else 0
    without_digit = re.sub(r"^\d(?=[A-Z])", "", stripped)
    if without_digit != stripped and is_same_number(without_digit, number):
        return 3 if rental else 1
    return None


def official_number(model: str, rank: int) -> str:
    """型番去掉 ``R-`` / 前导数字前缀后的厂商品番 (大写, 站点自己的写法, 如 ``SSIS-001``)."""
    value = unicodedata.normalize("NFKC", model).strip().upper()
    if rank & 2:
        value = value.removeprefix("R-")
    return re.sub(r"^\d(?=[A-Z])", "", value) if rank & 1 else value


def _cell_text(node: Any) -> str:
    return _squash(" ".join(node.css("*::text, ::text").getall()))


def parse_product(text: str, url: str) -> Product | None:
    """详情页 → 商品; 没有商品信息表 (不是商品页 / 页面不全) 或没有型番返回 ``None``. 型番与查询番号是否同一部由调用方核对."""
    selector = Selector(text)
    cells = selector.xpath("//table[contains(@class, 'tbl_product_info')]//*[self::th or self::td]")
    fields: dict[str, list[Any]] = {}
    label: str | None = None
    for cell in cells:
        if cell.root.tag == "th":
            label = _cell_text(cell)
            continue
        if label is not None:
            fields.setdefault(label, []).append(cell)
            label = None
    model = _cell_text(fields["型番"][0]) if "型番" in fields else ""
    found = _PRODUCT_ID.search(url)
    if not model or found is None:
        return None
    cast = [name for cell in fields.get("出演", []) if (name := _cell_text(cell)) and not name.startswith("(")]
    page_title = selector.css("title::text").get() or ""
    # <title> 没有「駿河屋 - 」前缀 (站点改版 / 拦截页 / 错误页) 就分不清哪部分是商品名, 不给标题 (不把站点名等当标题写进去)
    prefixed = _TITLE_PREFIX.match(page_title) is not None
    title_raw = _TITLE_PREFIX.sub("", page_title)
    if "出演" not in fields and prefixed:
        cast = cast_from_title(title_raw)
    release = None
    if "発売日" in fields and (m := _RELEASE.match(_cell_text(fields["発売日"][0]))):
        release = f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    note = selector.xpath(
        "string(//h3[normalize-space()='備考']/following-sibling::div[1]//p[contains(@class, 'note')])"
    ).get()
    reissue = is_reissue(title_raw)
    return Product(
        product_id=found.group(1),
        url=url,
        model=model,
        maker=_cell_text(fields["メーカー"][0]) if "メーカー" in fields else "",
        release=None if reissue else release,
        reissue=reissue,
        title=clean_title(title_raw, cast) if prefixed else None,
        actors=list(dict.fromkeys(cast)),
        plot=plot_from_note(note) if note else None,
        has_cover=cover_available(selector, found.group(1)),
    )


def cover_available(selector: Selector, product_id: str) -> bool:
    """页面自报的商品图 (ld+json ``image`` / ``og:image``) 是这个商品的封面才为真: ``og:image`` 可能是站点背景图 ``bgLogo`` (实测检索页都是), 此时不产出封面."""
    candidates = [selector.css('meta[property="og:image"]::attr(content)').get() or ""]
    for block in selector.css('script[type="application/ld+json"]::text').getall():
        try:
            data = json.loads(block)
        except ValueError:
            continue
        for entry in data if isinstance(data, list) else [data]:
            image = entry.get("image") if isinstance(entry, dict) else None
            if isinstance(image, str):
                candidates.append(image)
    return any(f"/game/{product_id}." in url and "bgLogo" not in url for url in candidates)


def cover_urls(product_id: str) -> list[str]:
    """封面候选: ``pics`` (较大) 在前, ``pics_light`` 备用; 竖版 (实测 361x512 / 726x1024)."""
    return [
        f"{COVER_CDN}/database/pics/game/{product_id}.jpg",
        f"{COVER_CDN}/database/pics_light/game/{product_id}.jpg",
    ]


def studio_key(maker: str) -> str:
    return fold_studio(_PAREN_TAIL.sub("", maker))


def studios_match(left: str, right: str) -> bool:
    a, b = studio_key(left), studio_key(right)
    return bool(a) and bool(b) and (a == b or a in b or b in a)


def choose_work(products: list[Product], references: list[date], reference_studio: str | None) -> list[Product] | None:
    """型番核对通过的商品 → 同一部作品的商品 (按优先顺序); 分不清是哪部返回 ``None``.

    先剔除发售日与参照差一年以上的; 剩下按片商分作品. 一部以上时用参照片商筛 (片商名在站点与参照之间写法不一, 只认折叠后相等或互相包含),
    筛完恰好一部才收; 没有参照片商时分不清就 ``None``.
    """
    kept = [p for p in products if not date_conflicts(p.release, references)]
    works: dict[str, list[Product]] = {}
    for product in kept:
        works.setdefault(studio_key(product.maker), []).append(product)
    if len(works) == 1:
        return next(iter(works.values()))
    if len(works) > 1 and reference_studio:
        matched = [group for group in works.values() if studios_match(group[0].maker, reference_studio)]
        if len(matched) == 1:
            return matched[0]
    return None


def merge_work(products: list[Product], cast_only: list[Product] | None = None) -> MediaMetadata:
    """同一作品的多个商品 → 一条元数据: 无前缀、带発売日与出演的优先, 缺的字段用其余商品补.

    ``cast_only``: (fork) 同型番同片商、发售日差一年以上的后出商品 (再版、出租下架品): 只在其余商品都没写出演时借出演,
    别的字段 (它们的発売日是后出商品自己的) 一律不取."""
    ordered = sorted(products, key=lambda p: (p.rank, p.release is None, not p.actors, not p.has_cover))
    best = ordered[0]

    def first(pick: Any) -> Any:
        return next((v for p in ordered if (v := pick(p))), None)

    cover = next((p for p in ordered if p.has_cover), None)
    return MediaMetadata(
        number=official_number(best.model, best.rank),
        title=first(lambda p: p.title),
        studio=first(lambda p: p.maker),
        release=first(lambda p: p.release),
        release_physical=first(lambda p: p.release),  # (fork) 实体商品页的発売日
        actors=[
            FilmActor(name=name)
            for name in (first(lambda p: p.actors) or next((p.actors for p in cast_only or [] if p.actors), []))
        ],
        plot=first(lambda p: p.plot),
        poster_urls=cover_urls(cover.product_id) if cover is not None else [],
        external_id=best.product_id,
        source_url=best.url,
    )


class SurugayaCrawler(Crawler):
    """兜底来源: 不进字段链, 只在第三段由引擎按需请求, 结果还要过身份核对才补空字段."""

    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.SURUGAYA,
            base_url="https://www.suruga-ya.jp",
            cookies=dict(AGE_COOKIE),
            traits=frozenset({SourceTrait.RESCUE}),
            needs_browser=True,
            persist_clearance=True,
            solver_skips_loopback_proxy=True,
            rescue_fields=frozenset(
                {
                    MetadataField.TITLE,
                    MetadataField.STUDIO,
                    MetadataField.RELEASE,
                    MetadataField.ACTORS,
                    MetadataField.PLOT,
                    MetadataField.POSTER_URLS,
                }
            ),
        )

    @override
    async def check_connectivity(self) -> ConnectivityOutcome:
        """探测检索入口 (不是首页): 缺日本出口时检索入口会被 Cloudflare 质询, 首页反映不出这一点."""
        url = search_url(self.base_url, "SSIS-001") or self.base_url
        return await self.client.check(url, cookies=self.cookies, headers=self.headers, direct=True)

    @override
    def accepts(self, query: SearchQuery) -> bool:
        if query.content_type not in (None, ContentType.CENSORED):
            return False
        return search_word(query.number) is not None

    @override
    async def fetch(self, query: SearchQuery, options: FetchOptions | None = None) -> MediaMetadata | None:
        # 详情阶段截取 (见 ``crawlers.http.capture_detail``).
        with capture_detail():
            return await self._lookup(query)

    @override
    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        url = search_url(self.base_url, query.number)
        text = await self._get(url) if url else None
        items = parse_search(text) if text else None
        if not items:
            return None
        return product_url(self.base_url, search_order(items)[0][0].product_id)

    @override
    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        product = await self._product(url)
        if product is None:
            return None
        return merge_work([product])

    async def _lookup(self, query: SearchQuery) -> MediaMetadata | None:
        url = search_url(self.base_url, query.number)
        if url is None:
            return None
        text = await self._get(url)
        if text is None:
            return None
        items = parse_search(text)
        if items is None:
            raise SourceError(FailureReason.PARSE_ERROR, detail="检索页不是检索结果页", url=url)
        passed: list[Product] = []
        opened = 0
        for group in search_order(items):
            if opened >= MAX_DETAILS:
                break
            for item in group:
                if opened >= MAX_DETAILS:
                    break
                opened += 1
                detail_url = product_url(self.base_url, item.product_id)
                product = await self._product(detail_url)
                rank = model_rank(product.model, query.number) if product is not None else None
                if product is not None and rank is not None:
                    product.rank = rank
                    passed.append(product)
                    break  # 同组 (同片商同标题) 已有一个通过, 其余只是同作品的别的商品
        if not passed:
            return None
        partial = query.partial_result
        work = choose_work(passed, reference_dates(partial), partial.studio if partial else None)
        if work is None:
            self.logger.info("surugaya no unique work", number=query.number, candidates=len(passed))
            return None
        maker = studio_key(work[0].maker)
        later = [p for p in passed if p not in work and studio_key(p.maker) == maker]  # (fork)
        return merge_work(work, later)

    async def _product(self, url: str) -> Product | None:
        """详情页 → 商品. 能用浏览器后端时经 ``get_html`` 取 (详情页有质询), 否则直连 (``_get``, 带 404 处理)."""
        if not self.client.renders(url):
            text = await self._get(url)
            return parse_product(text, url) if text else None
        for _ in range(2):
            text = await paced(
                self.client,
                HOST,
                site_interval(self.client, HOST, self.config, SiteName.SURUGAYA, MIN_INTERVAL),
                lambda: self.client.get_html(url, cookies=self.cookies),
            )
            if _PRODUCT_TABLE in text:
                return parse_product(text, url)
        # 检索刚给出的商品, 取回的页面却没有商品信息表 (年龄确认页 / 残页): 按暂时失败, 会再试, 不记成「站内没有」
        raise SourceError(FailureReason.PARSE_ERROR, detail="详情页没有商品信息表", url=url)

    async def _get(self, url: str) -> str | None:
        """取页 (经主机门限速). 404 也取回内容 (站点常在页面正常时回 404); 拦截页冒泡, 内容不是站点页面且状态是 404 视为「没有」."""
        resp = await paced(
            self.client,
            HOST,
            site_interval(self.client, HOST, self.config, SiteName.SURUGAYA, MIN_INTERVAL),
            lambda: self.client.request("GET", url, cookies=self.cookies, ok_statuses=frozenset({404})),
        )
        # 原始请求不经 get_html, 详情阶段的页面要显式交给截取器 (第一层留痕)
        capture_response(
            method="GET", url=url, http_status=resp.status_code, content_type="text/html", body=resp.content
        )
        text = resp.content.decode("utf-8", errors="replace")
        reason = classify_block(text) if resp.status_code != 404 or text else None
        if reason is not None:
            raise SourceError(reason, detail=url, http_status=resp.status_code)
        if resp.status_code == 404 and "suruga-ya" not in text:
            return None
        return text
