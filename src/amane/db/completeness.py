"""影片信息完整度: 每个检查项「缺」的判定与「来源本来就没有」的判定.

判定有两份实现, 口径必须一致 (``tests/db/test_completeness.py`` 对拍):

- SQL (``missing_predicate`` / ``source_none_predicate``): 列表筛选、统计用, 与分页、搜索、其它筛选同一条查询.
- Python (``evaluate``): 列表卡片与详情逐条标注用.

「缺」只看条目本身的取值 (空串 / NULL / 空列表 / 空映射).
(fork) 开着下载的图片 / 预告片 (``downloaded_items``) 例外: 地址里要有一个真下到了 (资源表里有、不是占位图的行, 剧照另认存档副本的键,
或内部地址 ``/api/resources/...``) 才算有; 下不到的候选地址按设计留在表里等来源恢复后重试, 不能当成有图.
「来源没有」: 条目有至少一份网上来源的原始快照 (``Metadata.raw``, 旧 NFO 的 ``local_nfo`` 不算来源), 且所有这些快照里该项都没有取值;
演员只算非男演员的真名 (与条目「缺」同口径: 只有男演员 / 占位名的名单等于没有).
(fork) 还有站没答复过这部片 (``online_checks`` 未核完, 见 ``handlers/online_check.py``) 的缺项不算「来源没有」.
(fork) 开着下载的图片 / 预告片: 来源给了地址但没有一个能用 (404、占位图等) 时, ``source_gaps`` 里记为 ``dead_urls`` 的也算「来源没有」
(界面写「暂时找不到」, 见 ``handlers/source_gaps.py``).
没有任何网上快照 (手工建的条目、只读过旧 NFO 的条目) 无从判断, 不算「来源没有」.
"""

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from sqlalchemy import ColumnElement, and_, case, exists, func, literal, not_, or_, select
from sqlmodel import col

from ..aggregate.actor_merge import NON_INDEPENDENT_SITES
from ..aggregate.stale import current_sources
from ..enums import ActorGender, CompletenessItem, DownloadableResource
from ..parsing.placeholder import PLACEHOLDER_WORDS, is_placeholder
from ..utils.maker_images import is_maker_image
from .models import Metadata, Resource
from .online_check_models import OnlineCheck
from .source_gap_models import SourceGap


class CompletenessState(StrEnum):
    PRESENT = "present"
    MISSING = "missing"
    """条目缺, 而某个来源给过值或没有快照可查 (没刮到 / 被清掉)."""
    SOURCE_NONE = "source_none"
    """条目缺, 所有来源快照都没给这一项, 且没有等着联网补查 (``online_checks``)."""


class ActorsUnknown(StrEnum):
    """「演员不详」的原因 (演员名单为空时): 用户 2026-12-17 定, 网上没给名单就留空 (旧 NFO 不作依据), 并要能筛选出来."""

    NO_SITE_LIST = "no_site_list"
    """网上一个站都没给演员名单 (旧 NFO 的名单不采用)."""
    ONLY_MALE = "only_male"
    """网上有名单, 但去掉男演员后一个女演员都没有 (``female_unknown``)."""


class _Kind(StrEnum):
    TEXT = "text"
    NUMBER = "number"
    LIST = "list"
    MAP_OF_LISTS = "map_of_lists"
    RATING = "rating"


@dataclass(frozen=True)
class _Spec:
    kind: _Kind
    column: str
    #: 来源快照 (``MediaMetadata.model_dump``) 里对应的键; 任一键有值即算来源给过.
    raw_keys: tuple[str, ...]


