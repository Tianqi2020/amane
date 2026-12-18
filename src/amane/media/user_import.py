"""用户手动导入图片 (本 fork): 读上传、存成第一层原件, 返回内部 URL.

原件存在 ResourceStore (``ResourceStore.import_user_image``), 来源记为用户手动导入与导入时间; 调用方以 MANUAL 写入字段,
字段随之加用户锁, 之后重刮 / 换源 / 比例取舍都不再动它 (``pipeline.materialize_images`` 的 ``pin_*``).
"""

from typing import TYPE_CHECKING

from .resource_store import RESOURCE_URL_PREFIX

if TYPE_CHECKING:
    from fastapi import UploadFile

    from .resource_store import ResourceStore

MAX_IMPORT_BYTES = 50 * 1024 * 1024
"""单张导入上限: 挡误选的视频等大文件; 封套扫描原图通常在 10 MB 内."""


async def import_upload(store: ResourceStore, file: UploadFile, *, kind: str) -> str:
    """读上传并存入, 返回内部 URL. 空文件、过大、不是图片抛 ``ValueError`` (消息可直接作 API detail)."""
    data = await file.read(MAX_IMPORT_BYTES + 1)
    if not data:
        raise ValueError("文件是空的")
    if len(data) > MAX_IMPORT_BYTES:
        raise ValueError(f"图片超过 {MAX_IMPORT_BYTES // 1024 // 1024} MB")
    record = await store.import_user_image(data, filename=file.filename or "", kind=kind)
    return f"{RESOURCE_URL_PREFIX}/{store.url_hash(record.url)}"
