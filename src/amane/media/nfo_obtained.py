"""(fork) 写进媒体库的 NFO 里图片 / 预告片网址的取舍.

主库 (数据层) 留着来源给的全部地址与下载状态, 界面据此只显示拿到的; 媒体库里的 NFO 是成果, 只描述文件夹里有什么:
- 整理复制进库路径的种类 (``Library.copy_resources``, 或整理任务的覆盖): 文件就在 NFO 旁边, Emby / Kodi 按文件名约定找到,
  外部网址一个都不写 (写了 Emby 会另记一份在线预告片).
- 不复制、但设置里下载的种类 (``scraping.download_resources``): 只写拿到的外部网址, 与完整度同一口径 (``db/completeness.py``):
  资源表里有行、且没被认成占位图 (``Repository.usable_resource_keys``).
- 两者都不是的种类: 地址本身就是成果, 照写.
不是外部网址的 (内部资源地址等) 原样留着, 写 NFO 时本来就跳过.
"""

from collections.abc import Collection, Mapping

from ..db.models import Metadata
from ..enums import DownloadableResource
from .nfo import is_external_url

__all__ = ["obtained_url_keys", "obtained_url_updates"]


def _url_lists(
    metadata: Metadata, kinds: Collection[DownloadableResource]
) -> dict[DownloadableResource, tuple[str, list[str]]]:
    lists = {
        DownloadableResource.poster: ("poster_urls", metadata.poster_urls),
        DownloadableResource.thumb: ("thumb_urls", metadata.thumb_urls),
        DownloadableResource.trailer: ("trailer_urls", metadata.trailer_urls),
    }
    return {kind: (column, list(urls or [])) for kind, (column, urls) in lists.items() if kind in kinds}


def obtained_url_keys(
    metadata: Metadata, download_kinds: Collection[DownloadableResource], local_kinds: Collection[DownloadableResource]
) -> set[str]:
    """要到资源表核对的地址: 下载但不复制进库路径的种类里的外部网址."""
    kinds = set(download_kinds) - set(local_kinds)
    return {url for _, urls in _url_lists(metadata, kinds).values() for url in urls if is_external_url(url)}


def obtained_url_updates(
    metadata: Metadata,
    download_kinds: Collection[DownloadableResource],
    local_kinds: Collection[DownloadableResource],
    usable: Collection[str],
) -> Mapping[str, list[str]]:
    """复制进库路径的种类去掉全部外部网址, 下载但不复制的种类去掉没拿到的 (``usable`` 是拿到的那些); 只返回有变化的列."""
    local = set(local_kinds)
    updates: dict[str, list[str]] = {}
    for kind, (column, urls) in _url_lists(metadata, set(download_kinds) | local).items():
        kept = [url for url in urls if not is_external_url(url) or (kind not in local and url in usable)]
        if kept != urls:
            updates[column] = kept
    return updates