_SPECS: dict[CompletenessItem, _Spec] = {
    CompletenessItem.TITLE: _Spec(_Kind.TEXT, "title", ("title",)),
    CompletenessItem.PLOT: _Spec(_Kind.TEXT, "plot", ("plot",)),
    CompletenessItem.RELEASE: _Spec(_Kind.TEXT, "release", ("release", "release_physical", "release_digital")),
    CompletenessItem.RUNTIME: _Spec(_Kind.NUMBER, "runtime", ("runtime",)),
    CompletenessItem.STUDIO: _Spec(_Kind.TEXT, "studio", ("studio",)),
    CompletenessItem.PUBLISHER: _Spec(_Kind.TEXT, "publisher", ("publisher",)),
    CompletenessItem.SERIES: _Spec(_Kind.TEXT, "series", ("series",)),
    CompletenessItem.DIRECTORS: _Spec(_Kind.LIST, "directors", ("directors",)),
    CompletenessItem.ACTORS: _Spec(_Kind.LIST, "actors", ("actors",)),
    CompletenessItem.TAGS: _Spec(_Kind.LIST, "tags", ("tags",)),
    CompletenessItem.RATING: _Spec(_Kind.RATING, "rating", ("score",)),
    CompletenessItem.THUMB: _Spec(_Kind.LIST, "thumb_urls", ("thumb_urls",)),
    CompletenessItem.POSTER: _Spec(_Kind.LIST, "poster_urls", ("poster_urls",)),
    CompletenessItem.EXTRAFANART: _Spec(_Kind.MAP_OF_LISTS, "extrafanart_urls", ("extrafanart",)),
    CompletenessItem.TRAILER: _Spec(_Kind.LIST, "trailer_urls", ("trailer_urls",)),
}

assert set(_SPECS) == set(CompletenessItem), "每个检查项都要有判定"


# --- (fork) 图片 / 预告片要真下到 ---

IMAGE_ITEMS: dict[CompletenessItem, DownloadableResource] = {
    CompletenessItem.THUMB: DownloadableResource.thumb,
    CompletenessItem.POSTER: DownloadableResource.poster,
    CompletenessItem.EXTRAFANART: DownloadableResource.extrafanart,
    CompletenessItem.TRAILER: DownloadableResource.trailer,
}
INTERNAL_URL_PREFIX = "/api/resources/"
"""内部地址 (``media.resource_store.RESOURCE_URL_PREFIX``): 裁出的海报 / 手动导入的图, 只在资源已建好后才写进条目."""
ARCHIVE_KEY_PREFIX = "https://web.archive.org/web/id_/"
"""剧照存档副本的资源键前缀 (``media.archive_still.archive_key``). 这里不能导入 media (循环导入), 由测试对拍两边一致."""
_DMM_PICS = "https://pics.dmm.co.jp/"
_DMM_AWS = "https://awsimgsrc.dmm.co.jp/pics_dig/"
_DMM_AWS_MONO = f"{_DMM_AWS}mono/movie/"
_DMM_PICS_MONO = f"{_DMM_PICS}mono/movie/adult/"
_PLACEHOLDER_META = "$.placeholder"
"""资源行被认出是占位图时打的标记 (``media.resource_store.META_PLACEHOLDER``): 这种行不算下到."""


def downloaded_items(kinds: Collection[DownloadableResource]) -> frozenset[CompletenessItem]:
    """设置 ``scraping.download_resources`` 开着下载的类型对应的检查项: 这些项要真有下到的文件才算有; 不下载的类型地址本身就是成果."""
    return frozenset(item for item, kind in IMAGE_ITEMS.items() if kind in kinds)


def archive_key_of(url: str) -> str | None:
    """DMM 剧照地址的存档副本资源键 (``archive_key(archive_original_url(url))`` 对 DMM 剧照大图的结果); 不是 DMM 图床的地址返回 ``None``.
    (fork, Q46) 片商官网的图键就是原地址加前缀. 与 ``_archive_key_sql`` 同一口径 (SQL 那边对任何 http 地址都试一次索引查找);
    不判是不是剧照大图: 小样图算出的键在资源表里不会有行."""
    if is_maker_image(url):
        return ARCHIVE_KEY_PREFIX + url
    if url.startswith(_DMM_PICS):
        return ARCHIVE_KEY_PREFIX + url
    if url.startswith(_DMM_AWS_MONO) and url[len(_DMM_AWS) :].count("/") == 3:
        return ARCHIVE_KEY_PREFIX + _DMM_PICS_MONO + url[len(_DMM_AWS_MONO) :]
    if url.startswith(_DMM_AWS):
        return ARCHIVE_KEY_PREFIX + _DMM_PICS + url[len(_DMM_AWS) :]
    return None


