"""用户文件的证据 (``aggregate.identity.FileWitness``) 的构建与处置后的回退取值.

证据只回答「哪些站是这部片」: 旧 NFO (文件旁的, 没有文件时取 raw 里未标旧的 ``local_nfo``)、锁定字段的值、用户本人的判断
(手改锁 / 对「判为不是」的身份待审点过「是同一部」) 与文件实际时长. 它不直接给字段供值, 旧 NFO 的值仍只经导入 (读文件或用库里的快照) 进来;
唯一的例外是证据胜出或定不下之后某字段已经没有站可取 (``apply_witness_fallback``), 与 ``_fallback_local_nfo`` 同一个口径.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..aggregate.identity import (
    OVERRIDE_DECISIONS,
    FileWitness,
    Relation,
    WitnessDecision,
    compare_views,
    witness_view,
)
from ..aggregate.product_pick import PickSettings, ProductClues, folder_names
from ..aggregate.reconcile import NFO_NEVER_FIELDS
from ..aggregate.stale import current_sources, released_dims
from ..crawlers.models import FileDuration, FilmActor, MediaMetadata
from ..crawlers.sites.local_nfo import find_legacy_nfo, parse_nfo
from ..db.models import IdentityResolution, IdentityReviewStatus
from ..db.repo_types import MANUAL_FIELD_SOURCE
from ..enums import MetadataField
from .legacy_nfo import NFO_SOURCE

if TYPE_CHECKING:
    from ..aggregate import AggregateResult
    from ..db.models import MediaFile, Metadata
    from ..db.repository import Repository

#: 手改锁 / 锁定值算身份证据的字段 (其余字段的锁不说明「这份文件是哪部片」).
IDENTITY_FIELDS = tuple(
    str(f)
    for f in (
        MetadataField.TITLE,
        MetadataField.ACTORS,
        MetadataField.RUNTIME,
        MetadataField.RELEASE,
        MetadataField.STUDIO,
        MetadataField.PUBLISHER,
    )
)

#: 回退取值的标量字段 → 聚合结果 / 旧 NFO / 库里对应的属性.
_FILL_ATTRS: dict[str, tuple[str, ...]] = {
    str(MetadataField.TITLE): ("title",),
    str(MetadataField.ACTORS): ("actors",),
    str(MetadataField.TAGS): ("tags",),
    str(MetadataField.RELEASE): ("release", "release_physical", "release_digital"),
    str(MetadataField.RUNTIME): ("runtime",),
    str(MetadataField.DIRECTORS): ("directors",),
    str(MetadataField.SERIES): ("series",),
    str(MetadataField.STUDIO): ("studio",),
    str(MetadataField.PUBLISHER): ("publisher",),
    str(MetadataField.PLOT): ("plot",),
}

KEPT = "kept"
"""``AggregateResult.witness_filled`` 的取值之一: 保留库里原值 (另一个是 ``NFO_SOURCE``)."""


def _locked_values(prior: Metadata, locked: set[str]) -> MediaMetadata | None:
    """没有旧 NFO 时, 用锁定字段的当前库值合成一份比对用的内容 (没有任何锁定的身份字段则 None)."""
    values: dict[str, Any] = {}
    if str(MetadataField.TITLE) in locked and prior.title:
        values["title"] = prior.title
    if str(MetadataField.ACTORS) in locked and prior.actors:
        values["actors"] = [FilmActor(name=n) for n in prior.actors]
    if str(MetadataField.RUNTIME) in locked and prior.runtime:
        values["runtime"] = prior.runtime
    if str(MetadataField.RELEASE) in locked and prior.release:
        values["release"] = prior.release
    if str(MetadataField.STUDIO) in locked and prior.studio:
        values["studio"] = prior.studio
    if str(MetadataField.PUBLISHER) in locked and prior.publisher:
        values["publisher"] = prior.publisher
    return MediaMetadata(number=prior.number, **values) if values else None


def _overlay_manual(nfo: MediaMetadata, prior: Metadata, manual: Sequence[str]) -> MediaMetadata:
    """手改锁成立的字段以手改值为准, 覆盖到旧 NFO 上: 用户把旧 NFO 的 A 手改成了 B 就是 B, 不能拿旧 NFO 的 A 去推翻站点."""
    values = _locked_values(prior, set(manual))
    if values is None:
        return nfo
    old_view, new_view = witness_view(nfo), witness_view(values)
    if (
        old_view is not None
        and new_view is not None
        and compare_views(old_view, new_view).relation is Relation.DIFFERENT
    ):
        return values  # 手改值与旧 NFO 已是两部片: 旧 NFO 属于被改掉的那部, 其余维度 (发行日、片长) 一并不用
    updates = {k: v for k, v in values.model_dump(exclude={"number"}).items() if v not in (None, "", [])}
    if "actors" in updates:
        updates["actors"] = values.actors
    return nfo.model_copy(update=updates)


def _released_sites(prior: Any) -> dict[str, dict[str, Any]]:
    """库里记着放行的站 (站名 → 放行时的比对维度)."""
    out: dict[str, dict[str, Any]] = {}
    for key, snap in ((prior.raw or {}) if prior is not None else {}).items():
        dims = released_dims(snap)
        if dims is not None:
            out[key.split(":", 1)[0]] = dims
    return out


async def build_file_witness(
    repo: Repository,
    *,
    number: str,
    variant: str,
    bound: MediaFile | None,
    copy_seconds: float | None,
    duration_percent: float,
    duration_minutes: float,
    tag_rules: Sequence[Any] = (),
    allow_disk: bool = True,
    pick: PickSettings | None = None,
) -> FileWitness | None:
    """从库里构建用户文件的证据; 不依赖载荷带不带文件 (按条目重刮时 ``bound`` 是条目已绑定的文件). 没有可比的值时 None.

    ``allow_disk`` 为假 (离线重算) 时不去文件旁找旧 NFO, 退回用库里 ``raw`` 里的 ``local_nfo`` 快照."""
    prior = await repo.get_metadata_by_number(number, variant)
    nfo: MediaMetadata | None = None
    if bound is not None and allow_disk:
        found = await find_legacy_nfo(Path(bound.path), number)
        if found is not None:
            nfo = parse_nfo(found.content, number, tag_rules=list(tag_rules))
    if nfo is None and prior is not None:
        snapshot = current_sources(prior.raw).get(NFO_SOURCE)
        if isinstance(snapshot, Mapping):
            try:
                nfo = MediaMetadata.model_validate(snapshot)
            except ValueError:
                nfo = None
    locked = set(prior.locked_fields or []) if prior is not None else set()
    sources = dict(prior.field_sources or {}) if prior is not None else {}
    user, note = False, ""
    manual = [f for f in IDENTITY_FIELDS if f in locked and sources.get(f) == MANUAL_FIELD_SOURCE]
    # 手改锁: 强度 USER 只给手改的字段组成的子视图 (``user_view``); 旧 NFO 的其余字段仍按强度 NFO 参与 (``view``).
    # 只改了标题时, 旧 NFO 里用户没碰过的演员、发行日不能借手改锁变成「用户本人的判断」去排除站点.
    manual_values = _locked_values(prior, set(manual)) if manual and prior is not None else None
    user_view = witness_view(manual_values) if manual_values is not None else None
    if user_view is not None:
        note = f"用户手动改过并锁定了 {'、'.join(manual)}"
    if prior is not None and bound is not None and bound.id is not None:
        review = await repo.get_identity_review_by_media(bound.id)
        if (
            review is not None
            and review.status is IdentityReviewStatus.RESOLVED
            and review.resolution is IdentityResolution.NFO
        ):
            # 用户在身份待审上明确选了「是旧 NFO 那部」(「放行整理」不算): 这是用户本人的判断.
            user, note = True, "用户在身份待审上确认视频就是旧 NFO 那部"
    original_view = None
    if nfo is None and prior is not None:
        nfo = _locked_values(prior, locked)
    elif nfo is not None and prior is not None and manual:
        original_view = witness_view(nfo)
        nfo = _overlay_manual(nfo, prior, manual)
    view = witness_view(nfo) if nfo is not None else None
    duration = FileDuration(copy_seconds, duration_percent, duration_minutes) if copy_seconds else None
    released = _released_sites(prior)
    if view is None and duration is None and not released:
        return None  # 既没有可比的值、也没有文件时长、也没有放行记录: 没有证据
    clues = ProductClues(
        folders=folder_names(bound.path, number, levels=1) if bound is not None else (),
        nfo_cid=(nfo.source_url or None) if nfo is not None else None,
        settings=pick or PickSettings(),
    )
    return FileWitness(
        view=view,
        clues=clues,
        user=user,
        user_view=user_view,
        original_view=original_view,
        released=released,
        user_note=note,
        file_duration=duration,
        nfo=nfo,
    )


def pick_settings_of(scraping: Any) -> PickSettings:
    """同号撞片选边的阈值 (``scraping.product_pick_*`` 设置)."""
    return PickSettings(
        runtime_margin_minutes=scraping.product_pick_runtime_margin_minutes,
        min_votes=scraping.product_pick_min_votes,
        folder_min_ratio=scraping.product_pick_folder_min_ratio,
    )


def _value(source: Any, attr: str) -> Any:
    return getattr(source, attr, None)


async def apply_witness_fallback(
    repo: Repository, result: AggregateResult, witness: FileWitness | None, number: str, variant: str
) -> dict[str, str]:
    """用户文件的证据胜出 (对立站已排除) 或定不下 (对立站 held) 后, 没有站可取值的字段怎么办; 返回 字段 → ``local_nfo`` / ``kept``.

    - 定不下 (held) 时: 库里原值不来自对立站就保留 (``kept``, 不清空); 原值来自对立站才改用旧 NFO 的值 (来源记 ``local_nfo``, 与 ``_fallback_local_nfo`` 同口径); 旧 NFO 也没有则留空.
    - 证据胜出时: 没有站可取的字段取旧 NFO 的值, 旧 NFO 也没有的留空 (原值若是对立站给的就该清掉).
    旧 NFO 导入已经定过值的字段不会走到这里.
    """
    report = result.witness
    if witness is None or report is None:
        return {}
    decision = WitnessDecision(report["decision"])
    held = decision is WitnessDecision.HELD
    if decision not in OVERRIDE_DECISIONS and not held:
        return {}
    prior = await repo.get_metadata_by_number(number, variant) if held else None
    opposing = set(report.get("opposing", []))
    meta = result.metadata
    filled: dict[str, str] = {}
    for field_name, attrs in _FILL_ATTRS.items():
        if _value(meta, attrs[0]):
            continue
        never_nfo = field_name in {str(f) for f in NFO_NEVER_FIELDS}  # (fork) 系列不取旧 NFO
        if held and prior is not None and _value(prior, attrs[0]):
            # 定不下: 库里原值不来自对立站就保留 (不清空, 也不用旧 NFO 顶掉); 来自对立站的才往下改用旧 NFO 的值.
            origin = str(prior.field_sources.get(field_name) or "").split(":", 1)[0]
            if origin not in opposing and not (never_nfo and origin == NFO_SOURCE):
                for attr in attrs:
                    value = _value(prior, attr)
                    setattr(meta, attr, [FilmActor(name=n) for n in value] if attr == "actors" else value)
                filled[field_name] = KEPT
                if origin:
                    result.field_sources[field_name] = origin
                    meta.field_sources[field_name] = origin
                continue
        nfo_value = _value(witness.nfo, attrs[0]) if witness.nfo is not None and not never_nfo else None
        if nfo_value:
            for attr in attrs:
                setattr(meta, attr, _value(witness.nfo, attr))
            filled[field_name] = NFO_SOURCE
            result.field_sources[field_name] = NFO_SOURCE
            meta.field_sources[field_name] = NFO_SOURCE
    return filled


async def hold_values_for_pending_identity(
    repo: Repository, result: AggregateResult, number: str, variant: str
) -> dict[str, str]:
    """身份定不下 (HELD) 而大模型又明确答「视频不是网上这部」(NO, 把握够) 时: 站点给的影片字段不写入, 库里已有的值原样保留, 等人工审.

    调用方先确认这两个条件. 只动 ``_FILL_ATTRS`` 里库里已有值的字段 (锁定字段本来就不会被改写); 库里没有该条目 (第一次刮) 或某字段原值为空时没有
    可保留的, 照常写入. 返回 字段 → ``kept`` (并入 ``AggregateResult.witness_filled``). 图片、评分等非 ``_FILL_ATTRS`` 字段不在此列.
    """
    prior = await repo.get_metadata_by_number(number, variant)
    if prior is None:
        return {}
    meta = result.metadata
    kept: dict[str, str] = {}
    for field_name, attrs in _FILL_ATTRS.items():
        if not _value(prior, attrs[0]):
            continue
        for attr in attrs:
            value = _value(prior, attr)
            setattr(meta, attr, [FilmActor(name=n) for n in value] if attr == "actors" else value)
        origin = str(prior.field_sources.get(field_name) or "").split(":", 1)[0]
        if origin:
            result.field_sources[field_name] = origin
            meta.field_sources[field_name] = origin
        kept[field_name] = KEPT
    return kept
