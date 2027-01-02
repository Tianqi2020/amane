from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field, PrivateAttr, field_validator, model_validator

from ..enums import ActorGender
from ..parsing.actor_name import normalize_actor_name
from ..parsing.actor_scrub import restore_split_names, scrub_actor_name
from ..parsing.duration import is_far_duration, judge_duration_group
from ..parsing.placeholder import is_placeholder_label
from ..utils.dates import normalize_calendar_date
from .editions import EditionRef

if TYPE_CHECKING:
    from ..aggregate import AggregatedMetadata
    from ..enums import Language
    from ..parsing.file_info import ContentType


@dataclass(frozen=True)
class SearchHint:
    """同号有多个条目 (兄弟条目) 时, 说明这次要的是哪一部片; 取自这个条目自己的 variant 年份与已有值 (旧 NFO 不是线索), 缺项为空."""

    year: int | None = None
    studio: str | None = None
    publisher: str | None = None
    actors: tuple[str, ...] = ()
    title: str | None = None

    decisive: bool = False
    """(fork) 聚合层按跨站一致性定下的那部片 (多个独立站点组指向它、片长也对得上): 能按证据挑片的来源在同号几部里先选与它吻合的,
    压过片长与文件名 / 目录名线索 (来源自己看不到别的站里这部片的其它版本, 片长会指向另一部)."""

    @property
    def is_empty(self) -> bool:
        return self.year is None and not self.studio and not self.publisher and not self.actors


@dataclass(frozen=True)
class FileDuration:
    """本地文件 (多段 CD 取合计) 的实际总时长与片长核对容差; 来源据此在同号的多部片里挑片长吻合的那部."""

    seconds: float
    tolerance_percent: float
    tolerance_minutes: float

    def matches(self, runtime_minutes: int | None) -> bool | None:
        """标称片长与文件时长在容差内为 True, 超出为 False; 标称缺失 / 为 0 或文件时长无效时为 None (不判)."""
        if runtime_minutes is None or runtime_minutes <= 0 or self.seconds <= 0:
            return None
        verdict = judge_duration_group(
            runtime_minutes, [self.seconds], percent=self.tolerance_percent, minutes=self.tolerance_minutes
        )
        return verdict is None

    def far_from(self, runtime_minutes: int | None) -> bool | None:
        """标称片长与文件时长差得很远: 差距大于 ``max(标称 × 30%, 30 分, 2 × 片长核对容差)`` 为 True (取三者里最严的).

        用于判断两个来源条目是不是根本不同的片 (总集编对单体片), 比普通的「片长不符」严得多; 不判时为 None.
        """
        if runtime_minutes is None or runtime_minutes <= 0 or self.seconds <= 0:
            return None
        return is_far_duration(
            runtime_minutes, self.seconds, percent=self.tolerance_percent, minutes=self.tolerance_minutes
        )


@dataclass
class SearchQuery:
    number: str
    file_path: str | None = None
    file_hash: str | None = None
    content_type: ContentType | None = None
    # 同号有兄弟条目时才有; 没有时为 None, 来源与聚合的行为与没有这个字段时完全一致.
    hint: SearchHint | None = None
    # 前序聚合结果 (已定值单源标量 + 第一段已抓到的图片地址), 只读; 仅 ``SourceTrait.NEEDS_PARTIAL`` 来源非空.
    # 为 ``None`` 当且仅当本次来源不在第二段; 单源路由下是空对象而非 ``None``.
    partial_result: AggregatedMetadata | None = None
    # 文件实际片长 (拿不到为 ``None``): 同一番号在来源里有片长不同的多部片时, 用来挑与文件吻合的那部.
    file_duration: FileDuration | None = None
    # (fork) 文件实测的画面高度 (像素; 拿不到为 ``None``): 版次判定 (原版是标清的年代, 文件 ≥1080p 才算重制) 用, 见 ``aggregate/edition_decision``.
    file_height: int | None = None
    # (fork) 条目已绑定文件的路径 (载荷没带文件、按条目重刮时借用): 只给版次判定看文件名里的特典标记, 来源不当路径线索用 (那是 ``file_path``).
    bound_file_path: str | None = None
    # 站名 -> 该站上这部片的精确 id (如 r18dev 的 content_id): 声明支持的来源只按它精确查, 查不到返回空 (不退回按番号查), 且调用方不应再带 hint.
    # 只有回填重查等已知库里那一版的场合会设; 日常刮削不设.
    known_ids: dict[str, str] | None = None
    # (fork) 站名 -> 库里这部片 (同号同 variant) 已核实的商品编号 (cid): 与 ``known_ids`` 不同, 这是软偏好, 同号多条商品时候选里有它就排最前
    # (先于年份线索 / 片长这类启发式), 候选里没有就回落到来源自己的选法. 核实与否由 ``handlers/preferred_content_id`` 判, 日常刮削才设.
    preferred_ids: dict[str, str] | None = None


