"""本地文件按 url hash 直出 (无选源/裁剪/超分).
SR 可能就地覆盖 (URL 不变, 字节变), 须 ETag + no-cache 再验证.
"""

import pathlib
from typing import Annotated
from urllib.parse import urlparse

import structlog
from fastapi import APIRouter, HTTPException, Path, Query, Request, Response
from fastapi.responses import FileResponse

from ...db.holds import HELD_LABEL
from ...db.models import Resource
from ...handlers.upscale import held_resource_locators
from ...media.archive_still import archive_refs  # (fork) 下架片剧照存档兜底
from ...media.file_type import detect_media_type, is_image_mime
from ...media.resource_store import (
    CHECK_SOURCE_GONE,
    IMAGE_FETCH_EGRESS,
    IMAGE_FETCH_MAX_BYTES,
    URL_HASH_PATTERN,
    ResourceStore,
)
from ...media.stills_round import VERDICT_TRANSIENT
from ...net.errors import EgressRejected, RequestError
from ..deps import RuntimeDep
from ..support.http_cache import RESOURCE_CACHE_HEADERS, format_etag, maybe_not_modified
from ..support.media_type import media_type_and_headers

logger = structlog.get_logger()

router = APIRouter(prefix="/resources", tags=["resources"])

_PROXY_EGRESS = IMAGE_FETCH_EGRESS
"""代理端点的下载目标不接受内网地址: URL 来自外站元数据, 内网地址即 SSRF 入口, 重定向逐跳复查. 与批量超分取回原图共用."""

_PROXY_MAX_BYTES = IMAGE_FETCH_MAX_BYTES
"""代理图片的正文上限. 超过即中止下载, 不把上游自称的长度当作可信边界."""

#: 上游只给占位图时代理的应答说明 (界面显示「未找到图片」).
_PLACEHOLDER_DETAIL = "上游只有占位图, 没有这张图"

_GONE_DETAIL = "上游没有这张图"


def _image_response(request: Request, url: str, path: pathlib.Path, content_hash: str | None) -> Response:
    # 只回放按内容判定为图片的文件, 扩展名不作依据 (URL 路径由上游决定). 地址判定无法防御 DNS rebinding,
    # 也无法约束由代理解析的目标; 缓存命中的资源还可能来自不做地址判定的刮削下载.
    if not is_image_mime(detect_media_type(path)):
        logger.warning("proxy image content is not an image", url=url)
        raise HTTPException(status_code=502, detail="上游内容不是图片")

    not_modified = maybe_not_modified(request, content_hash)
    if not_modified is not None:
        return not_modified

    media_type, headers = media_type_and_headers(path)
    headers.update(RESOURCE_CACHE_HEADERS)
    if content_hash:
        headers["ETag"] = format_etag(content_hash)
    return FileResponse(path=path, media_type=media_type, headers=headers)


