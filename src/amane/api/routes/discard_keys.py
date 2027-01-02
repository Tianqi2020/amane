"""(fork) 弃置压缩包的钥匙表: 只读列表与删除. 密码与指纹都不返回."""

from __future__ import annotations

import asyncio
import base64
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import SecretStr

from ...config.manager import DiscardConfig, DiscardKey, DiscardPackKind
from ...db.models import DiscardPack, TaskStatus
from ...enums import TaskType
from ...handlers.discard_keys import pack_key_usage, packs_by_key
from ...library.discard_export import ExportError, build_export, clean_master_key, read_export
from ...library.rar import RarError
from ...operator_context import approval_text  # (fork)
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..models.discard_keys import (
    DiscardKeyExportRequest,
    DiscardKeyImportRequest,
    DiscardKeyImportResponse,
    DiscardKeyInfo,
    DiscardKeyList,
    DiscardKeysSavedRequest,
    DiscardPackInfo,
    DiscardPackList,
    DiscardRetireRequest,
    DiscardRetireResponse,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine

    from fastapi import Request


class _NoEchoRoute(APIRoute):
    """请求体不合格时只回字段位置与错误类型: 默认的 422 带着原始输入 (``input``), 主密钥会原样回到响应里."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def run(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError as exc:
                detail = [
                    {"loc": list(error["loc"]), "type": error["type"], "msg": f"不合要求 ({error['type']})"}
                    for error in exc.errors()
                ]
                raise HTTPException(status_code=422, detail=detail) from None

        return run


KEY_IDS_HEADER = "X-Amane-Key-Ids"
"""导出响应里列出包里有哪几把钥匙, 界面确认存好时原样带回."""

router = APIRouter(prefix="/discard/keys", tags=["discard"], route_class=_NoEchoRoute)


@router.get("")
async def list_discard_keys(repo: RepoDep, config: ConfigDep) -> DiscardKeyList:
    """每把钥匙: 编号、启用时间、现在打包用它的种类、还有多少个包在用它 (按弃置记录里记的钥匙编号)."""
    discard = config.hot.discard
    usage = await pack_key_usage(repo, discard)
    current = {kind: discard.key_id_for(word) for kind, word in discard.current_passwords().items()}
    items = []
    for key in discard.keys:
        counts = usage.get(key.id, {})
        items.append(
            DiscardKeyInfo(
                id=key.id,
                added_at=key.added_at,
                current_for=[kind for kind in DiscardPackKind if current[kind] == key.id],
                pack_kinds=[kind for kind in DiscardPackKind if counts.get(kind)],
                packs=sum(counts.values()),
            )
        )
    return DiscardKeyList(items=items)


def _require_not_current(key_id: str, discard: DiscardConfig) -> None:
    if key_id in {discard.key_id_for(word) for word in discard.current_passwords().values()}:
        raise HTTPException(status_code=409, detail="这把钥匙现在还在用 (设置里的密码), 改掉密码后才能删")


@router.delete("/{key_id}", status_code=204)
async def delete_discard_key(key_id: str, repo: RepoDep, config: ConfigDep, runtime: RuntimeDep) -> None:
    """删掉一把不再用的钥匙. 现在打包还在用它、有打包任务、或还有没退役的包用它时 409; 删了就解不开用它打的包了."""
    discard = config.hot.discard
    if all(key.id != key_id for key in discard.keys):
        raise HTTPException(status_code=404, detail="没有这把钥匙")
    _require_not_current(key_id, discard)
    pending = await repo.list_tasks(
        statuses=(TaskStatus.QUEUED, TaskStatus.RUNNING),
        task_types=(TaskType.DISCARD, TaskType.DISCARD_DATA_PACK),
        limit=1,
    )
    if pending:  # 任务开头就取好了钥匙, 打完包才登记
        raise HTTPException(status_code=409, detail="有弃置或补写任务在排队或运行, 等它结束 (或在任务页取消) 再删钥匙")
    if (await pack_key_usage(repo, discard)).get(key_id):
        raise HTTPException(status_code=409, detail="还有压缩包用这把钥匙, 删了就解不开了")
    # 上面等待的时候设置可能改过: 按现在的重新判断再写, 从这里到写回不再等待
    discard = config.hot.discard
    _require_not_current(key_id, discard)
    remaining = [key.model_dump() for key in discard.keys if key.id != key_id]
    config.update({"discard": {"keys": remaining}}, confirm_clear=["discard.keys"])
    await runtime.apply_rebuild(skip_if_unchanged=True)  # (fork, Q610) 处理器持有的是构造时的设置


@router.get("/{key_id}/packs")
async def list_discard_key_packs(key_id: str, repo: RepoDep, config: ConfigDep) -> DiscardPackList:
    """这把钥匙的全部包登记 (含已退役)."""
    packs = (await packs_by_key(repo, config.hot.discard)).get(key_id, [])
    return DiscardPackList(items=[DiscardPackInfo.model_validate(p, from_attributes=True) for p in packs])


@router.post("/{key_id}/retire")
async def retire_discard_key_packs(
    key_id: str, req: DiscardRetireRequest, repo: RepoDep, config: ConfigDep
) -> DiscardRetireResponse:
    """用户确认这些包在 115 上已经删了: 只记退役时间, 不删登记. 数量对不上或 id 不属于这把钥匙时 409."""
    if all(key.id != key_id for key in config.hot.discard.keys):
        raise HTTPException(status_code=404, detail="没有这把钥匙")
    owned = (await packs_by_key(repo, config.hot.discard)).get(key_id, [])
    active = {p.id for p in owned if p.id is not None and p.retired_at is None and p.state != "writing"}
    targets = active if req.all else set(req.pack_ids)
    if not targets <= active:
        raise HTTPException(status_code=409, detail="所选的包里有不属于这把钥匙、正在写入或已退役的, 请刷新后重选")
    if not targets or req.confirm != len(targets):
        raise HTTPException(status_code=409, detail="要退役的包数和确认的数量对不上, 请刷新后重新确认")
    return DiscardRetireResponse(retired=await repo.retire_discard_packs(targets))


def _master_key(value: SecretStr) -> str:
    try:
        return clean_master_key(value.get_secret_value())
    except ExportError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@router.post("/export", response_class=Response)
async def export_discard_keys(
    req: DiscardKeyExportRequest, request: Request, repo: RepoDep, config: ConfigDep, runtime: RuntimeDep
) -> Response:
    """钥匙表与包登记打成用主密钥加密的 rar 返回; 服务器上不留副本."""
    master = _master_key(req.master_key)
    discard = config.hot.discard
    current = {kind: discard.key_id_for(word) for kind, word in discard.current_passwords().items()}
    keys = [
        {**key.model_dump(), "current_for": [kind.value for kind in DiscardPackKind if current[kind] == key.id]}
        for key in discard.keys
    ]
    packs = [p.model_dump(mode="json", exclude={"id"}) for p in await repo.list_discard_packs()]
    try:
        content = await asyncio.to_thread(build_export, discard.rar_path, master, keys, packs)
    except ExportError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except RarError, OSError:
        raise HTTPException(status_code=409, detail="打包失败, 请检查 rar 程序设置") from None
    # (fork) 带同意原话的脚本导出才在这里记; 界面里可能在「另存为」时取消, 用户确认存好后另调 ``/export/saved``
    if approval_text(request.headers) is not None:
        await _note_exported(repo, runtime, [key.id for key in discard.keys])
    name = f"amane-discard-keys-{datetime.now(UTC):%Y%m%d-%H%M%S}.rar"
    headers = {
        "Content-Disposition": f'attachment; filename="{name}"',
        "Cache-Control": "no-store",
        KEY_IDS_HEADER: ",".join(key.id for key in discard.keys),
    }
    return Response(content=content, media_type="application/vnd.rar", headers=headers)


@router.post("/export/saved", status_code=204)
async def confirm_discard_keys_saved(
    req: DiscardKeysSavedRequest, repo: RepoDep, config: ConfigDep, runtime: RuntimeDep
) -> None:
    """(fork) 用户确认导出的文件存好了: 这些钥匙记为已导出, 等着它们的旧文件可以删了."""
    known = {key.id for key in config.hot.discard.keys}
    await _note_exported(repo, runtime, [key_id for key_id in req.key_ids if key_id in known])


async def _note_exported(repo: RepoDep, runtime: RuntimeDep, key_ids: list[str]) -> None:
    await repo.note_keys_exported(key_ids)
    if runtime.cloud115_repack is not None:  # 等着钥匙导出的旧文件可以删了
        runtime.cloud115_repack.touch()


@router.post("/import")
async def import_discard_keys(
    req: DiscardKeyImportRequest, repo: RepoDep, config: ConfigDep, runtime: RuntimeDep
) -> DiscardKeyImportResponse:
    """按编号合并钥匙 (同编号密码不同则整个拒绝, 什么都不改), 缺的包登记补上, 已有的不动."""
    master = _master_key(req.master_key)
    try:
        data = base64.b64decode(req.file_base64, validate=True)
        raw_keys, raw_packs = await asyncio.to_thread(read_export, config.hot.discard.rar_path, master, data)
        keys = [DiscardKey.model_validate({k: item[k] for k in ("id", "password", "added_at")}) for item in raw_keys]
        packs = [_pack_from(item) for item in raw_packs]
    except ExportError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except RarError:
        raise HTTPException(status_code=409, detail="找不到 rar 程序, 请检查设置") from None
    except ValueError, KeyError, TypeError:  # 不带原因: 校验错误里会有密码
        raise HTTPException(status_code=422, detail="导出文件内容不对, 什么都没改") from None
    incoming: dict[str, DiscardKey] = {}
    if any(incoming.setdefault(key.id, key).password != key.password for key in keys):
        raise HTTPException(status_code=422, detail="导出文件里有编号相同但密码不同的钥匙, 什么都没改")
    discard = config.hot.discard  # 解文件时设置可能改过, 按现在的合并; 从这里到写回不再等待
    existing = {key.id: key for key in discard.keys}
    if any(key.id in existing and existing[key.id].password != key.password for key in keys):
        raise HTTPException(status_code=409, detail="有编号相同但密码不同的钥匙, 什么都没改")
    added = [key for key in incoming.values() if key.id not in existing]
    if added:
        merged = [key.model_dump() for key in (*discard.keys, *added)]
        config.update({"discard": {"keys": merged}})
        await runtime.apply_rebuild(skip_if_unchanged=True)  # (fork, Q610) 不重建的话还原仍按旧钥匙表找密码
    return DiscardKeyImportResponse(keys_added=len(added), packs_added=await repo.import_discard_packs(packs))


#: 从导出文件带过来的登记字段; ``state`` 另外处理, ``id`` 用本机自己的.
_PACK_FIELDS = (
    "number",
    "variant",
    "kind",
    "path",
    "key_id",
    "password_id",
    "written_at",
    "retired_at",
    "size",
    "sha1",
    "remote_id",
    "remote_path",
    "uploaded_at",
)


def _pack_from(item: object) -> DiscardPack:
    if not isinstance(item, dict):
        raise TypeError("pack entry is not an object")
    pack = DiscardPack.model_validate({k: item[k] for k in _PACK_FIELDS if item.get(k) is not None})
    DiscardPackKind(pack.kind)
    # 打包中 / 待还原是本机当时的状态, 不带过来
    pack.state = "replaced" if item.get("state") == "replaced" else "active"
    return pack