@dataclass
class FetchOptions:
    language: Language | None = None
    known_url: str | None = None
    """库里已有该站快照、并记着详情页地址时由引擎给出; 声明 ``reuse_known_url`` 的来源直接请求它 (一部片 1 次请求), 404 或番号对不上再退回搜索."""
    known_fields: tuple[str, ...] = ()
    """旧快照里有值的关键字段 (标题 / 演员 / 片商); 已知地址取回的结果缺其中任何一个 (旧快照有、新结果没有) 才退回搜索.
    旧快照本来就没有的字段 (FC2、素人片没有片商 / 演员) 不算缺, 免得每次都多发搜索与详情两次请求."""


class ResponseModel(BaseModel):
    """外部 API 响应模型的基类: null 与字段缺失等价, 校验前丢弃 null, 落到字段默认值.

    默认值必须表达缺省: 集合用空集合, 可选对象与可空标量用 ``None``;
    数值字段的 ``0`` 若本身是合法取值 (如评分), 默认值必须改用 ``None``.
    """

    @model_validator(mode="before")
    @classmethod
    def _drop_null(cls, value: object) -> object:
        if not isinstance(value, dict):
            return value
        return {key: item for key, item in value.items() if item is not None}


class SeriesRef(BaseModel):
    """来源里的一个系列; ``id`` 是 DMM 系列 ID (r18.dev 的 ``series_id`` 同一套)."""

    id: str
    name: str = ""


class SeriesWork(BaseModel):
    """系列清单里的一部作品, 按番号去重前的来源原貌."""

    number: str
    content_id: str | None = None
    title: str | None = None
    release: str | None = None
    cover_url: str | None = None
    actors: list[str] = Field(default_factory=list)
    cover_candidates: list[str] = Field(default_factory=list)
    """按番号合并后各来源行给的全部封面网址 (``cover_url`` 在前), 只给系列图片缓存用, 不落库:
    下架片的配信封面常被换成占位图, 同号通販行的封面可能还在."""
    still_sets: list[list[str]] = Field(default_factory=list)
    """各来源行给的剧照网址, 每行一组 (组内按序号), 只给系列图片缓存用, 不落库."""
    dvd_covers: list[str] = Field(default_factory=list)
    """(fork) 同一部片的 DVD 封套候选 (``series_dvd_covers.py``), 只在封面是竖图或没有封面时试, 只给系列图片缓存用, 不落库."""

    def covers(self) -> list[str]:
        """``cover_url`` 与 ``cover_candidates`` 去重后的封面候选, 保持顺序."""
        return list(dict.fromkeys(u for u in (self.cover_url, *self.cover_candidates) if u))


class FilmActor(BaseModel):
    """影片出演者. ``gender`` 缺省 ``unknown``; 名单语义能判定时爬虫必须写出 ``female`` / ``male``.

    名字在构造时收成落库取值 (``parsing/actor_name.py::normalize_actor_name``), 因此各来源的书写差异
    不会带着进入聚合与落库.
    """

    name: str
    gender: ActorGender = ActorGender.UNKNOWN
    # (fork) stash-box 来源: 署名与来源演员档案的当前艺名不同时, 档案里的当前艺名 / 来源演员 ID. 默认空且为空时不写进快照 (其它来源与旧快照的哈希不变).
    current_name: str | None = Field(default=None, exclude_if=lambda v: v is None)
    source_person_id: str | None = Field(default=None, exclude_if=lambda v: v is None)

    @field_validator("name")
    @classmethod
    def _clean_name(cls, value: str) -> str:
        return normalize_actor_name(value)


def film_actors_with_ids(
    items: Iterable[tuple[str, str | int | None]], *, gender: ActorGender = ActorGender.FEMALE
) -> list[FilmActor]:
    """同 ``film_actors``, 但带来源站给的人物编号 (DMM / r18dev 的女优编号, 记进 ``source_person_id``); 编号缺省为空."""
    out: list[FilmActor] = []
    for name, person_id in items:
        if not normalize_actor_name(name):
            continue
        out.append(
            FilmActor(
                name=name, gender=gender, source_person_id=str(person_id) if person_id not in (None, "") else None
            )
        )
    return out


