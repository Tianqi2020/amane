"""用户文件的证据 (``aggregate.identity.FileWitness``) 的构建.

(fork, A1) 证据只回答「哪些站是这部片」, 且只用用户本人和文件本身给的东西: 手改锁定的身份字段、放行记录 (用户 / 站与站之间核对确认过的站)、
文件实际时长. 旧 NFO (刮削前就在的、旧软件写的) 不是可信来源 (用户 2026-12-15 / 12-19), 不再进证据: 不读文件旁的 NFO、不读库里
``raw`` 的 ``local_nfo`` 快照、不把「身份待审选了旧 NFO 那部」当用户判断; 以前的「证据胜出 / 定不下之后回退取 NFO 值或保留库里旧值」
(``apply_witness_fallback`` / ``hold_values_for_pending_identity``) 也一并删除. 旧 NFO 只在网上完全没有某个值时兜底, 见 ``handlers.legacy_nfo``.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from ..aggregate.identity import FileWitness, witness_view
from ..aggregate.product_pick import PickSettings, ProductClues, folder_names
from ..aggregate.stale import released_dims
from ..crawlers.models import FileDuration, FilmActor, MediaMetadata
from ..db.repo_types import MANUAL_FIELD_SOURCE
from ..enums import MetadataField
from ..observability import current

if TYPE_CHECKING:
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

    ``tag_rules`` / ``allow_disk`` 只为保持调用方的签名: 旧 NFO 不再读 (文件旁的与库里 ``raw`` 的快照都不读)."""
    prior = await repo.get_metadata_by_number(number, variant)
    locked = set(prior.locked_fields or []) if prior is not None else set()
    sources = dict(prior.field_sources or {}) if prior is not None else {}
    manual = [f for f in IDENTITY_FIELDS if f in locked and sources.get(f) == MANUAL_FIELD_SOURCE]
    # 手改锁: 强度 USER 只给手改的字段组成的视图; 不是手改的锁定值 (来自网上) 不是用户本人的判断, 不进证据.
    manual_values = _locked_values(prior, set(manual)) if manual and prior is not None else None
    view = witness_view(manual_values) if manual_values is not None else None
    note = f"用户手动改过并锁定了 {'、'.join(manual)}" if view is not None else ""
    duration = FileDuration(copy_seconds, duration_percent, duration_minutes) if copy_seconds else None
    released = _released_sites(prior)
    if view is None and duration is None and not released:
        return None  # 没有用户本人的值、也没有文件时长、也没有放行记录: 没有证据
    clues = ProductClues(
        folders=folder_names(bound.path, number, levels=1) if bound is not None else (),
        settings=pick or PickSettings(),
    )
    current().info(
        "file witness built",
        number=number,
        user_locked_fields=manual,
        file_duration=bool(duration),
        released_sites=sorted(released),
        legacy_nfo_used=False,
    )
    return FileWitness(view=view, clues=clues, released=released, user_note=note, file_duration=duration)


def pick_settings_of(scraping: Any) -> PickSettings:
    """同号撞片选边的阈值 (``scraping.product_pick_*`` 设置)."""
    return PickSettings(
        runtime_margin_minutes=scraping.product_pick_runtime_margin_minutes,
        min_votes=scraping.product_pick_min_votes,
        folder_min_ratio=scraping.product_pick_folder_min_ratio,
    )
