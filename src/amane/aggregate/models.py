from dataclasses import dataclass, field
from typing import Any

from ..crawlers.models import FilmActor


@dataclass
class SourcedScore:
    # 已按来源满分归一到十分制; 原值与满分留在 raw 快照里.
    site: str
    score: float


@dataclass
class AggregatedMetadata:
    number: str

    title: str | None = None
    studio: str | None = None
    publisher: str | None = None
    release: str | None = None
    release_physical: str | None = None
    release_digital: str | None = None
    runtime: int | None = None
    series: str | None = None
    plot: str | None = None
    actors: list[FilmActor] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    directors: list[str] = field(default_factory=list)

    poster_urls: list[str] = field(default_factory=list)
    thumb_urls: list[str] = field(default_factory=list)
    trailer_urls: list[str] = field(default_factory=list)

    extrafanart_urls: dict[str, list[str]] = field(default_factory=dict)

    # 不同站点评分体系不同, 必须保留来源.
    scores: list[SourcedScore] = field(default_factory=list)

    external_ids: dict[str, str] = field(default_factory=dict)
    source_urls: dict[str, str] = field(default_factory=dict)
    field_sources: dict[str, str] = field(default_factory=dict)


@dataclass
class AggregateResult:
    metadata: AggregatedMetadata
    field_sources: dict[str, str]
    failed_sites: list[str]
    sites_queried: list[str]
    raw: dict[str, dict]
    log: str
    excluded_sources: list[dict[str, Any]] = field(default_factory=list)
    """站级身份核对排除的站 (JSON 可序列化): ``site`` / ``conflicts_with`` / ``dimensions`` / ``differences`` / ``needs_review`` 等."""
    identity_disputes: list[dict[str, Any]] = field(default_factory=list)
    """站级身份核对里存疑却没有排除的站 (平票 / 权威来源之间冲突 / 会排掉路由第一站): 取值与 raw 照旧, 只记身份待审."""
    field_disagreements: list[dict[str, Any]] = field(default_factory=list)
    """字段级比对记录 (只记录, 不改值): ``field`` / ``chosen_site`` / ``chosen`` / ``majority`` / ``values``."""
