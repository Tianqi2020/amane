"""论坛站点读写的协议: 执行器只依赖它, 真实现是 ``browser.ForumBrowser`` (持久化 camoufox), 测试注入假实现.

异常只有两种: ``errors.ForumStopped`` (整个任务停) 与 ``errors.ItemFailed`` (这一项失败); 日志与异常里不含 cookie 与页面原文.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from .parse import ResourcePage, SearchHit, Wallet

MAX_ATTACHMENT_BYTES = 2 * 1024 * 1024
"""附件大小上限: 论坛的链接附件只有几 KB; 声明的大小或实际下载的大小超过它就不要 (下载物是不可信数据)."""


@dataclass(frozen=True, slots=True)
class Downloaded:
    page: ResourcePage
    """打开的帖子页 (板块、附件、本版今日剩余次数)."""
    path: Path | None
    """附件保存到的位置; ``None`` = ``allow`` 判了不下载 (没有点下载按钮, 没有扣次数), 或被 ``rejected`` 拒收."""
    rejected: str | None = None
    """附件被拒收的原因类别 (如 ``attachment_too_large``): 终态, 帖子记为已处理, 不再重试."""
    charged: bool = False
    """拒收时是否已经点了下载 (站方已扣次数)."""
    body_text: str | None = None
    """帖子没有附件区时, 第一楼正文的文字 (里面确有可抽的链接才给); 这种帖没有点任何东西、没有扣次数."""


class ForumGateway(Protocol):
    async def fetch_wallet(self) -> Wallet:
        """读会员页的次数数据 (各板块每日上限与已用次数). 读不到次数数据时抛 ``ItemFailed``."""
        ...

    async def search(self, number: str) -> list[SearchHit]:
        """按番号搜帖 (``/search?q=<番号>``), 等结果加载完."""
        ...

    async def download(self, resource_id: str, dest_dir: Path, *, allow: Callable[[ResourcePage], bool]) -> Downloaded:
        """打开帖子页、让 ``allow(页面)`` 判断要不要下载; 要下载就只点第一个附件的下载按钮一次, 保存到 ``dest_dir`` 下 (清洗过的文件名)."""
        ...

    async def aclose(self) -> None:
        """关闭浏览器并交还配置目录."""
        ...