def _image_values(meta: Metadata, item: CompletenessItem) -> list[str]:
    value = getattr(meta, _SPECS[item].column)
    if isinstance(value, dict):
        return [u for urls in value.values() if isinstance(urls, list) for u in urls if isinstance(u, str)]
    return [u for u in value or () if isinstance(u, str)]


def image_urls(meta: Metadata, item: CompletenessItem) -> list[str]:
    """(fork) 条目里这个图片项的全部地址 (剧照按站分组的摊平)."""
    return _image_values(meta, item)


def raw_keys(item: CompletenessItem) -> tuple[str, ...]:
    """(fork) 站点快照里这一项对应的键."""
    return _SPECS[item].raw_keys


def resource_keys(meta: Metadata, items: Collection[CompletenessItem]) -> set[str]:
    """判 ``items`` 里的图片项要查资源表的键: 各地址本身, 剧照再加存档副本的键. 交给 ``Repository.usable_resource_keys`` 查."""
    keys: set[str] = set()
    for item in items:
        if item not in IMAGE_ITEMS:
            continue
        for url in _image_values(meta, item):
            keys.add(url)
            if item is CompletenessItem.EXTRAFANART and (archived := archive_key_of(url)) is not None:
                keys.add(archived)
    return keys


def _obtained_py(meta: Metadata, item: CompletenessItem, usable: Collection[str]) -> bool:
    for url in _image_values(meta, item):
        if url.startswith(INTERNAL_URL_PREFIX) or url in usable:
            return True
        if item is CompletenessItem.EXTRAFANART and archive_key_of(url) in usable:
            return True
    return False


def _archive_key_sql(value: Any) -> ColumnElement[Any]:
    rel = func.substr(value, len(_DMM_AWS) + 1)
    slashes = func.length(rel) - func.length(func.replace(rel, "/", ""))
    return case(
        (value.like(f"{_DMM_PICS}%"), literal(ARCHIVE_KEY_PREFIX).concat(value)),
        (
            and_(value.like(f"{_DMM_AWS_MONO}%"), slashes == 3),
            literal(ARCHIVE_KEY_PREFIX + _DMM_PICS_MONO).concat(func.substr(value, len(_DMM_AWS_MONO) + 1)),
        ),
        (value.like(f"{_DMM_AWS}%"), literal(ARCHIVE_KEY_PREFIX + _DMM_PICS).concat(rel)),
        # (fork, Q46) 片商官网剧照: 只有取过存档副本的地址才有这个键的行, 不必逐个列域名
        (value.like("http%"), literal(ARCHIVE_KEY_PREFIX).concat(value)),
        else_=None,
    )


def _usable_row_sql(key: Any) -> ColumnElement[bool]:
    return exists(
        select(1)
        .select_from(Resource)
        .where(col(Resource.url) == key, func.json_extract(col(Resource.meta), _PLACEHOLDER_META).is_(None))
    )


def _obtained_sql(item: CompletenessItem, column: Any) -> ColumnElement[bool]:
    """条目的地址里有一个真下到了 (``_obtained_py`` 的 SQL 版). 两个键分开查, 各自走资源表的网址索引."""
    table = func.json_tree(column) if _SPECS[item].kind is _Kind.MAP_OF_LISTS else func.json_each(column)
    entries = table.table_valued("value", "type")
    value = entries.c.value
    hits = [value.like(f"{INTERNAL_URL_PREFIX}%"), _usable_row_sql(value)]
    if item is CompletenessItem.EXTRAFANART:
        hits.append(_usable_row_sql(_archive_key_sql(value)))
    return exists(select(1).select_from(entries).where(entries.c.type == "text", or_(*hits)))


# --- SQL ---


