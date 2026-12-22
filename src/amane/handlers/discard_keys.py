"""(fork) 弃置记录与钥匙表: 旧记录只有密码指纹的补钥匙编号, 按编号统计每把钥匙还有多少个包在用."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from pydantic import ValidationError

from ..config.manager import DiscardPackKind
from ..db.discard import DiscardedArchive, DiscardRecord

if TYPE_CHECKING:
    from ..config import DiscardConfig
    from ..db.models import DiscardPack, Metadata
    from ..db.repository import Repository

_FIELDS = {
    DiscardPackKind.VIDEO: ("password_id", "key_id"),
    DiscardPackKind.DATA: ("data_password_id", "data_key_id"),
    DiscardPackKind.INTERNAL: ("internal_password_id", "internal_key_id"),
}


async def _discarded(repo: Repository) -> list[tuple[Metadata, DiscardRecord]]:
    found: list[tuple[Metadata, DiscardRecord]] = []
    offset = 0
    while True:
        batch, _total = await repo.list_metadata(offset=offset, limit=500, discarded=True)
        for film in batch:
            try:
                found.append((film, DiscardRecord.model_validate(film.discard or {})))
            except ValidationError:
                continue
        offset += len(batch)
        if len(batch) < 500:
            return found


def _fill(config: DiscardConfig, archive: DiscardedArchive) -> bool:
    changed = False
    for fingerprint_field, key_field in _FIELDS.values():
        fingerprint = getattr(archive, fingerprint_field)
        if fingerprint is None or getattr(archive, key_field) is not None:
            continue
        word = config.find_password(None, fingerprint)
        key_id = config.key_id_for(word) if word else None
        if key_id is not None:
            setattr(archive, key_field, key_id)
            changed = True
    return changed


async def backfill_discard_key_ids(repo: Repository, config: DiscardConfig) -> int:
    """旧记录按指纹补钥匙编号 (可重复跑), 返回改了几部."""
    changed = 0
    for film, record in await _discarded(repo):
        results = [await asyncio.to_thread(_fill, config, archive) for archive in record.archives]
        if any(results) and film.id is not None:
            await repo.set_discard_record(film.id, record)
            changed += 1
    return changed


async def packs_by_key(repo: Repository, config: DiscardConfig) -> dict[str, list[DiscardPack]]:
    """钥匙编号 -> 用它的包登记 (含已退役). 只有指纹的旧行按指纹认钥匙."""
    packs = await repo.list_discard_packs()
    fingerprints = {p.password_id for p in packs if p.key_id is None and p.password_id is not None}

    def resolve() -> dict[str, str]:
        found: dict[str, str] = {}
        for fingerprint in fingerprints:
            word = config.find_password(None, fingerprint)
            key_id = config.key_id_for(word) if word else None
            if key_id is not None:
                found[fingerprint] = key_id
        return found

    by_fingerprint = await asyncio.to_thread(resolve)
    owned: dict[str, list[DiscardPack]] = {}
    for pack in packs:
        key_id = pack.key_id or by_fingerprint.get(pack.password_id or "")
        if key_id is not None:
            owned.setdefault(key_id, []).append(pack)
    return owned


async def pack_key_usage(repo: Repository, config: DiscardConfig) -> dict[str, dict[DiscardPackKind, int]]:
    """钥匙编号 -> 各种包里还有多少个在用它. 按包登记数 (删掉弃置片数据后仍在), 已退役的不算."""
    usage: dict[str, dict[DiscardPackKind, int]] = {}
    for key_id, packs in (await packs_by_key(repo, config)).items():
        for pack in packs:
            if pack.retired_at is None:
                counts = usage.setdefault(key_id, {})
                kind = DiscardPackKind(pack.kind)
                counts[kind] = counts.get(kind, 0) + 1
    return usage
