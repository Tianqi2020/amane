"""(fork) 弃置压缩包的钥匙表: 只读列表与删除. 密码与指纹都不返回."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

from ...config.manager import DiscardPackKind
from ...db.models import TaskStatus
from ...enums import TaskType
from ...handlers.discard_keys import pack_key_usage
from ..deps import ConfigDep, RepoDep
from ..models.discard_keys import DiscardKeyInfo, DiscardKeyList

router = APIRouter(prefix="/discard/keys", tags=["discard"])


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


@router.delete("/{key_id}", status_code=204)
async def delete_discard_key(key_id: str, repo: RepoDep, config: ConfigDep) -> None:
    """删掉一把不再用的钥匙. 现在打包还在用它、或包登记里还有包用它时 409; 删了就解不开用它打的包了."""
    discard = config.hot.discard
    if all(key.id != key_id for key in discard.keys):
        raise HTTPException(status_code=404, detail="没有这把钥匙")
    if key_id in {discard.key_id_for(word) for word in discard.current_passwords().values()}:
        raise HTTPException(status_code=409, detail="这把钥匙现在还在用 (设置里的密码), 改掉密码后才能删")
    pending = await repo.list_tasks(
        statuses=(TaskStatus.QUEUED, TaskStatus.RUNNING),
        task_types=(TaskType.DISCARD, TaskType.DISCARD_DATA_PACK),
        limit=1,
    )
    if pending:  # 任务开头就取好了钥匙, 打完包才登记
        raise HTTPException(status_code=409, detail="有弃置或补写任务在排队或运行, 等它结束 (或在任务页取消) 再删钥匙")
    if (await pack_key_usage(repo, discard)).get(key_id):
        raise HTTPException(status_code=409, detail="还有压缩包用这把钥匙, 删了就解不开了")
    remaining = [key.model_dump() for key in discard.keys if key.id != key_id]
    config.update({"discard": {"keys": remaining}}, confirm_clear=["discard.keys"])