_BLANKS = " \t\r\n"


def _text_present_sql(expr: Any) -> ColumnElement[bool]:
    return and_(expr.is_not(None), func.trim(expr, _BLANKS) != "")


def _list_present_sql(expr: Any) -> ColumnElement[bool]:
    return func.coalesce(func.json_array_length(expr), 0) > 0


# 演员名单里「只剩占位名」(「-」「＊＊＊」「不明」...) 等于空名单 (用户 2026-12-17 定: 网上没给名单就留空, 能筛出来). SQL 与 Python 同一口径:
# 一个名字是占位名 = ``parsing.placeholder.is_placeholder`` (Python 一侧直接调它). SQL 一侧不能做 NFKC, 只能把同一类字符列出来:
# 去空白后为空, 或全由标点 / 符号字符组成 (``_NOISE_CHARS``, 含全角空格与 ○ ★ × ♂ 等常见符号), 或是占位词 (``PLACEHOLDER_WORDS``, 小写比较).
# 全角字母 / 数字折叠后是字母数字, 两侧都算真名.
_NOISE_CHARS = (
    "!\"#$%&'()*+,./:;<=>?@[\\^_`{|}~ \t\r\n＊＋＿…・—–、。「」『』（）［］【】〈〉《》！？～－]-"
    "\u3000○●◯〇◎★☆×✕✖♂♀■□▲△▽▼◆◇※♪♡♥"
)
_NOISE_CLASS = "]" + _NOISE_CHARS.replace("]", "").replace("-", "") + "-"
_WORDS_LOWER = sorted({w.lower() for w in PLACEHOLDER_WORDS})


def _real_actor_name(value: object) -> bool:
    """演员名单里的一项是真名 (不是占位名). 不是字符串的项 (带性别的快照条目取它的名字) 照原样算有值."""
    if isinstance(value, Mapping):
        value = value.get("name")
    if not isinstance(value, str):
        return value is not None
    return not is_placeholder(value)  # 去空白后为空 / 没有字母数字 / 占位词 (NFKC 折叠后比较)


def _real_actors_py(value: object) -> bool:
    return isinstance(value, list) and any(_real_actor_name(v) for v in value)


def _real_name_sql(name: Any) -> ColumnElement[bool]:
    text = func.trim(name, _BLANKS)
    return and_(text != "", func.lower(text).not_in(_WORDS_LOWER), text.op("GLOB")(f"*[^{_NOISE_CLASS}]*"))


def _real_actors_sql(expr: Any) -> ColumnElement[bool]:
    entries = func.json_each(expr).table_valued("value", "type")
    real = and_(entries.c.type == "text", _real_name_sql(entries.c.value))
    return exists(select(1).select_from(entries).where(or_(entries.c.type != "text", real)))


def _source_actor_sql(snapshot: Any) -> ColumnElement[bool]:
    """快照的演员名单里有非男演员的真名 (``_source_actor_py`` 的 SQL 版): 字符串项看名字, 对象项看 ``name`` 与 ``gender``."""
    entries = func.json_each(snapshot, "$.actors").table_valued("value", "type")
    text_item = and_(entries.c.type == "text", _real_name_sql(entries.c.value))
    object_item = and_(
        entries.c.type == "object",
        func.coalesce(func.json_extract(entries.c.value, "$.gender"), "") != str(ActorGender.MALE),
        func.json_type(entries.c.value, "$.name") == "text",
        _real_name_sql(func.json_extract(entries.c.value, "$.name")),
    )
    return exists(select(1).select_from(entries).where(or_(text_item, object_item)))


