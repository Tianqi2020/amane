"""stash-box 影片来源: JAVStash (日本片) 与 StashDB (欧美片).

规则 (站点规则与接口行为见 ``crawlers/stashbox`` 与 docs/dev/crawlers.md):
- 只按番号 / 日期 / 指纹检索, 不取简介与图片, 不用站内搜索.
- 同号多部时只按文件时长选 (场景时长与指纹时长都算), 选不出唯一一部就不猜, 返回 None.
- 缺 ``api_token`` 或 ``api_user`` 不发请求.
"""

import re
from typing import override
from urllib.parse import urlsplit

from ...enums import ActorGender, SiteName
from ...net.connectivity import ConnectivityOutcome
from ...plugins.models import SourceTrait
from ..base import Crawler, CrawlerProfile
from ..http import capture_detail
from ..models import FetchOptions, FilmActor, MediaMetadata, SearchQuery
from ..parsing import WesternNumber, fold_name, fold_studio, is_same_number, parse_western_number
from ..stashbox import StashBoxClient
from ..stashbox.models import GENDERS, Appearance, Scene
from ..stashbox.site import build_client, missing_credential, probe
from .theporndb import narrow_by_title
from .theporndb_api import SceneRecord

PER_PAGE = 25
"""按番号 / 指纹检索的每页条数; 同号条目远少于此."""

DATE_PER_PAGE = 100
"""按发布日期检索欧美片的每页条数: 同一天各厂发布的条目多, 只取第 1 页."""

_DASHLESS = re.compile(r"^(?P<prefix>.*?[A-Za-z])(?P<digits>\d+)$")

_EDITORIAL_TAG_MARK = "※"
"""JAVStash 用 ``※`` 开头的标签标记编辑状态 (如缺出演者), 不是影片标签."""


def code_candidates(number: str) -> list[str]:
    """检索用的 code 写法: JAVStash 的 code 是带短横线的大写番号, 入参无短横线时先试补上短横线的写法."""
    text = number.strip().upper()
    if not text:
        return []
    candidates = [text]
    if "-" not in text and (match := _DASHLESS.match(text)) is not None:
        candidates.insert(0, f"{match['prefix']}-{match['digits']}")
    return candidates


def runtime_minutes(seconds: int | None) -> int | None:
    """秒 → 分钟 (四舍五入); 缺省与不足 30 秒视为没有时长."""
    if seconds is None or seconds <= 0:
        return None
    return round(seconds / 60) or None


def actor_of(appearance: Appearance) -> FilmActor | None:
    """出演记录 → 出演者: 名字取该片署名 (``as``), 档案名不同时记为当前艺名; 无名字时为 None."""
    performer = appearance.performer
    name = appearance.as_name or performer.name
    if not name.strip():
        return None
    # 已合并的档案: 档案 ID 指向被删除的记录, 取合并目标; 目标的名字未知, 不写当前艺名.
    merged = performer.deleted and bool(performer.merged_into_id)
    current = None
    if not merged and performer.name and fold_name(performer.name) != fold_name(name):
        current = performer.name
    person_id = (performer.merged_into_id if merged else performer.id) or None
    return FilmActor(
        name=name,
        gender=GENDERS.get(performer.gender, ActorGender.UNKNOWN),
        current_name=current,
        source_person_id=person_id,
    )


def pick_by_duration(scenes: list[Scene], query: SearchQuery) -> Scene | None:
    """同号多部时按文件时长选: 场景时长或其任一指纹时长落在容差内的恰好一部才算; 无文件时长或选不出唯一一部返回 None."""
    duration = query.file_duration
    if duration is None:
        return None
    matched = [
        scene
        for scene in scenes
        if any(
            duration.matches(runtime_minutes(seconds)) is True
            for seconds in (scene.duration, *(fp.duration for fp in scene.fingerprints))
        )
    ]
    return matched[0] if len(matched) == 1 else None


def studio_names(scene: Scene) -> list[str]:
    """场景所属片商名与上级片商名."""
    if scene.studio is None:
        return []
    names = [scene.studio.name]
    if scene.studio.parent is not None:
        names.append(scene.studio.parent.name)
    return [name for name in names if name]


def pick_western(scenes: list[Scene], number: WesternNumber, file_path: str | None) -> Scene | None:
    """同日检索结果里按片商 (场景或上级片商) 筛选, 只认唯一命中; 多条时用文件名做标题包含性校验."""
    candidates = [scene for scene in scenes if number.studio in {fold_studio(name) for name in studio_names(scene)}]
    if len(candidates) <= 1:
        return candidates[0] if candidates else None
    # ``narrow_by_title`` 只读 ``title``; 用同名记录承载后按序号取回.
    narrowed = narrow_by_title(
        [SceneRecord(id=str(index), title=scene.title) for index, scene in enumerate(candidates)], file_path
    )
    return candidates[int(narrowed.id)] if narrowed is not None else None


#: (fork) 多名导演写在一个字符串里, 逗号或顿号隔开; 人名后缀前的逗号 (``, Jr.``) 不是分隔.
_DIRECTOR_SEP = re.compile(r"[,，、](?!\s*(?:Jr|Sr|II|III|IV)\b)", re.IGNORECASE)