def film_actors(names: Iterable[str], *, gender: ActorGender = ActorGender.FEMALE) -> list[FilmActor]:
    """按同一性别构造出演者列表; 空名丢弃. 缺省女优, 与多数 JAV 出演栏语义一致.

    只含空白的名字在归一后为空, 因此按归一结果判空而不是按入参.
    """
    return [FilmActor(name=name, gender=gender) for name in names if normalize_actor_name(name)]


#: 来源未声明 ``score_max`` 时按十分制处理.
DEFAULT_SCORE_MAX = 10.0


def normalize_score(score: float, score_max: float | None) -> float:
    """按来源满分把评分换成十分制. 满分缺失或非正数时原样返回."""
    if score_max is None or score_max <= 0:
        return score
    return score * DEFAULT_SCORE_MAX / score_max


class ArchiveRef(BaseModel):
    """来源页是网页存档里的旧快照: 记存档页网址与存档时间 (数据三层的第一层: 外部原始, 标来源与时间)."""

    service: str
    """存档服务, 目前只有 ``wayback``."""
    url: str
    """存档页网址 (``https://web.archive.org/web/<时间戳>/<原网址>``, 不带 ``id_``, 浏览器里能直接打开)."""
    original_url: str
    """存档前的原网址 (站点已下架时点它打不开)."""
    archived_at: str
    """存档时间, ISO 8601 UTC (``2020-03-04T05:06:07Z``)."""


class CdnProbe(BaseModel):
    """DMM 图床探测结果 (``wayback_dmm.probe_cdn_images``): 还在的封面 / 海报地址与探测时间 (ISO, UTC)."""

    thumbs: list[str] = Field(default_factory=list)
    posters: list[str] = Field(default_factory=list)
    probed_at: str = ""


