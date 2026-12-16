"""(fork) 按部分重刮 (``ScrapePayload.parts``): 范围、步骤开关与要补抓的站. 接在 ``handlers/scrape.py`` 的各步骤上.

刮削仍是同一条流水线; ``parts`` 非空时只改三件事:
- 请求: 除 ``only_sites`` 点名的站与 (图片部分缺封面候选时) 没有快照的图片站外, 所有站只用库里的快照;
- 步骤: 范围外的步骤 (翻译 / 图片 / 旧 NFO 导入 / 演员后继) 不做;
- 落库: 范围外的字段保持库里现值 (``Repository.upsert_metadata(keep_fields=, keep_links=)``).
"""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..aggregate import anchor_priority, compile_priority
from ..aggregate.stale import IDENTITY_MARK
from ..config.manager import HotSettings
from ..enums import MetadataField
from ..parsing import ContentType
from .models import ScrapePart, ScrapePayload

IMAGE_FIELDS = frozenset(
    {MetadataField.POSTER_URLS, MetadataField.THUMB_URLS, MetadataField.TRAILER_URLS, MetadataField.EXTRAFANART}
)
"""图片部分的字段."""

TRANSLATION_FIELDS = frozenset({MetadataField.TITLE, MetadataField.PLOT, MetadataField.TAGS})
"""翻译部分的字段 (``translate_fields`` 里的标题 / 简介, 加标签的翻译与类别收敛)."""

_TEXT_FIELDS = frozenset(MetadataField) - IMAGE_FIELDS


@dataclass(frozen=True, slots=True)
class PartsScope:
    parts: frozenset[ScrapePart] = frozenset()

    @classmethod
    def of(cls, payload: ScrapePayload) -> PartsScope:
        return cls(frozenset(payload.parts))

    @property
    def active(self) -> bool:
        """是否按部分重刮; 否则整部, 各开关都为真."""
        return bool(self.parts)

    @property
    def reads_text(self) -> bool:
        """旧 NFO 导入、还原打码字词、写还原记录: 只在会改文本字段的部分里做."""
        return not self.parts or bool(self.parts & {ScrapePart.metadata, ScrapePart.translation})

    @property
    def reconciles_nfo(self) -> bool:
        """旧 NFO 与网上逐字段核对 (判定行、来历里的旧 NFO 一步) 只跟元数据部分一起做; 只重译时旧 NFO 只当来源读, 不重判."""
        return not self.parts or ScrapePart.metadata in self.parts

    @property
    def translates(self) -> bool:
        return self.reads_text

    @property
    def images(self) -> bool:
        return not self.parts or ScrapePart.images in self.parts

    @property
    def actor_followups(self) -> bool:
        """新演员的刮削后继只跟着演员字段走 (元数据部分)."""
        return not self.parts or ScrapePart.metadata in self.parts

    @property
    def fields(self) -> frozenset[MetadataField]:
        """会写库的字段."""
        if not self.parts:
            return frozenset(MetadataField)
        out: set[MetadataField] = set()
        if ScrapePart.metadata in self.parts:
            out |= _TEXT_FIELDS
        if ScrapePart.translation in self.parts:
            out |= TRANSLATION_FIELDS
        if ScrapePart.images in self.parts:
            out |= IMAGE_FIELDS
        return frozenset(out)

    @property
    def keep_fields(self) -> frozenset[MetadataField]:
        """范围外、保持库里现值的字段."""
        return frozenset(MetadataField) - self.fields

    @property
    def keep_links(self) -> bool:
        """外部 ID 与来源网址只跟元数据部分一起改."""
        return bool(self.parts) and ScrapePart.metadata not in self.parts


def image_sites(route: Sequence[str], content_type: ContentType, hot: HotSettings) -> list[str]:
    """图片字段 (海报 / 封面 / 剧照 / 预告片) 取值链上的站 (保序去重): 用户把某站从这些字段里排除后它不在其中."""
    scraping = hot.scraping
    chains = compile_priority(
        route,
        anchor_priority(
            scraping.field_priority, scraping.preferred_sites.get(content_type, []), scraping.preferred_fields
        ),
        scraping.field_blacklist,
    )
    return list(dict.fromkeys(str(site) for field in IMAGE_FIELDS for site in chains[field]))


_BARRED_STATES = frozenset({"excluded", "held"})
"""身份核对判为别的片 / 待审的快照不能给库值供图, 不算有封面候选 (同 ``lineage.recorder.BARRED_STATES``)."""


def _identity_state(snap: Mapping[str, Any]) -> str | None:
    mark = snap.get(IDENTITY_MARK)
    return str(mark["state"]) if isinstance(mark, Mapping) and mark.get("state") else None


def covers_missing(raw: Mapping[str, Any] | None) -> bool:
    """库里没有任何站的快照给出封面候选 (``thumb_urls``): 这时图片部分才允许为补候选发请求."""
    return not any(
        isinstance(snap, Mapping) and snap.get("thumb_urls") and _identity_state(snap) not in _BARRED_STATES
        for snap in (raw or {}).values()
    )


def sites_without_snapshot(raw: Mapping[str, Any] | None, sites: Collection[str]) -> list[str]:
    """``sites`` 里库里完全没有快照 (含带语言的节点) 的站; 有快照 (哪怕是失败标记) 的不算, 要补它们由用户点名."""
    have = {key.split(":", 1)[0] for key in (raw or {})}
    return [site for site in sites if site not in have]


def clean_site_names(values: Sequence[str]) -> list[str]:
    """提交入口的站名清理: 去空白、去空串、去重保序 (站名是否存在不在这里查, 不认识的站在刮削里不起作用)."""
    return list(dict.fromkeys(name.strip() for name in values if name.strip()))