@router.get("/proxy")
async def proxy_image(
    runtime: RuntimeDep, request: Request, url: Annotated[str, Query(description="External image URL to proxy")]
) -> Response:
    """上游失败记入进程内负缓存 (15 分钟), 窗口内同 URL 直接 502 (上游答复 404 / 已下架的回 404).
    (fork) 本地没有这张 DMM 剧照时先找它的网页存档副本 (``archive_still.archive_key``), 有就直接给, 不再请求上游.
    同 URL 进行中请求合并为一次 acquire.
    使用图片 token 的请求只从缓存读取资源: 未命中返回 404, 不发起对外请求, 不写入负缓存.
    缓存命中先于地址判定: 只有下载会发起对外请求, 已缓存的资源即使指向内网也直接返回.
    不论是否命中缓存, 内容不是图片时一律 502, 不回放正文.
    """
    try:
        parsed = urlparse(url)
    except ValueError as e:
        raise HTTPException(status_code=400, detail="URL 无法解析") from e
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(status_code=400, detail="仅支持 http/https URL")

    store = runtime.resource_store
    local_path = await store.resolve(url)
    if local_path is not None:
        record = await store.get_by_url(url)
        return _image_response(request, url, *_served(store, record, local_path))
    for archived in archive_refs([url]):  # (fork) DMM 剧照下架后从网页存档取回的副本存在另一个键下
        if (archived_path := await store.resolve(archived)) is not None:
            return _image_response(request, url, *_served(store, await store.get_by_url(archived), archived_path))
    if request.state.via_image_token:
        raise HTTPException(status_code=404, detail="资源不在本地缓存")
    # (fork) 暂停处理的片: 本机没有的图不联网取, 当作没有图
    if url in await held_resource_locators(runtime.repo, store):
        raise HTTPException(status_code=404, detail=HELD_LABEL)

    try:
        await runtime.web_client.ensure_egress(_PROXY_EGRESS, url)  # (fork) 经代理的站点域名不按本机解析判内网
    except EgressRejected as e:
        logger.warning("proxy image address rejected", url=url, reason=e.message)
        raise HTTPException(status_code=400, detail=e.detail) from e
    except RequestError as e:
        # 解析失败是上游不可达, 不是地址不合规: 回 502 但不进负缓存 — 解析失败多为瞬态,
        # 缓存 15 分钟会让网络恢复后同一地址继续失败.
        logger.warning("proxy image host unreachable", url=url, reason=e.message)
        raise HTTPException(status_code=502, detail="上游图片获取失败") from e

    # 本次运行里已判为上游占位图 (NOW PRINTING 等) 的网址: 直接回「没有图」, 不再去上游取 (Q201).
    if store.is_upstream_placeholder(url):
        raise HTTPException(status_code=404, detail=_PLACEHOLDER_DETAIL)

    # 负缓存命中则直接 502
    failures = runtime.proxy_failure_cache
    if failures.is_blocked(url):
        if failures.is_gone(url):
            raise HTTPException(status_code=404, detail=_GONE_DETAIL)
        raise HTTPException(status_code=502, detail="上游图片获取失败")

    # 同 URL 进行中的 acquire 合并为一次; 并发额度只由真正发起下载的那一方持有,
    # 否则等待同一 URL 的请求也会占额度.
    # (fork) 结果连同「是否已下架」一起经 coalesce 共享给所有等待方 (Q208): verdicts 只在真正执行的那个请求里有内容,
    # 后到的请求若自己判定会得到「未下架」, 把第一个写入的 gone 标记冲掉.
    async def _acquire() -> tuple[pathlib.Path | None, bool]:
        verdicts: list[str] = []
        async with runtime.proxy_downloads:
            path = await store.acquire(
                url,
                runtime.web_client,
                egress=_PROXY_EGRESS,
                max_bytes=_PROXY_MAX_BYTES,
                image_only=True,
                verdict_out=verdicts,
            )
        # 与 stills_round.classify 同口径: 上游明确答复「没有」且没有瞬时失败标记才算已下架
        return path, path is None and CHECK_SOURCE_GONE in verdicts and VERDICT_TRANSIENT not in verdicts

    local_path, gone = await failures.coalesce(url, _acquire)
    if local_path is None:
        if store.is_upstream_placeholder(url):
            logger.info("proxy image is upstream placeholder", url=url)
            raise HTTPException(status_code=404, detail=_PLACEHOLDER_DETAIL)
        # 上游明确答复「没有」(404 / 410 等) 是图不存在, 不是网关故障: 回 404 (界面显示「未找到图片」), 同样进负缓存.
        failures.remember(url, gone=gone)
        logger.warning("proxy image acquire failed", url=url, gone=gone)
        if gone:
            raise HTTPException(status_code=404, detail=_GONE_DETAIL)
        raise HTTPException(status_code=502, detail="上游图片获取失败")

    # 成功后清除负缓存
    failures.forget(url)

    record = await store.get_by_url(url)
    return _image_response(request, url, *_served(store, record, local_path))


def _served(store: ResourceStore, record: Resource | None, original: pathlib.Path) -> tuple[pathlib.Path, str | None]:
    """对外提供的文件与内容哈希: 有有效的超分成品用成品, 否则是原图."""
    if record is None:
        return original, None
    if not isinstance(record, Resource):  # 测试替身的记录: 只有内容哈希
        return original, record.content_hash
    return store.served(record)


@router.get("/{url_hash}")
async def serve_resource(
    url_hash: Annotated[str, Path(pattern=URL_HASH_PATTERN)],
    request: Request,
    runtime: RuntimeDep,
) -> Response:
    found = await runtime.resource_store.get_by_url_hash(url_hash)
    if found is None:
        raise HTTPException(status_code=404, detail="资源不存在")
    record, _ = found
    path, content_hash = runtime.resource_store.served(record)

    not_modified = maybe_not_modified(request, content_hash)
    if not_modified is not None:
        return not_modified

    media_type, headers = media_type_and_headers(path)
    headers.update(RESOURCE_CACHE_HEADERS)
    if content_hash:
        headers["ETag"] = format_etag(content_hash)
    return FileResponse(path=path, media_type=media_type, headers=headers)
