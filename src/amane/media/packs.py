"""(fork) 打包加密并登记、按登记打开包: 弃置流程与别的模块 (如 115 上旧压缩包的重新加密) 共用的入口.

- ``pack_files``: 选钥匙 -> 占住登记 -> 打包 (有密码时连文件名一起加密, 带 ``SHA1SUMS``) -> 核对 -> 算包的 SHA-1 -> 登记; 一批全成或全撤.
- ``withdraw_packs``: 打完包之后调用方自己的步骤失败了, 把这批包撤掉.
- ``check_pack`` / ``unpack``: 按登记的钥匙编号或指纹找密码, 测包 / 解包并核对.
"""

from __future__ import annotations

import asyncio
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from ..config.manager import DiscardPackKind
from ..db.discard import PackFile
from ..db.models import DiscardPack
from ..library.discard_pack import open_tool, pack_tool
from ..library.pack_io import (
    SUMS_NAME,
    PackDraft,
    PackMember,
    RarSum,
    content_entries,
    draft_pack,
    drop_drafts,
    extract_pack,
    measure_pack,
    parse_sums,
    place_drafts,
    rar_timeout,
    read_member,
    write_draft,
)
from ..library.rar import RarEntry, RarTool, password_fingerprint
from ..utils.settle import settle

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from ..config import DiscardConfig
    from ..db.repository import Repository

_IN_LEDGER = frozenset({DiscardPackKind.DATA, DiscardPackKind.INTERNAL})
"""测试模式下新建要记账的种类. 视频包不记: 撤回时原片从存放处放回, 包留着由用户处理, 不能先把包删了."""


@dataclass(frozen=True, slots=True)
class PackJob:
    """要打的一个包."""

    kind: DiscardPackKind
    path: Path
    """正式位置 (含文件名); 已存在就失败, 绝不覆盖. 起名用 ``library.discard_pack.pack_stems``."""
    members: tuple[PackMember, ...]
    """``(包内文件名, 来源文件或内容)``; 没给 ``tree`` 时只能平铺. 来源文件与包内文件名相同时 rar 直接读原文件, 不复制."""
    number: str
    variant: str = ""
    root: Path | None = None
    """给了就要求 ``path`` 的真实位置在它之内; 缺的目录自动建, 撤掉时一并清."""
    tree: Path | None = None
    """给了就保留文件夹结构, 见 ``PackDraft.tree``."""


@dataclass(frozen=True, slots=True)
class Packed:
    """打好的一个包."""

    kind: DiscardPackKind
    path: Path
    key_id: str | None
    password_id: str | None
    """密码指纹; 与 ``key_id`` 都为 ``None`` 即没有加密."""
    file: PackFile
    """包的字节数与 SHA-1 (算不出来时为空, 不算失败)."""
    draft: PackDraft | None
    """(fork) 沿用的旧包没有: 撤掉时不动它."""


async def in_thread[**P, R](stop: threading.Event, fn: Callable[P, R], /, *args: P.args, **kwargs: P.kwargs) -> R:
    """放进线程池执行; 任务被取消时通知 rar 结束, 并等线程真正停下后才继续抛出取消 (之后的清理不会和它抢文件)."""
    task = asyncio.ensure_future(asyncio.to_thread(fn, *args, **kwargs))
    return await settle(task, stop.set, what=getattr(fn, "__name__", None))  # (fork) 取消几次都等线程停下


async def pack_files(
    repo: Repository,
    config: DiscardConfig,
    jobs: Sequence[PackJob],
    *,
    register: bool = True,
    cancel: threading.Event | None = None,
    log: Callable[[str], None] | None = None,
    on_start: Callable[[int, PackJob], Awaitable[None]] | None = None,
) -> list[Packed]:
    """把 ``jobs`` 打成包, 返回值与它一一对应. 源文件不动、不删.

    ``config`` 传现在的 ``hot.discard``: 钥匙按种类取 (``DiscardConfig.password_for``), 没设密码就不加密. 钥匙从打包前就被登记
    占住, 期间删不掉. ``register=False`` 时登记停在「正在写」: 由调用方在自己的事务里转正 (弃置随弃置状态一起写库), 之后的步骤失败
    时调 ``withdraw_packs``. ``on_start(第几个, job)`` 在每个包开打前调用, 用来报进度.

    失败时这一批写出的包、新建的目录、占住的登记全部撤掉再抛出: ``RarError`` (rar 失败、核对不符、源文件被改动、找不到 rar 程序),
    ``OSError`` (位置已被占用是 ``FileExistsError``、磁盘读写), ``asyncio.CancelledError`` (等 rar 真正停下之后). 只有登记已经写成
    之后才到的取消不撤: 包和登记都完整.
    """
    cancel = cancel or threading.Event()
    await repo.ensure_not_held([job.number for job in jobs])  # (fork) 暂停处理的片不打包
    keys = {kind: await asyncio.to_thread(_choose_key, config, kind) for kind in {job.kind for job in jobs}}
    drafts = [
        await asyncio.to_thread(
            draft_pack, job.path, job.members, root=job.root, in_ledger=job.kind in _IN_LEDGER, tree=job.tree
        )
        for job in jobs
    ]
    try:
        for job in jobs:
            row = (job.kind.value, str(job.path), keys[job.kind].key_id)
            await repo.reserve_discard_packs(job.number, job.variant, [row])
        for index, (job, draft) in enumerate(zip(jobs, drafts, strict=True)):
            if on_start is not None:
                await on_start(index, job)
            await repo.ensure_not_held([job.number])  # (fork) 每个包开打前紧挨着再查一次
            await in_thread(cancel, write_draft, draft, keys[job.kind].tool, cancel=cancel, log=log or _ignore)
        await in_thread(cancel, place_drafts, drafts)
        packed = [
            Packed(
                kind=job.kind,
                path=job.path,
                key_id=keys[job.kind].key_id,
                password_id=keys[job.kind].password_id,
                file=await in_thread(cancel, measure_pack, job.path, cancel),
                draft=draft,
            )
            for job, draft in zip(jobs, drafts, strict=True)
        ]
    except BaseException:
        await asyncio.shield(_withdraw(repo, drafts))
        raise
    if register:
        await _register(repo, jobs, packed)
    return packed