def split_directors(text: str) -> list[str]:
    return [name for part in _DIRECTOR_SEP.split(text) if (name := part.strip())]


def to_metadata(scene: Scene, number: str, host: str) -> MediaMetadata:
    """场景 → 元数据. 不填简介与任何图片 / 预告 (这两站不作简介与图片来源); ``number`` 用检索时的番号."""
    actors = [actor for appearance in scene.performers if (actor := actor_of(appearance)) is not None]
    return MediaMetadata(
        number=number,
        title=scene.title or None,
        actors=actors,
        studio=scene.studio.name if scene.studio and scene.studio.name else None,
        release=scene.release_date or scene.date or None,
        runtime=runtime_minutes(scene.duration),
        tags=[tag.name for tag in scene.tags if tag.name and not tag.name.startswith(_EDITORIAL_TAG_MARK)],
        directors=split_directors(scene.director),
        external_id=scene.id or None,
        source_url=f"https://{host}/scenes/{scene.id}" if scene.id and host else None,
    )


class StashBoxCrawler(Crawler):
    """JAVStash / StashDB 共用实现; 子类只给 ``profile``."""

    @override
    async def check_connectivity(self) -> ConnectivityOutcome:
        """探测站点首页 (不发 GraphQL 查询); 缺凭据时不发请求."""
        return await probe(self.client, self.config, self.base_url)

    async def fetch(self, query: SearchQuery, options: FetchOptions | None = None) -> MediaMetadata | None:
        with capture_detail():
            return await self._fetch_detail(query)

    async def _fetch_detail(self, query: SearchQuery) -> MediaMetadata | None:
        if self.config is None or missing_credential(self.config) is not None:
            return None
        api = build_client(self.client, self.config, endpoint=self.base_url, site=str(self.name))
        host = urlsplit(self.base_url).netloc
        scene = await self._find(api, query)
        return to_metadata(scene, query.number, host) if scene is not None else None

    async def _find(self, api: StashBoxClient, query: SearchQuery) -> Scene | None:
        if query.file_hash and SourceTrait.USES_FILE_HASH in self._profile.traits:
            hit = await self._by_fingerprint(api, query)
            if hit is not None:
                return hit
        western = parse_western_number(query.number)
        if western is not None:
            return await self._by_date(api, query, western)
        return await self._by_code(api, query)

    async def _by_fingerprint(self, api: StashBoxClient, query: SearchQuery) -> Scene | None:
        """oshash 命中即同一文件; 命中多部 (不应出现) 时不猜, 继续按番号检索."""
        page = await api.query_scenes(
            {
                "fingerprints": {"value": [query.file_hash], "modifier": "INCLUDES"},
                "page": 1,
                "per_page": PER_PAGE,
            }
        )
        scenes = [scene for scene in page.scenes if not scene.deleted] if page is not None else []
        if len(scenes) > 1:
            self.logger.info("fingerprint matched several scenes, falling back to code", number=query.number)
        return scenes[0] if len(scenes) == 1 else None

    async def _by_code(self, api: StashBoxClient, query: SearchQuery) -> Scene | None:
        for code in code_candidates(query.number):
            page = await api.query_scenes(
                {"code": {"value": code, "modifier": "EQUALS"}, "page": 1, "per_page": PER_PAGE}
            )
            scenes = (
                [s for s in page.scenes if not s.deleted and is_same_number(s.code, query.number)]
                if page is not None
                else []
            )
            if not scenes:
                continue
            if len(scenes) == 1:
                return scenes[0]
            picked = pick_by_duration(scenes, query)
            if picked is None:
                self.logger.info(
                    "same number matches several scenes, no unique duration match",
                    number=query.number,
                    count=len(scenes),
                    has_file_duration=query.file_duration is not None,
                )
            return picked
        return None

    async def _by_date(self, api: StashBoxClient, query: SearchQuery, western: WesternNumber) -> Scene | None:
        page = await api.query_scenes(
            {
                "date": {"value": western.date, "modifier": "EQUALS"},
                "page": 1,
                "per_page": DATE_PER_PAGE,
            }
        )
        scenes = [scene for scene in page.scenes if not scene.deleted] if page is not None else []
        picked = pick_western(scenes, western, query.file_path)
        if picked is None and scenes:
            self.logger.info("dated number has no unique studio match", number=query.number, count=len(scenes))
        return picked

    @override
    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        raise NotImplementedError("StashBoxCrawler overrides fetch()")

    @override
    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        raise NotImplementedError("StashBoxCrawler overrides fetch()")


class JavStashCrawler(StashBoxCrawler):
    """JAVStash (日本片): 只按番号查, 不按指纹 (2026-12-17 实测 43 个本地文件的 oshash 无一命中)."""

    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(name=SiteName.JAVSTASH, base_url="https://javstash.org/graphql")


class StashDbCrawler(StashBoxCrawler):
    """StashDB (欧美片): 先按 oshash 指纹, 再按番号 / 日期."""

    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.STASHDB,
            base_url="https://stashdb.org/graphql",
            traits=frozenset({SourceTrait.USES_FILE_HASH}),
        )