def missing_predicate(item: CompletenessItem, downloaded: Collection[CompletenessItem] = ()) -> ColumnElement[bool]:
    """条目本身缺这一项. ``downloaded`` (``downloaded_items``) 里的图片项看有没有真下到."""
    spec = _SPECS[item]
    column = col(getattr(Metadata, spec.column))
    if item is CompletenessItem.ACTORS:
        return not_(_real_actors_sql(column))
    if item in downloaded and item in IMAGE_ITEMS:  # (fork)
        return not_(_obtained_sql(item, column))
    match spec.kind:
        case _Kind.TEXT:
            return not_(_text_present_sql(column))
        case _Kind.NUMBER:
            return or_(column.is_(None), column <= 0)
        case _Kind.LIST:
            return not_(_list_present_sql(column))
        case _Kind.MAP_OF_LISTS:
            entries = func.json_each(column).table_valued("value")
            return not_(exists(select(1).select_from(entries).where(_list_present_sql(entries.c.value))))
        case _Kind.RATING:
            scores = func.json_each(col(Metadata.scores)).table_valued("value")
            return and_(
                col(Metadata.rating).is_(None),
                col(Metadata.user_rating).is_(None),
                not_(exists(select(1).select_from(scores))),
            )


def _raw_value_present(snapshot: ColumnElement[Any], kind: _Kind, key: str) -> ColumnElement[bool]:
    path = f"$.{key}"
    match kind:
        case _Kind.TEXT:
            value = func.json_extract(snapshot, path)
            return and_(value.is_not(None), func.trim(value, _BLANKS) != "")
        case _Kind.NUMBER | _Kind.RATING:
            value = func.json_extract(snapshot, path)
            return and_(value.is_not(None), value > 0) if kind is _Kind.NUMBER else value.is_not(None)
        case _Kind.LIST | _Kind.MAP_OF_LISTS:
            return func.coalesce(func.json_array_length(snapshot, path), 0) > 0


def _unchecked_sql(item: CompletenessItem) -> ColumnElement[bool]:
    """(fork) 这一项还有站没答复过 (``online_checks`` 里没核完的行)."""
    entries = func.json_each(col(OnlineCheck.items)).table_valued("value")
    return exists(
        select(1)
        .select_from(OnlineCheck)
        .join(entries, literal(True))
        .where(
            col(OnlineCheck.metadata_id) == col(Metadata.id),
            col(OnlineCheck.checked_at).is_(None),
            entries.c.value == str(item),
        )
    )


def _dead_urls_sql(item: CompletenessItem) -> ColumnElement[bool]:
    """(fork) 这一项记着「来源给的地址都不能用」(``db.repos.source_gaps.dead_url_items`` 的 SQL 版)."""
    return exists(
        select(1)
        .select_from(SourceGap)
        .where(
            col(SourceGap.metadata_id) == col(Metadata.id),
            col(SourceGap.item) == str(item),
            col(SourceGap.kind) == "dead_urls",
            col(SourceGap.state).in_(("nosource", "partial")),
        )
    )


def source_none_predicate(item: CompletenessItem) -> ColumnElement[bool]:
    """有网上快照, 每份网上快照里这一项都没有取值, 且没有等着联网补查 (不含「条目本身是否缺」).
    (fork) 图片项另认「地址都不能用」的记录."""
    spec = _SPECS[item]
    snapshots = func.json_each(col(Metadata.raw)).table_valued("key", "value")
    if item is CompletenessItem.ACTORS:
        any_key = _source_actor_sql(snapshots.c.value)
    else:
        any_key = or_(*(_raw_value_present(snapshots.c.value, spec.kind, key) for key in spec.raw_keys))
    # 带 _stale 的旧快照 (本次没取到、沿用的) 不算「来源」: 见 aggregate/stale.py::current_sources. 旧 NFO 不是网上来源.
    live = and_(
        *(and_(snapshots.c.key != site, not_(snapshots.c.key.like(f"{site}:%"))) for site in NON_INDEPENDENT_SITES),
        func.json_extract(snapshots.c.value, "$._stale").is_(None),
        or_(
            func.json_extract(snapshots.c.value, "$._identity").is_(None),
            func.json_extract(snapshots.c.value, "$._identity.state") == "released",
        ),
    )
    has_snapshot = exists(select(1).select_from(snapshots).where(live))
    no_value = and_(has_snapshot, not_(exists(select(1).select_from(snapshots).where(live, any_key))))
    if item in IMAGE_ITEMS:  # (fork)
        no_value = or_(no_value, _dead_urls_sql(item))
    return and_(no_value, not_(_unchecked_sql(item)))  # (fork)


