"""按站点顺序单源字段填空; 头像源优先拼接 image_urls."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from ..crawlers.actor import ActorMetadata
from ..enums import ActorGender, SiteName
from ..parsing.alias_clean import clean_actor_aliases  # (fork)
from ..parsing.bio_text import not_intro_tagline  # (fork)
from .actor_basis import BASIS_SUFFIX, parse_basis  # (fork)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


# 先到先得 (空才填). source_urls 为多源字典, 不在此列.
# (fork)
PROFILE_FIELDS: tuple[str, ...] = (
    "birthday",
    "birthplace",
    "height",
    "bust",
    "waist",
    "hip",
    "cup",
    "overview",
    "tagline",
)
"""(fork) 演员的资料标量字段 (性别以外); 撤回合并与拆分撤下 / 放回的就是这几项."""
_SCALAR_FIELDS: tuple[str, ...] = ("gender", *PROFILE_FIELDS)


class AggregatedActor(BaseModel):
    aliases: list[str] = Field(default_factory=list)
    gender: ActorGender = ActorGender.UNKNOWN
    birthday: str | None = None
    birthplace: str | None = None
    height: int | None = None
    bust: int | None = None
    waist: int | None = None
    hip: int | None = None
    cup: str | None = None
    overview: str | None = None
    tagline: str | None = None
    image_urls: list[str] = Field(default_factory=list)
    provider_ids: dict[str, str] = Field(default_factory=dict)
    id_claims: dict[str, dict[str, str]] = Field(default_factory=dict, exclude=True)
    """(fork) 本次聚合里 键 -> 站点 -> 该站给的编号, 写回时计票用 (``actor_id_vote.py``); 不落库."""
    source_urls: dict[str, str] = Field(default_factory=dict)
    field_sources: dict[str, str] = Field(default_factory=dict)
    raw: dict[str, dict[str, object]] = Field(default_factory=dict)


def _scalar_empty(field: str, value: object) -> bool:
    # gender 的 unknown 视为可被填空覆盖.
    if field == "gender":
        return value in (None, "", ActorGender.UNKNOWN)
    return value in (None, "")


def _dedupe_preserve(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if not item or item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out


def merge_actor_metadata(
    results: Mapping[SiteName, ActorMetadata | None], *, profile_sites: list[SiteName], image_sites: list[SiteName]
) -> AggregatedActor:
    """单源字段按 profile_sites 填空. aliases 为各站 name + aliases 并集, 站点显示名不当身份.

    image_urls: image_sites 优先, 再资料来源附图, 去重保序.
    """
    out = AggregatedActor()

    # 标量与 aliases 按 profile_sites 填空.
    for site in profile_sites:
        meta = results.get(site)
        if meta is None:
            continue
        out.raw[site] = meta.model_dump(exclude_none=False)
        for field in _SCALAR_FIELDS:
            current = getattr(out, field)
            value = getattr(meta, field)
            if _scalar_empty(field, current) and not _scalar_empty(field, value):
                setattr(out, field, value)
                out.field_sources[field] = site
        if meta.name or meta.aliases:
            out.aliases = _dedupe_preserve(
                [*out.aliases, *clean_actor_aliases(meta.name or ""), *meta.aliases]
            )  # (fork)
        if meta.provider_ids:
            for k, v in meta.provider_ids.items():
                out.provider_ids.setdefault(k, v)
                out.id_claims.setdefault(k, {})[str(site)] = v  # (fork)
        if meta.source_url:
            out.source_urls.setdefault(site, meta.source_url)

    # 头像: image_sites 优先, 再资料来源附图.
    image_order = [*image_sites, *[s for s in profile_sites if s not in image_sites]]
    images: list[str] = []
    for site in image_order:
        meta = results.get(site)
        if meta is None:
            continue
        if site not in out.raw:
            out.raw[site] = meta.model_dump(exclude_none=False)
        if meta.source_url:
            out.source_urls.setdefault(site, meta.source_url)
        if meta.image_urls:
            images.extend(meta.image_urls)
    out.image_urls = _dedupe_preserve(images)
    if out.image_urls and "image_urls" not in out.field_sources:
        for site in image_order:
            meta = results.get(site)
            if meta and meta.image_urls:
                out.field_sources["image_urls"] = site
                break

    return out


def first_known_gender(
    results: Mapping[SiteName, ActorMetadata | None], *, profile_sites: Sequence[SiteName]
) -> ActorGender | None:
    """沿资料来源顺序取第一个非 unknown 的性别, 无则返回 None.

    与 ``merge_actor_metadata`` 的 gender 填空同序, 因此段间据此裁站用的就是本次聚合结果的性别.
    """
    for site in profile_sites:
        meta = results.get(site)
        if meta is None:
            continue
        if meta.gender not in (None, ActorGender.UNKNOWN):
            return meta.gender
    return None


def merge_actor_rows_fill_empty(target: AggregatedActor, source: AggregatedActor) -> AggregatedActor:
    for field in _SCALAR_FIELDS:
        if _scalar_empty(field, getattr(target, field)) and not _scalar_empty(field, getattr(source, field)):
            setattr(target, field, getattr(source, field))
            src = source.field_sources.get(field)
            if src:
                target.field_sources.setdefault(field, src)
    target.aliases = _dedupe_preserve([*target.aliases, *source.aliases])
    target.image_urls = _dedupe_preserve([*target.image_urls, *source.image_urls])
    for k, v in source.provider_ids.items():
        target.provider_ids.setdefault(k, v)
    for k, v in source.source_urls.items():
        target.source_urls.setdefault(k, v)
    for site, payload in source.raw.items():
        target.raw.setdefault(site, payload)
    for field, site in source.field_sources.items():
        if not _outdated_basis(target, field, site):  # (fork)
            target.field_sources.setdefault(field, site)
    return target


def _outdated_basis(target: AggregatedActor, key: str, text: str) -> bool:
    """(fork) 库里留着的采用依据 (``<字段>#basis``) 记的取值与合并后的值不一样: 值已换过, 依据不再带回来."""
    if not key.endswith(BASIS_SUFFIX):
        return False
    basis = parse_basis(text)
    return basis is None or basis[2] != str(getattr(target, key.removesuffix(BASIS_SUFFIX), None))


def merge_actor_scrape_result(fetched: AggregatedActor, current: AggregatedActor) -> AggregatedActor:
    """刮削写回: 本次结果优先, 空位由库内值兜底; 站点快照按本次结果覆盖.

    ``image_urls`` 同样以本次结果为准, 手工裁剪与编辑由 ``ActorField.IMAGE_URLS`` 锁保护;
    别名仍与库内并集 (别名行还承载影片名单解析与用户手改, 无来源标记), 收缩由别名的锁承担.
    (fork) 一句话介绍只有名字或年份的不留: 来源给的在 ``ActorMetadata`` 校验时已挡掉, 这里清的是库里以前写进去、被兜底带回来的.
    """
    merged = merge_actor_rows_fill_empty(fetched.model_copy(deep=True), current)
    if not_intro_tagline(merged.tagline):
        merged.tagline = None
        merged.field_sources.pop("tagline", None)
    if fetched.image_urls:
        merged.image_urls = list(fetched.image_urls)
    return merged
