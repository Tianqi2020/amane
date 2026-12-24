"""写 NFO 时按设置把名字换成中文版 (``name_zh.nfo_*``): 只换写进 NFO 的那份副本, 主库的原名、路径模板、文件夹名都不变.

- 片名写中文版时 ``<originaltitle>`` 写日文原名 (``NfoView.original_title``).
- 演员名换成中文版时性别表跟着改键, 去掉男演员的判断不受影响.
- 系列没激活 (本库只有 1 部, ``db/series_state.py``) 时副本里不带系列: NFO 不写 ``<series>`` 与 ``<set>``.
- 「只用可靠的」不用机翻; 没有中文版、机翻失败的退回原名.
写 NFO、算第三层依据与过期检查都用同一份副本 (``nfo_view``), 中文版变了 NFO 就算过期; 复制进库路径的与没拿到的图片 / 预告片网址也不进这份副本.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..compilation.contents import contents_line
from ..db.localized_name_models import LocalizedName, LocalizedNameStatus, NameOrigin
from ..db.models import FacetKind, Metadata
from ..db.repo_types import FacetRename
from ..enums import ActorGender, DownloadableResource, NameKind, NameNfoChoice
from ..media.nfo_obtained import obtained_url_keys, obtained_url_updates

if TYPE_CHECKING:
    from ..config import NameZhConfig
    from ..db.repository import Repository

__all__ = ["NfoView", "nfo_actor_name", "nfo_renames", "nfo_view", "usable"]


@dataclass(frozen=True, slots=True)
class NfoView:
    metadata: Metadata
    actor_genders: Mapping[str, ActorGender] | None
    original_title: str | None = None
    """片名换成中文版时的日文原名 (写 ``<originaltitle>``); 没换为空."""


def usable(row: LocalizedName | None, choice: NameNfoChoice) -> str | None:
    """按 NFO 写法取中文版; 不该用 (原名 / 失败 / 只要可靠却是机翻) 返回 ``None``."""
    if choice is NameNfoChoice.ORIGINAL or row is None or row.status is not LocalizedNameStatus.OK or not row.value:
        return None
    if choice is NameNfoChoice.ZH_RELIABLE and row.origin is NameOrigin.MACHINE:
        return None
    return row.value


async def nfo_view(
    repo: Repository,
    cfg: NameZhConfig,
    metadata: Metadata,
    actor_genders: Mapping[str, ActorGender] | None,
    download_kinds: Collection[DownloadableResource] = (),
    local_kinds: Collection[DownloadableResource] = (),
    *,
    list_sources: bool = False,
) -> NfoView:
    """``local_kinds`` 是复制进库路径的种类: 网址不进副本; ``download_kinds`` 是设置里下载的种类: 没拿到的网址不进副本
    (见 ``media/nfo_obtained.py``). ``list_sources``: 合集的简介末尾写上收录的番号 (``compilation.list_in_plot``)."""
    keys = obtained_url_keys(metadata, download_kinds, local_kinds)
    obtained = await repo.usable_resource_keys(keys) if keys else set()
    updates: dict[str, object] = dict(obtained_url_updates(metadata, download_kinds, local_kinds, obtained))
    names, genders = await _name_updates(repo, cfg, metadata, actor_genders)
    updates.update(names)
    if metadata.series and not await repo.series_active(metadata.series):
        # (fork, 12-21 系列门槛) 系列没激活 (本库只有 1 部): NFO 不写系列 (<series> 与 <set>); 项目里照常记着, 激活后下次写 NFO 才写.
        updates["series"] = None
    if list_sources and (line := await contents_line(repo, metadata)) is not None:
        updates["plot"] = f"{metadata.plot}\n\n{line}" if metadata.plot else line
    if not updates:
        return NfoView(metadata, actor_genders)
    # 只供写盘的临时副本, 不进任何会话 (不用 model_copy: 它与原对象共用 ORM 状态, 改副本会被当成改库里那一行).
    view = Metadata.model_validate({**metadata.model_dump(), **updates})
    return NfoView(view, genders, metadata.title if "title" in updates else None)


async def _name_updates(
    repo: Repository, cfg: NameZhConfig, metadata: Metadata, actor_genders: Mapping[str, ActorGender] | None
) -> tuple[dict[str, object], Mapping[str, ActorGender] | None]:
    """按 NFO 写法换成中文版的字段, 连同跟着演员名改键的性别表."""
    choices = {
        NameKind.TITLE: cfg.nfo_title,
        NameKind.ACTOR: cfg.nfo_actors,
        NameKind.SERIES: cfg.nfo_series,
        NameKind.STUDIO: cfg.nfo_studio,
        NameKind.PUBLISHER: cfg.nfo_publisher,
    }
    if not cfg.enabled or all(choice is NameNfoChoice.ORIGINAL for choice in choices.values()):
        return {}, actor_genders
    target = str(cfg.target)

    async def one(kind: NameKind, text: str | None) -> str | None:
        if not text or choices[kind] is NameNfoChoice.ORIGINAL:
            return None
        return usable((await repo.localized_names(kind, target, [text])).get(text), choices[kind])

    updates: dict[str, object] = {}
    for kind, field, text in (
        (NameKind.TITLE, "title", metadata.title),
        (NameKind.SERIES, "series", metadata.series),
        (NameKind.STUDIO, "studio", metadata.studio),
        (NameKind.PUBLISHER, "publisher", metadata.publisher),
    ):
        if (value := await one(kind, text)) is not None:
            updates[field] = value
    genders = actor_genders
    actors = list(metadata.actors or [])
    if actors and choices[NameKind.ACTOR] is not NameNfoChoice.ORIGINAL:
        rows = await repo.localized_names(NameKind.ACTOR, target, actors)
        mapped = {name: usable(rows.get(name), choices[NameKind.ACTOR]) or name for name in actors}
        if any(mapped[name] != name for name in actors):
            updates["actors"] = [mapped[name] for name in actors]
            if actor_genders is not None:
                genders = {mapped.get(name, name): gender for name, gender in actor_genders.items()}
    return updates, genders


async def nfo_actor_name(repo: Repository, cfg: NameZhConfig, name: str) -> str | None:
    """NFO 里这位演员写的中文名 (推送头像时据此找人); 写原名时为 ``None``."""
    if not cfg.enabled or cfg.nfo_actors is NameNfoChoice.ORIGINAL:
        return None
    row = (await repo.localized_names(NameKind.ACTOR, str(cfg.target), [name])).get(name)
    value = usable(row, cfg.nfo_actors)
    return value if value != name else None


_RENAME_KINDS: dict[FacetKind, NameKind] = {
    FacetKind.ACTOR: NameKind.ACTOR,
    FacetKind.SERIES: NameKind.SERIES,
    FacetKind.STUDIO: NameKind.STUDIO,
    FacetKind.PUBLISHER: NameKind.PUBLISHER,
}


async def nfo_renames(repo: Repository, cfg: NameZhConfig, renames: list[FacetRename]) -> list[FacetRename]:
    """分类改名同步 NFO 时, 写中文版的字段把新旧名都换成 NFO 里实际写的名字; 换完相同的不再补丁."""
    if not cfg.enabled:
        return renames
    choices = {
        NameKind.ACTOR: cfg.nfo_actors,
        NameKind.SERIES: cfg.nfo_series,
        NameKind.STUDIO: cfg.nfo_studio,
        NameKind.PUBLISHER: cfg.nfo_publisher,
    }
    out: list[FacetRename] = []
    for rename in renames:
        kind = _RENAME_KINDS.get(rename.kind)
        if kind is None or choices[kind] is NameNfoChoice.ORIGINAL:
            out.append(rename)
            continue
        rows = await repo.localized_names(kind, str(cfg.target), [rename.old, rename.new, *rename.extra])

        def shown(text: str, rows: Mapping[str, LocalizedName] = rows, kind: NameKind = kind) -> str:
            return usable(rows.get(text), choices[kind]) or text

        mapped = rename.model_copy(
            update={"old": shown(rename.old), "new": shown(rename.new), "extra": [shown(x) for x in rename.extra]}
        )
        if mapped.old != mapped.new or mapped.extra:
            out.append(mapped)
    return out