def missing_condition(
    items: Collection[CompletenessItem],
    *,
    unscraped_only: bool = False,
    downloaded: Collection[CompletenessItem] = (),
) -> ColumnElement[bool] | None:
    """任一指定项缺即命中. ``unscraped_only`` 时只算「没刮到」(缺, 且不是来源本来就没有). 空集返回 ``None``."""
    clauses = [
        and_(missing_predicate(item, downloaded), not_(source_none_predicate(item)))
        if unscraped_only
        else missing_predicate(item, downloaded)
        for item in CompletenessItem
        if item in items
    ]
    return or_(*clauses) if clauses else None


def source_none_condition(
    items: Collection[CompletenessItem], *, downloaded: Collection[CompletenessItem] = ()
) -> ColumnElement[bool] | None:
    """(fork) 任一指定项「来源没有」即命中. 空集返回 ``None``."""
    clauses = [
        and_(missing_predicate(item, downloaded), source_none_predicate(item))
        for item in CompletenessItem
        if item in items
    ]
    return or_(*clauses) if clauses else None


def stats_columns(downloaded: Collection[CompletenessItem] = ()) -> list[ColumnElement[Any]]:
    """统计查询的列: 先 ``total``, 再按检查项顺序成对给出 (缺, 其中来源没有)."""
    columns: list[ColumnElement[Any]] = [func.count().label("total")]
    for item in CompletenessItem:
        missing = missing_predicate(item, downloaded)
        columns.append(func.coalesce(func.sum(func.iif(missing, 1, 0)), 0).label(f"{item.value}_missing"))
        columns.append(
            func.coalesce(func.sum(func.iif(and_(missing, source_none_predicate(item)), 1, 0)), 0).label(
                f"{item.value}_source_none"
            )
        )
    return columns


# --- Python ---


def _text_present_py(value: object) -> bool:
    return value is not None and str(value).strip(_BLANKS) != ""


