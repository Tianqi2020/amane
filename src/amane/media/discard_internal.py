"""(fork) 弃置片的 ``.internal`` 包: 本机缓存目录里这部片的文件 (封面、海报、剧照、预告片、超分成品) 打成一个包放到 115 待上传目录.

用户 12-21 追加的口径: 弃置后本机只保留和系列补全里「没下载的片」一样的那一份记录 (加弃置标记与包的映射), 其余文件离开本机.
顺序固定: 打包 -> 重新打开校验 -> 记录写进弃置记录 -> 才删本机文件与资源行. ``discarded/`` 只是中转 (还没打包成功的放着).
取消弃置时从包里还原到原路径、资源行放回. 别的没弃置的片或演员也在引用的文件不打包也不删.
包内: ``manifest.json`` (``format_version``、番号版本、每条资源行与它的文件清单) 加按序号命名的文件.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog

from ..config.manager import DiscardPackKind
from ..db.discard import PackFile
from ..library import fsops, outputs
from ..library.discard_pack import (
    INTERNAL_FORMAT_VERSION,
    internal_path_for,
    open_tool,
    pack_tool,
)
from ..library.pack_io import extract_pack, measure_pack, read_member
from ..library.pack_locate import PackNotFound, locate_pack
from ..library.rar import RarError, RarTool, password_fingerprint
from .discard_data import film_resource_refs, live_refs
from .packs import Packed, PackJob, pack_files, withdraw_packs
from .resource_store import (
    DISCARDED_DIRNAME,
    DISCARDED_RESOURCES,
    DISCARDED_SR,
    META_SR_LEGACY,
    ResourceStore,
    _sha256_file,
    _url_hash,
    is_discarded_rel,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from ..config import DiscardConfig
    from ..db.discard import DiscardedArchive, DiscardRecord
    from ..db.models import DiscardPack, Metadata, Resource
    from ..db.repository import Repository
    from ..library.pack_io import PackMember

logger = structlog.get_logger()

MANIFEST_NAME = "manifest.json"


@dataclass(frozen=True, slots=True)
class CachedFile:
    """一条资源行在本机的一个文件: ``tree`` 是缓存树名, ``rel`` 是树内的原相对路径 (不带 ``discarded/``), ``path`` 是现在的位置."""

    tree: str
    rel: str
    path: Path
    size: int


@dataclass(frozen=True, slots=True)
class CachedRow:
    row: Resource
    files: list[CachedFile]


@dataclass(slots=True)
class PackOutcome:
    packs: list[Path] = field(default_factory=list)
    """本次写出的包."""
    moved_away: list[Path] = field(default_factory=list)
    """记录过、现在不在本机的包 (多半传到 115 了): 有一个就整部跳过, 什么都没写、没删."""
    files_removed: int = 0
    failures: int = 0


def _original(rel: str) -> str:
    """``discarded/`` 里的路径对应的原树内相对路径."""
    for prefix in (f"{DISCARDED_RESOURCES}/", f"{DISCARDED_SR}/"):
        if rel.startswith(prefix):
            return rel.removeprefix(prefix)
    return rel


def _row_files(store: ResourceStore, row: Resource) -> list[CachedFile]:
    found: list[CachedFile] = []

    def add(tree: str, path: Path, rel: str) -> None:
        if store.contains(path) and path.is_file():
            found.append(CachedFile(tree, _original(rel), path, path.stat().st_size))

    add("resources", store.full_path(row), row.file_path)
    for key in ("sr", META_SR_LEGACY):
        block = (row.meta or {}).get(key)
        info = block.get("file") if isinstance(block, dict) else None
        rel = info.get("path") if isinstance(info, dict) else None
        if isinstance(rel, str):
            add("resources-sr", (store.data_dir if is_discarded_rel(rel) else store.sr_dir) / rel, rel)
    return found


async def collect_cached(store: ResourceStore, refs: list[str], shared: set[str]) -> list[CachedRow]:
    """这些引用里在本机还有文件、且没有别的没弃置的片 / 演员在用的资源."""
    rows: dict[str, Resource] = {}
    for ref in refs:
        row = await store.row_for_ref(ref)
        if row is not None and not ({row.url, f"/api/resources/{_url_hash(row.url)}"} & shared):
            rows.setdefault(row.url, row)
    result: list[CachedRow] = []
    for row in rows.values():
        files = await asyncio.to_thread(_row_files, store, row)
        if files:
            result.append(CachedRow(row, files))
    return result


def _row_json(row: Resource) -> dict[str, Any]:
    meta = json.loads(json.dumps(row.meta or {}, default=str))
    for key in ("sr", META_SR_LEGACY):
        block = meta.get(key)
        info = block.get("file") if isinstance(block, dict) else None
        if isinstance(info, dict) and isinstance(info.get("path"), str):
            info["path"] = _original(info["path"])
    return {
        "url": row.url,
        "file_path": _original(row.file_path),
        "content_hash": row.content_hash,
        "size": row.size,
        "mime_type": row.mime_type,
        "meta": meta,
        "downloaded_at": row.downloaded_at.isoformat() if row.downloaded_at else None,
    }


def _members(film: Metadata, items: list[CachedRow]) -> list[PackMember]:
    entries: list[PackMember] = []
    resources = []
    number = 0
    for item in items:
        files = []
        for cached in item.files:
            number += 1
            name = f"f{number:04d}{cached.path.suffix.lower()}"
            entries.append((name, cached.path))
            files.append({"member": name, "tree": cached.tree, "rel": cached.rel, "size": cached.size})
        resources.append({**_row_json(item.row), "files": files})
    manifest = {
        "format_version": INTERNAL_FORMAT_VERSION,
        "project": "amane",
        "number": film.number,
        "variant": film.variant,
        "resources": resources,
    }
    return [(MANIFEST_NAME, json.dumps(manifest, ensure_ascii=False, indent=2, default=str).encode("utf-8")), *entries]


def _covers(pack: Path, tool: Any, items: list[CachedRow], require_sums: bool) -> bool:
    """解开 ``pack`` 核对: 要删的每个本机文件在包里都有一份内容相同的."""
    with tempfile.TemporaryDirectory(prefix="amane-verify-") as temp:
        root = Path(temp)
        extract_pack(pack, root, tool, require_sums=require_sums)
        manifest = json.loads((root / MANIFEST_NAME).read_text(encoding="utf-8"))
        packed: dict[tuple[str, str, str], Path] = {}
        for resource in manifest["resources"]:
            for entry in resource["files"]:
                packed[(resource["url"], entry["tree"], entry["rel"])] = root / Path(entry["member"]).name
        for item in items:
            for cached in item.files:
                member = packed.get((item.row.url, cached.tree, cached.rel))
                if member is None or not member.is_file() or _sha256_file(member) != _sha256_file(cached.path):
                    return False
    return True


def _transit(store: ResourceStore, items: list[CachedRow]) -> list[CachedRow]:
    root = store.data_dir / DISCARDED_DIRNAME
    kept = [CachedRow(item.row, [f for f in item.files if f.path.is_relative_to(root)]) for item in items]
    return [item for item in kept if item.files]


async def _check_covers(pack: Path, tool: Any, items: list[CachedRow], *, require_sums: bool) -> None:
    try:
        ok = await asyncio.to_thread(_covers, pack, tool, items, require_sums)
    except (KeyError, ValueError, OSError) as exc:
        raise RarError(f"{pack.name}: 包读不出来, 没有删任何东西 ({exc})") from exc
    if not ok:
        raise RarError(f"{pack.name}: 包里不含本机现在的文件 (不一致), 没有删任何东西")


async def _still_needed(repo: Repository, film_id: int) -> set[str]:
    """别的弃置片还没打包、却也引用着的资源: 本机文件留给它打包, 打完再删."""
    from ..db.discard import DiscardRecord

    needed: set[str] = set()
    offset = 0
    while True:
        batch, _total = await repo.list_metadata(offset=offset, limit=500, discarded=True)
        for other in batch:
            if other.id == film_id:
                continue
            record = DiscardRecord.model_validate(other.discard or {})
            if record.archives and all(a.internal_path for a in record.archives):
                continue
            needed.update(film_resource_refs(other))
        offset += len(batch)
        if len(batch) < 500:
            return needed


async def pack_internal(
    repo: Repository,
    store: ResourceStore,
    config: DiscardConfig,
    film: Metadata,
    record: DiscardRecord,
    *,
    live: set[str] | None = None,
    transit_only: bool = False,
) -> PackOutcome:
    """把 ``film`` (已弃置) 在本机的缓存文件打成每个 rar 旁一份 ``.internal``, 校验通过并记录后删掉本机那份. 可重复跑.

    任何一步失败抛异常, 本机文件一个不删. 没有可打包的文件时什么都不写. 记录过的包已经不在本机时整部跳过 (``moved_away``): 本机剩下
    的往往只是零星几个文件, 同名再写一个残包, 上传时会盖掉 115 上完整的那个.
    """
    assert film.id is not None
    outcome = PackOutcome()
    shared = live if live is not None else await live_refs(repo)
    items = await collect_cached(store, film_resource_refs(film), shared)
    if not items or not record.archives:
        return outcome
    await repo.ensure_not_held([film.number])  # (fork) 打包与删本机缓存都不做
    if transit_only:  # 补写: 只处理 discarded/ 中转里的, 不拿后来重下到原处的图片去核对已有的包
        items = _transit(store, items)
        if not items:
            return outcome
    recorded = [archive.internal_path for archive in record.archives if archive.internal_path]
    outcome.moved_away = await asyncio.to_thread(lambda: [Path(p) for p in recorded if not Path(p).is_file()])
    if outcome.moved_away:
        logger.info("film cache not packed, earlier packs moved away", number=film.number, packs=recorded)
        return outcome
    known = await repo.discard_pack_files(recorded)
    tool = await asyncio.to_thread(pack_tool, config, DiscardPackKind.INTERNAL)
    fingerprint = await asyncio.to_thread(password_fingerprint, tool.password)
    members = await asyncio.to_thread(_members, film, items)
    packs: dict[str, PackFile] = {}
    written: list[Packed] = []
    try:
        for archive in record.archives:
            rar = Path(archive.archive_path)
            if archive.internal_path:
                opener = await asyncio.to_thread(
                    open_tool,
                    config,
                    archive.internal_key_id,
                    archive.internal_password_id,
                    Path(archive.internal_path).name,
                )
                has_sums = known.get(archive.internal_path, PackFile()).has_sums
                await _check_covers(Path(archive.internal_path), opener, items, require_sums=has_sums)
                continue
            target = internal_path_for(rar)
            if await asyncio.to_thread(target.exists):  # 上次中断留下、记录里没有的包: 核对通过就收编
                await _check_covers(target, tool, items, require_sums=True)
                packs[str(target)] = await asyncio.to_thread(measure_pack, target)
            else:
                job = PackJob(
                    kind=DiscardPackKind.INTERNAL,
                    path=target,
                    members=tuple(members),
                    number=film.number,
                    variant=film.variant,
                )
                [pack] = await pack_files(repo, config, [job], register=False)
                written.append(pack)
                outcome.packs.append(target)
                await _check_covers(target, tool, items, require_sums=True)
                packs[str(target)] = pack.file
            archive.internal_path = str(target)
            archive.internal_password_id = fingerprint
            archive.internal_key_id = config.key_id_for(tool.password)
        # 记录先落库: 记录里指不到包时绝不删本机的文件
        if packs and await repo.set_discard_record(film.id, record, packs) is None:
            raise RarError("写入弃置记录失败 (影片已不是弃置状态), 没有删任何东西")
    except BaseException:
        await withdraw_packs(repo, written)  # 本次写出、还没进记录的包撤掉, 不留孤包
        raise
    keep = await _still_needed(repo, film.id)
    for item in items:
        url = item.row.url
        if {url, f"/api/resources/{_url_hash(url)}"} & keep:
            continue
        try:
            for cached in item.files:
                await asyncio.to_thread(
                    fsops.remove, cached.path, missing_ok=True, kind=outputs.OutputKind.OTHER, own_new_file=True
                )
                outcome.files_removed += 1
            await store.invalidate(url)
        except OSError as exc:
            outcome.failures += 1
            logger.warning("packed cache file removal failed", url=url, error=str(exc))
    logger.info(
        "discarded film cache packed",
        number=film.number,
        packs=len(outcome.packs),
        files_removed=outcome.files_removed,
        failures=outcome.failures,
    )
    return outcome


@dataclass(slots=True)
class PreparedRestore:
    """解好的 ``.internal`` 内容; 用完 ``close``."""

    temp: tempfile.TemporaryDirectory[str]
    resources: list[dict[str, Any]]

    def close(self) -> None:
        self.temp.cleanup()


@dataclass(slots=True)
class RestoreOutcome:
    files: int = 0
    rows: int = 0
    conflicts: int = 0


def _opener(config: DiscardConfig, archive: DiscardedArchive) -> RarTool:
    name = Path(archive.internal_path or "").name
    return open_tool(config, archive.internal_key_id, archive.internal_password_id, name)


def _locate(config: DiscardConfig, archive: DiscardedArchive, film: tuple[str, str], known: PackFile) -> Path:
    """这个 ``.internal`` 现在的位置; 登记位置上没有 (或放的是别的片的) 时按文件名找. 哪里找到的都要看清单里的番号与版本是不是这部片;
    登记位置上的打不开直接报错, 别处的打不开就当不是."""
    recorded = archive.internal_path or ""
    tool = _opener(config, archive)  # 钥匙没了直接报出来, 不当成「没找到」

    def is_ours(candidate: Path) -> bool:
        raw = read_member(candidate, MANIFEST_NAME, tool)
        try:
            manifest = json.loads(raw)
            return (str(manifest["number"]).casefold(), manifest["variant"]) == (film[0].casefold(), film[1])
        except (ValueError, KeyError, TypeError) as exc:
            raise RarError(f"{candidate.name}: 清单读不出来 ({exc})") from exc

    def looks_ours(candidate: Path) -> bool:
        try:
            return is_ours(candidate)
        except RarError, OSError:
            return False

    return locate_pack(recorded, config.archive_root, size=known.size, accept=looks_ours, accept_recorded=is_ours)


def prepare_restore(
    config: DiscardConfig, record: DiscardRecord, film: tuple[str, str], known: Mapping[str, PackFile]
) -> PreparedRestore | None:
    """(同步) 找一个还在的 ``.internal`` 解开读清单 (各个 rar 旁的内容相同, 有一个就够). 记录里没有包返回 ``None``;
    密码找不到、包解不开抛 ``RarError``; 记录了包但一个都定不下来抛 ``FileNotFoundError`` (调用方决定是否照常继续).
    ``film`` 是番号与版本, ``known`` 是登记路径 -> 登记的字节数与 SHA-1."""
    missing: PackNotFound | None = None
    for archive in record.archives:
        if not archive.internal_path:
            continue
        try:
            file = known.get(archive.internal_path, PackFile())
            return _unpack(_locate(config, archive, film, file), _opener(config, archive), file.has_sums)
        except PackNotFound as exc:
            missing = missing or exc
    if missing is not None:
        raise missing
    return None


def _unpack(pack: Path, tool: RarTool, require_sums: bool) -> PreparedRestore:
    temp = tempfile.TemporaryDirectory(prefix="amane-restore-")
    try:
        extract_pack(pack, Path(temp.name), tool, require_sums=require_sums)
        manifest = json.loads((Path(temp.name) / MANIFEST_NAME).read_text(encoding="utf-8"))
        if manifest.get("format_version") != INTERNAL_FORMAT_VERSION:
            raise RarError(f"{pack.name}: 清单格式版本不认识")
    except BaseException:
        temp.cleanup()
        raise
    return PreparedRestore(temp, manifest["resources"])


def _trusted(store: ResourceStore, resource: dict[str, Any]) -> bool:
    """清单是外来数据: 资源行与每个文件的路径都在各自的缓存树内, 且 ``file_path`` 与 resources 树那个文件一致."""
    file_path = resource.get("file_path")
    if not isinstance(file_path, str) or not store.safe_row_paths(file_path, resource.get("meta")):
        return False
    for entry in resource.get("files") or []:
        if not store.within_tree(str(entry.get("tree")), str(entry.get("rel"))):
            return False
        if entry["tree"] == "resources" and entry["rel"] != file_path:
            return False
    return True


async def pending_internal_packs(repo: Repository, film: Metadata) -> list[DiscardPack]:
    """撤销弃置时没还原成、等用户补做的缓存包; 退役了的 (115 上也删了) 不算."""
    return [
        pack
        for pack in await repo.list_discard_packs()
        if pack.state == "restore_pending"
        and pack.retired_at is None
        and (pack.number, pack.variant) == (film.number, film.variant)
    ]


async def restore_pending_internal(
    repo: Repository, store: ResourceStore, config: DiscardConfig, film: Metadata
) -> RestoreOutcome:
    """撤销弃置时没还原成的缓存, 按包登记补做. 没有待补的抛 ``LookupError``; 包不在 / 打不开抛 ``FileNotFoundError`` / ``RarError``."""
    from ..db.discard import DiscardedArchive, DiscardedMember, DiscardRecord

    packs = await pending_internal_packs(repo, film)
    if not packs:
        raise LookupError("没有待还原的缓存包")
    record = DiscardRecord(
        archives=[
            DiscardedArchive(
                library_id=0,
                archive_path=pack.path,
                video=DiscardedMember(path="", size=0),
                internal_path=pack.path,
                internal_key_id=pack.key_id,
                internal_password_id=pack.password_id,
            )
            for pack in packs
        ]
    )
    known = {pack.path: PackFile(pack.size, pack.sha1) for pack in packs}
    prepared = await asyncio.to_thread(prepare_restore, config, record, (film.number, film.variant), known)
    assert prepared is not None
    try:
        outcome = await apply_restore(store, prepared)
    finally:
        prepared.close()
    await repo.set_internal_pack_state(film.number, film.variant, "active")
    return outcome


async def apply_restore(store: ResourceStore, prepared: PreparedRestore) -> RestoreOutcome:
    """把解出来的文件放回原路径、资源行放回库里. 原位置已有不同内容的保留现有的, 计入 ``conflicts``."""
    outcome = RestoreOutcome()
    temp = Path(prepared.temp.name)
    for resource in prepared.resources:
        if not _trusted(store, resource):  # 整条跳过: 文件不放、记录不收
            outcome.conflicts += 1
            logger.warning("internal pack entry skipped: unsafe paths", url=str(resource.get("url")))
            continue
        for entry in resource["files"]:
            root = store.tree_root(entry["tree"])
            source = temp / Path(entry["member"]).name
            target = None if root is None else root / entry["rel"]
            if target is None or not store.contains(target) or not source.is_file():
                outcome.conflicts += 1
                logger.warning("internal pack entry skipped", url=resource["url"], rel=str(entry.get("rel")))
                continue
            if await asyncio.to_thread(target.exists):
                if await asyncio.to_thread(_sha256_file, target) != await asyncio.to_thread(_sha256_file, source):
                    outcome.conflicts += 1
                continue
            await asyncio.to_thread(_place, source, target)
            outcome.files += 1
        values = {k: v for k, v in resource.items() if k != "files"}
        if values.get("downloaded_at"):
            values["downloaded_at"] = datetime.fromisoformat(values["downloaded_at"])
        else:
            values.pop("downloaded_at", None)
        if await store.adopt_row(values):
            outcome.rows += 1
    return outcome


def _place(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fsops.create(target, lambda: fsops.staged_copy(source, target), kind=outputs.OutputKind.OTHER)