class MediaMetadata(BaseModel):
    _actors_original: list[FilmActor] | None = PrivateAttr(default=None)
    """(fork) 聚合读来源时清洗过演员名 (``aggregate/engine.py::_clean_cast_actors``) 的, 来源给的原名单 (第一层原样保留): ``model_dump`` 不含它, 写 raw / 第一层快照用 ``source_dump``."""

    number: str
    title: str | None = None
    actors: list[FilmActor] = Field(default_factory=list)
    studio: str | None = None
    publisher: str | None = None
    release: str | None = None
    # 实体版 (DVD / 蓝光) 发售日与配信开始日; 来源按自己的日期含义声明, 无从区分的来源只填 ``release``.
    release_physical: str | None = None
    release_digital: str | None = None
    # (fork) 再版 / 重制商品 (DMM 通販商品的商品编号带 ``so`` / ``dod`` 等后缀) 的发售日: 它是商品重新上架的日期, 不是这部片的实体发售日,
    # 不进实体日的取值 (``aggregate/release_dates``); 空时不写进快照 (旧快照的哈希不变).
    release_reissue: str | None = Field(default=None, exclude_if=lambda v: v is None)
    # 分钟. 外部 API 多以秒计时, 爬虫负责换算.
    runtime: int | None = None
    tags: list[str] = Field(default_factory=list)
    series: str | None = None
    # 来源给出的系列 ID (目前只有 DMM 配信); 只留在 raw 快照里供系列补全取用, 不进聚合.
    series_id: str | None = None
    # (fork, 清单 A-21) 来源站系列页的路径 (javdb ``/series/<编号>``; 不是 DMM 系列 ID, 不能写进 ``series_id``), 与按需抓到的系列页作品
    # ``[番号, 片名]``. 只留在 raw 快照里供系列闸取证; 空时不写进快照 (旧快照的哈希不变).
    series_page: str | None = Field(default=None, exclude_if=lambda v: v is None)
    series_works: list[list[str]] = Field(default_factory=list, exclude_if=lambda v: not v)
    # r18dev 这部片选中的行指向的牌子编号 (maker_id / label_id); 只留在 raw 快照里, 刮削写库套用名字级自动规则前用来核对牌子 (不进聚合).
    maker_id: int | None = None
    label_id: int | None = None
    # 来源作品页给出的类别 (代码, 当前语言页上的名字); 目前只有 JavLibrary. 只留在 raw 快照里供标签收敛认出
    # 类别页没列出的隐藏类别, 不进聚合.
    genre_codes: list[list[str]] = Field(default_factory=list)
    # 来源详情页给出的站内写接口影片 id (目前只有 JavLibrary: 页面脚本的 ``$ajaxid``); 只留在 raw 快照里供 JavLibrary 状态同步取用
    # (免得为了拿它再打开一次详情页), 不进聚合.
    ajax_id: str | None = None
    plot: str | None = None
    poster_urls: list[str] = Field(default_factory=list)
    thumb_urls: list[str] = Field(default_factory=list)
    trailer_urls: list[str] = Field(default_factory=list)
    score: float | None = None
    # 评分满分: 来源量表不同 (5 / 10), 聚合据此归一为十分制. 缺省按 10 计.
    score_max: float | None = None
    # 评分人数: None 表示来源不提供; 非正数视为没有, 聚合据此给各站加权.
    score_count: int | None = None
    external_id: str | None = None
    source_url: str | None = None
    directors: list[str] = Field(default_factory=list)
    extrafanart: list[str] = Field(default_factory=list)
    # (fork) 下架片剧照兜底: 厂商官网的场景图 (目前只有 aurora). 只留在 raw 快照里, 不进聚合 (不改主路由的剧照顺序);
    # 别的剧照全部失效时, 刮削的「只补剧照」回合 (``aggregate/stills_rescue``) 才取用. 空时不写进快照 (旧快照的哈希不变).
    scene_images: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)
    # (fork) 下架片剧照兜底: avbase 商品编号核对得上本番号的非 DMM 剧照 (duga 等). ``extrafanart`` 保持上游语义 (首选商品那一组, 可含 DMM
    # 与核对不上的商品的图), 本字段只留在 raw 快照里供「只补剧照」回合取用; 空时不写进快照 (旧快照的哈希不变), 旧快照没有它就不产出剧照.
    verified_stills: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)
    # 来源页是网页存档里的快照时才有 (兜底来源); 旧快照没有该键.
    archive: ArchiveRef | None = None
    # 来源选中的是同一部片的哪个商品 (特典版 / 分割版 ...): 只在来源按文件片长换了商品时才有; 旧快照没有该键.
    edition: EditionRef | None = None
    # 来源查到的同一部片里内容不同的其它商品 (特典版 / 分割版), 只在来源因文件片长与选中商品对不上而查过同号商品时才有.
    edition_candidates: list[EditionRef] = Field(default_factory=list)
    # (fork) 兜底来源 (网页存档) 探测 DMM 图床的结果与时间: 探测只在这个站真被请求时做, 结果记进快照, 之后的重算 (只读快照) 直接复用, 不再发 HEAD.
    # 没探测过不写进快照 (旧快照的哈希不变).
    cdn_probe: CdnProbe | None = Field(default=None, exclude_if=lambda v: v is None)
    # (fork, Q338) 本体没有出演者时, 同一作品别的版次的女优与那一版的商品编号; 只在所有来源本体都没有演员时由聚合借用. 空时不写进快照.
    edition_cast: list[FilmActor] = Field(default_factory=list, exclude_if=lambda v: not v)
    edition_cast_from: str | None = Field(default=None, exclude_if=lambda v: v is None)

    # (fork) 这份结果是在知道文件时长的情况下取的、来源能按证据挑同号的哪一部 (``Crawler.picks_by_file_evidence``):
    # ``{"file_minutes": 142.0}`` (取时的文件时长). 缓存模式据此分辨「按证据挑过的快照」与旧代码只取第一条的快照 (后者与文件片长不贴合时重新请求一次,
    # 见 ``aggregate/same_number_cache``). 没核对过不写进快照 (旧快照的哈希不变).
    same_number_check: dict[str, float] = Field(default_factory=dict, exclude_if=lambda v: not v)

    # (fork) 这份结果里哪部分因为页面没取到而不完整 (``crawlers/partial.py``): 缓存模式下次重新请求. 完整时不写进快照.
    partial: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)

    @field_validator("actors", mode="before")
    @classmethod
    def _coerce_actors(cls, value: object) -> object:
        # 旧 raw / 插件 / 单测的 list[str] 收成 FilmActor, 性别 unknown.
        if not isinstance(value, list):
            return value
        out: list[object] = []
        for item in value:
            if isinstance(item, str):
                out.append({"name": item})
            else:
                out.append(item)
        return out

    # 来源给的占位值 (演员名 ``-`` ``＊＊＊`` ``[[]]`` ``不明``, 导演 ``003``, 系列 ``B`` ...), 构造时从对应字段里滤掉, 原文按字段名记在这里供追溯;
    # 空时不写进快照 (旧快照的哈希不变). 判定见 ``parsing/placeholder.py``.
    placeholder_values: dict[str, list[str]] = Field(default_factory=dict, exclude_if=lambda v: not v)

    @model_validator(mode="after")
    def _drop_placeholders(self) -> MediaMetadata:
        dropped: dict[str, list[str]] = {}
        rewritten: list[str] = []
        marks: list[str] = []
        years: list[str] = []
        out: list[FilmActor] = []
        actors = self._rejoined_actors()
        for item in actors:
            scrubbed = scrub_actor_name(item.name, item.gender)
            if scrubbed.reason is not None:
                dropped.setdefault("actors", []).append(item.name)
                continue
            marks.extend(f"{scrubbed.names[0]}:{tag}" for tag in scrubbed.marks)
            years.extend(scrubbed.years)
            if scrubbed.names != [item.name]:
                rewritten.append(f"{item.name}→{'＆'.join(scrubbed.names)}")
            # (fork) 名字没有被拆分时保留 stash-box 的当前艺名与来源演员 ID.
            keep = item.model_dump(exclude={"name", "gender"}) if len(scrubbed.names) == 1 else {}
            out.extend(FilmActor(name=n, gender=item.gender, **keep) for n in scrubbed.names)
        if rewritten or dropped.get("actors"):
            self.actors = out
        dropped.update(
            {k: v for k, v in (("actors_rewritten", rewritten), ("actor_marks", marks), ("actor_years", years)) if v}
        )
        kept_directors = [name for name in self.directors if not is_placeholder_label(name)]
        if len(kept_directors) != len(self.directors):
            dropped["directors"] = [name for name in self.directors if is_placeholder_label(name)]
            self.directors = kept_directors
        for key in ("series", "studio", "publisher"):
            value = getattr(self, key)
            if value is not None and is_placeholder_label(value):
                dropped[key] = [value]
                setattr(self, key, None)
        for key, names in dropped.items():
            self.placeholder_values[key] = list(dict.fromkeys([*self.placeholder_values.get(key, []), *names]))
        return self

    def _rejoined_actors(self) -> list[FilmActor]:
        """(fork) 旧快照里被括号内的「、」拆成两段的「现名（旧名、旧名）」接回一个名字 (见 ``restore_split_names``: 先按追溯记录还原原文, 再用括号配对推断); 没有这种名字时原样返回."""
        stale = self.placeholder_values.get("actors_rewritten") or []
        groups = restore_split_names([item.name for item in self.actors], stale)
        if not groups:
            return self.actors
        first = {span[0]: (span, text) for span, text in groups}
        skipped = {i for span, _ in groups for i in span[1:]}
        out: list[FilmActor] = []
        for index, item in enumerate(self.actors):
            if index in skipped:
                continue
            found = first.get(index)
            out.append(item if found is None else item.model_copy(update={"name": normalize_actor_name(found[1])}))
        self.actors = out
        if stale:
            now = {normalize_actor_name(item.name) for item in out}
            kept = [entry for entry in stale if normalize_actor_name(entry.split("→", 1)[0]) not in now]
            if kept:
                self.placeholder_values["actors_rewritten"] = kept
            else:
                del self.placeholder_values["actors_rewritten"]
        return out

    def keep_original_actors(self, original: list[FilmActor]) -> None:
        """(fork) 记下来源给的原演员名单 (只记第一次: 清洗是幂等的, 再读不会覆盖)."""
        if self._actors_original is None:
            self._actors_original = list(original)

    @property
    def cast_cleaned(self) -> bool:
        """演员名在聚合读来源时清洗过 (``source_dump`` 与 ``model_dump`` 的 actors 不同)."""
        return self._actors_original is not None

    def source_dump(self) -> dict[str, Any]:
        """(fork) 写 ``raw`` / 第一层快照用: 同 ``model_dump``, 但演员名单是来源给的原样 (聚合读来源时清洗过的不写回, 第一层保留外部原始数据)."""
        data = self.model_dump()
        if self._actors_original is not None:
            data["actors"] = [a.model_dump() for a in self._actors_original]
        return data

    @field_validator("score_count", mode="after")
    @classmethod
    def _drop_non_positive_count(cls, value: int | None) -> int | None:
        return value if value is not None and value > 0 else None

    @field_validator("release", "release_physical", "release_digital", "release_reissue", mode="before")
    @classmethod
    def _normalize_release(cls, value: object) -> str | None:
        # 存库为 YYYY-MM-DD; ISO 日期时间只取日; 无法解析视为缺省.
        if value is None or value == "":
            return None
        if not isinstance(value, str):
            msg = "release must be a string"
            raise TypeError(msg)
        return normalize_calendar_date(value)