def _number_present_py(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and value > 0


def _list_present_py(value: object) -> bool:
    return isinstance(value, list) and len(value) > 0


def _value_present(kind: _Kind, value: object) -> bool:
    match kind:
        case _Kind.TEXT:
            return _text_present_py(value)
        case _Kind.NUMBER:
            return _number_present_py(value)
        case _Kind.LIST | _Kind.MAP_OF_LISTS:
            return _list_present_py(value)
        case _Kind.RATING:
            return value is not None


def _entry_missing(
    meta: Metadata,
    item: CompletenessItem,
    downloaded: Collection[CompletenessItem] = (),
    usable: Collection[str] = (),
) -> bool:
    spec = _SPECS[item]
    value = getattr(meta, spec.column)
    if item is CompletenessItem.ACTORS:
        return not _real_actors_py(value)
    if item in downloaded and item in IMAGE_ITEMS:  # (fork)
        return not _obtained_py(meta, item, usable)
    match spec.kind:
        case _Kind.MAP_OF_LISTS:
            return not (isinstance(value, dict) and any(_list_present_py(v) for v in value.values()))
        case _Kind.RATING:
            return meta.rating is None and meta.user_rating is None and not meta.scores
        case _:
            return not _value_present(spec.kind, value)


def _source_actor_py(value: object) -> bool:
    """快照的演员名单里有非男演员的真名: 字符串项看名字, 对象项看 ``name`` (须是字符串) 与 ``gender``."""
    if not isinstance(value, list):
        return False
    for entry in value:
        if isinstance(entry, Mapping):
            if entry.get("gender") == ActorGender.MALE:
                continue
            entry = entry.get("name")
        if isinstance(entry, str) and not is_placeholder(entry):
            return True
    return False


def _source_none(raw: Mapping[str, Any], item: CompletenessItem) -> bool:
    spec = _SPECS[item]
    snapshots = [
        snapshot
        for key, snapshot in current_sources(raw).items()
        if isinstance(snapshot, Mapping) and key.split(":", 1)[0] not in NON_INDEPENDENT_SITES
    ]
    if not snapshots:
        return False
    if item is CompletenessItem.ACTORS:
        return not any(_source_actor_py(snapshot.get("actors")) for snapshot in snapshots)
    return not any(_value_present(spec.kind, snapshot.get(key)) for snapshot in snapshots for key in spec.raw_keys)


def snapshots_lack(raw: Mapping[str, Any] | None, item: CompletenessItem) -> bool:
    """(fork) 有网上快照, 且每份当前快照里这一项都没有取值 (同 ``source_none_predicate`` 的快照部分)."""
    return _source_none(raw or {}, item)


def snapshot_items(snapshot: Mapping[str, Any]) -> frozenset[CompletenessItem]:
    """(fork) 一份站点快照给了哪些检查项 (补问按它算各站命中率)."""
    return frozenset(
        item
        for item, spec in _SPECS.items()
        if (
            _source_actor_py(snapshot.get("actors"))
            if item is CompletenessItem.ACTORS
            else any(_value_present(spec.kind, snapshot.get(key)) for key in spec.raw_keys)
        )
    )


def actors_unknown(meta: Metadata) -> ActorsUnknown | None:
    """演员名单为空时的原因; 有名单、或没有任何来源快照 (手工建的条目, 无从判断) 返回 None.

    只看第一层快照 (``Metadata.raw``, 旧 NFO 的快照 ``local_nfo`` 不算来源): 有网上来源给过非空名单而最终名单为空, 就是去掉了男演员; 其余 (含只有旧 NFO 快照) 是网上没有名单.
    与「演员」检查项 (``CompletenessItem.ACTORS``) 的「缺」同一口径, 列表筛选用「缺指定项: 演员」即可列出, 这里只补原因.
    """
    if not _entry_missing(meta, CompletenessItem.ACTORS):
        return None
    sources = {key: s for key, s in current_sources(meta.raw or {}).items() if isinstance(s, Mapping)}
    if not sources:
        return None
    if any(
        _real_actors_py(snapshot.get("actors"))
        for key, snapshot in sources.items()
        if key.split(":", 1)[0] not in NON_INDEPENDENT_SITES
    ):
        return ActorsUnknown.ONLY_MALE
    return ActorsUnknown.NO_SITE_LIST


def evaluate(
    meta: Metadata,
    *,
    downloaded: Collection[CompletenessItem] = (),
    usable: Collection[str] = (),
    unchecked: Collection[CompletenessItem] = (),
    dead: Collection[CompletenessItem] = (),
) -> dict[CompletenessItem, CompletenessState]:
    """逐项给出这条影片的状态; 全部检查项都在返回里.

    ``downloaded`` (``downloaded_items``) 里的图片项看有没有真下到: ``usable`` 是 ``Repository.usable_resource_keys`` 对
    ``resource_keys`` 的查询结果. (fork) ``unchecked`` 是 ``Repository.unchecked_items`` 给的还有站没答复过的项."""
    raw = meta.raw or {}
    states: dict[CompletenessItem, CompletenessState] = {}
    for item in CompletenessItem:
        if not _entry_missing(meta, item, downloaded, usable):
            states[item] = CompletenessState.PRESENT
        elif item not in unchecked and (item in dead or _source_none(raw, item)):  # (fork) dead
            states[item] = CompletenessState.SOURCE_NONE
        else:
            states[item] = CompletenessState.MISSING
    return states


__all__ = [
    "ARCHIVE_KEY_PREFIX",
    "IMAGE_ITEMS",
    "INTERNAL_URL_PREFIX",
    "ActorsUnknown",
    "CompletenessState",
    "actors_unknown",
    "archive_key_of",
    "downloaded_items",
    "evaluate",
    "missing_condition",
    "missing_predicate",
    "resource_keys",
    "source_none_condition",
    "source_none_predicate",
    "stats_columns",
]