async def withdraw_packs(repo: Repository, packed: Sequence[Packed]) -> None:
    """撤掉 ``pack_files`` 刚写出、还没转正的包与它们占住的登记. 删不掉的包留着登记, 它的钥匙仍然占着."""
    await asyncio.shield(_withdraw(repo, [pack.draft for pack in packed if pack.draft is not None]))


async def check_pack(
    config: DiscardConfig,
    path: Path,
    *,
    key_id: str | None,
    password_id: str | None,
    cancel: threading.Event | None = None,
) -> list[RarEntry]:
    """测一个包 (``rar t``) 并列出里面的文件 (不含 ``SHA1SUMS``). 密码按钥匙编号、再按指纹找; 两个都不给即没加密的旧包.
    不解开, 所以不核对 ``SHA1SUMS``.

    密码找不到、打不开、数据坏了抛 ``RarError``.
    """
    stop = cancel or threading.Event()

    def check() -> list[RarEntry]:
        tool = open_tool(config, key_id, password_id, path.name)
        tool.test(path, cancel=stop, timeout=rar_timeout(path.stat().st_size))
        return content_entries(tool, path, cancel=stop)

    return await in_thread(stop, check)


async def unpack(
    config: DiscardConfig,
    path: Path,
    dest: Path,
    *,
    key_id: str | None,
    password_id: str | None,
    require_sums: bool,
    cancel: threading.Event | None = None,
) -> list[Path]:
    """测包、解到空目录 ``dest``、按包里的 ``SHA1SUMS`` 逐个核对大小与 SHA-1, 返回解出的文件 (不含清单, 它已删掉).

    ``require_sums``: 登记行有 ``sha1`` 的是带清单的新包, 传真, 清单不见了就报错; 没有登记或登记里没有 ``sha1`` 的旧包传假, 没有清单
    时只有 ``rar t``, 返回 ``dest`` 下第一层的文件与文件夹 (原档与旧包可能带子文件夹). 找密码同 ``check_pack``; 核对不符也抛 ``RarError``. ``dest`` 由调用方建、出错时由调用方清.
    """
    stop = cancel or threading.Event()

    def extract() -> list[Path]:
        tool = open_tool(config, key_id, password_id, path.name)
        extract_pack(path, dest, tool, require_sums=require_sums, cancel=stop)
        return sorted(dest.iterdir())

    return await in_thread(stop, extract)


async def matches_current_key(
    config: DiscardConfig, kind: DiscardPackKind, key_id: str | None, password_id: str | None
) -> bool:
    """(fork) 按登记的钥匙打的包, 是不是现在这种包要用的那把."""
    key = await asyncio.to_thread(_choose_key, config, kind)
    return (key.key_id, key.password_id) == (key_id, password_id)


async def pack_sums(
    config: DiscardConfig, path: Path, *, key_id: str | None, password_id: str | None
) -> dict[str, RarSum]:
    """包里的 ``SHA1SUMS``: 包内路径 → 大小与 SHA-1. 只解出这一个文件; 没有或打不开抛 ``RarError``."""

    def read() -> dict[str, RarSum]:
        return parse_sums(read_member(path, SUMS_NAME, open_tool(config, key_id, password_id, path.name)))

    return await asyncio.to_thread(read)


@dataclass(frozen=True, slots=True)
class _Key:
    tool: RarTool
    key_id: str | None
    password_id: str | None


def _choose_key(config: DiscardConfig, kind: DiscardPackKind) -> _Key:
    """(同步, 指纹是慢哈希) 这种包现在用的钥匙."""
    tool = pack_tool(config, kind)
    return _Key(tool, config.key_id_for(tool.password), password_fingerprint(tool.password))


def _ignore(_line: str) -> None:
    pass


async def _register(repo: Repository, jobs: Sequence[PackJob], packed: Sequence[Packed]) -> None:
    rows = [
        DiscardPack(
            number=job.number,
            variant=job.variant,
            kind=job.kind.value,
            path=str(job.path),
            key_id=pack.key_id,
            password_id=pack.password_id,
            size=pack.file.size,
            sha1=pack.file.sha1,
        )
        for job, pack in zip(jobs, packed, strict=True)
    ]
    task = asyncio.ensure_future(repo.activate_discard_packs(rows))
    try:
        await asyncio.shield(task)
    except BaseException:
        await asyncio.wait({task})
        if task.cancelled() or task.exception() is not None:
            await withdraw_packs(repo, packed)
        raise


async def _withdraw(repo: Repository, drafts: Sequence[PackDraft]) -> None:
    stuck = set(await asyncio.to_thread(drop_drafts, drafts))
    await repo.release_discard_packs([str(draft.path) for draft in drafts if draft.path not in stuck])
