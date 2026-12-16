"""论坛站点读写的真实现: 持久化 camoufox 里的一个页面 (``ForumGateway``).

- 与登录窗口共用同一个配置目录与互斥锁 (``hub.ProfileLock``): 登录窗口开着时起不来 (``ForumStopped(BROWSER_BUSY)``).
- 开页面后若标题是 Cloudflare 人机验证页, 最多等 ``CHALLENGE_WAIT_S`` 秒 (每 ``CHALLENGE_POLL_S`` 秒看一次); 有窗口时它多半自己就过了.
  没过就 ``ForumStopped(CHALLENGE_REQUIRED)``, 不重试.
- 登录失效 (被带去登录页、页面写着「請先登入」、会员接口说没登录) 就 ``ForumStopped(LOGIN_REQUIRED)``.
- 日志只写页面路径与结果类别, 不写页面文本、cookie 与账号.
"""

from __future__ import annotations

import asyncio
import re
from contextlib import AsyncExitStack
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlparse

import structlog

from .codes import safe_filename
from .errors import ForumStopped, ItemFailed, StopReason
from .extract import extract_text
from .gateway import MAX_ATTACHMENT_BYTES, Downloaded
from .parse import (
    ResourcePage,
    SearchHit,
    Wallet,
    has_login_required_marker,
    is_challenge_title,
    member_header_challenged,
    member_header_logged_in,
    member_header_logged_out,
    parse_post_body_text,
    parse_resource_page,
    parse_search_results,
    parse_wallet,
)
from .profile import ForumLaunchOptions

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

    from ..enums import ForumWindowMode
    from .hub import ForumHub

logger = structlog.get_logger()

CHALLENGE_WAIT_S = 60.0
CHALLENGE_POLL_S = 3.0
NAVIGATION_TIMEOUT_MS = 45_000
SEARCH_WAIT_MS = 30_000
ATTACHMENTS_WAIT_MS = 20_000
WALLET_WAIT_MS = 20_000
DOWNLOAD_TIMEOUT_MS = 60_000

_SLOT_ID = re.compile(r"^[A-Za-z0-9_-]+$")
_TARGET_CLOSED = "TargetClosedError"

WALLET_READY_JS = "() => document.documentElement.innerHTML.includes('wallet?downloads=1')"
"""会员页的次数数据是页面载入后才内嵌进来的 (实测晚几秒), 等它出现再读."""

MEMBER_HEADER_JS = """async () => {
  try {
    const r = await fetch('/api/member/header', {credentials: 'include', cache: 'no-store'});
    let body = null;
    try { body = await r.json(); } catch (e) {}
    return {status: r.status, challenge: r.headers.get('cf-mitigated') === 'challenge', body: body};
  } catch (e) {
    return {status: 0, challenge: false, body: null};
  }
}"""
"""在页面里取会员接口 (带页面自己的 cookie 与设备凭证); 只返回状态码、是否被人机验证拦下、JSON 正文."""

type Sleep = Callable[[float], Awaitable[None]]


class ForumBrowser:
    """``ForumGateway`` 的真实现. 懒启动: 第一次读页面时才开浏览器 (没有到期的番号时整个任务不开浏览器)."""

    def __init__(
        self,
        hub: ForumHub,
        *,
        base_url: str,
        proxy: str | None,
        window_mode: ForumWindowMode,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self._hub = hub
        self._base = base_url.rstrip("/")
        self._options = ForumLaunchOptions(proxy or None, window_mode)
        self._sleep = sleep
        self._stack: AsyncExitStack | None = None
        self._page: Any = None

    # --- 浏览器 ---

    async def _ensure_page(self) -> Any:
        if self._page is not None:
            return self._page
        if not self._hub.lock.try_acquire():
            raise ForumStopped(StopReason.BROWSER_BUSY)
        stack = AsyncExitStack()
        started = False
        try:
            self._hub.profile_dir.mkdir(parents=True, exist_ok=True)
            context = await stack.enter_async_context(self._hub.launcher(self._hub.profile_dir, self._options))
            self._page = context.pages[0] if context.pages else await context.new_page()
            started = True
        except Exception as exc:
            logger.warning("forum browser not started", error_class=type(exc).__name__)
            raise ForumStopped(StopReason.BROWSER_UNAVAILABLE) from exc
        finally:
            if not started:
                # 失败或被取消 (CancelledError) 都走这里: 关浏览器时再被取消, 锁也照样放掉
                self._page = None
                try:
                    await _close_quietly(stack)
                finally:
                    self._hub.lock.release()
        self._stack = stack
        return self._page

    async def aclose(self) -> None:
        stack, self._stack, self._page = self._stack, None, None
        if stack is None:
            return
        try:
            await _close_quietly(stack)
        finally:
            self._hub.lock.release()

    # --- 导航 ---

    async def _open(self, path: str) -> Any:
        page = await self._ensure_page()
        try:
            await page.goto(self._base + path, wait_until="domcontentloaded", timeout=NAVIGATION_TIMEOUT_MS)
        except Exception as exc:
            if type(exc).__name__ == _TARGET_CLOSED:
                raise ForumStopped(StopReason.BROWSER_UNAVAILABLE) from exc
            logger.warning("forum navigation failed", path=urlparse(path).path, error_class=type(exc).__name__)
            raise ItemFailed("navigation_failed") from exc
        await self._pass_challenge(page)
        if urlparse(page.url).path.startswith("/login"):
            raise ForumStopped(StopReason.LOGIN_REQUIRED)
        return page

    async def _pass_challenge(self, page: Any) -> None:
        """标题是人机验证页时每 3 秒看一次, 最多等 60 秒; 没过就停整个任务."""
        polls = int(CHALLENGE_WAIT_S // CHALLENGE_POLL_S)
        seen = False
        for attempt in range(polls + 1):
            try:
                title = await page.title()
            except Exception:  # 页面正在跳转 (验证过了之后站点会重新载入): 看过验证页就再等一轮, 否则当作不是验证页
                if not seen:
                    return
                title = ""
            if not is_challenge_title(title) and (title or not seen):
                return
            seen = seen or is_challenge_title(title)
            if attempt < polls:
                await self._sleep(CHALLENGE_POLL_S)
        raise ForumStopped(StopReason.CHALLENGE_REQUIRED)

    async def _content(self, page: Any) -> str:
        """页面 HTML; 页面正在跳转等读不到时是这一项失败, 浏览器没了才停整个任务."""
        try:
            return await page.content()
        except Exception as exc:
            if type(exc).__name__ == _TARGET_CLOSED:
                raise ForumStopped(StopReason.BROWSER_UNAVAILABLE) from exc
            raise ItemFailed("page_content_failed") from exc

    async def _member_logged_out(self, page: Any) -> bool:
        """会员接口是否明确说没登录. 被人机验证拦下按验证处理 (停任务); 读不到 / 5xx 不算没登录, 抛 ``ItemFailed``."""
        try:
            response = await page.evaluate(MEMBER_HEADER_JS)
        except Exception as exc:
            if type(exc).__name__ == _TARGET_CLOSED:
                raise ForumStopped(StopReason.BROWSER_UNAVAILABLE) from exc
            raise ItemFailed("member_check_failed") from exc
        if member_header_challenged(response):
            raise ForumStopped(StopReason.CHALLENGE_REQUIRED)
        if member_header_logged_in(response):
            return False
        if member_header_logged_out(response):
            return True
        raise ItemFailed("member_check_failed")

    async def _require_login(self, page: Any, html: str) -> None:
        """页面上没有想要的内容时区分: 登录失效 (停任务) 还是别的 (这一项失败).

        只有明确证据才判登录失效: 页面带「請先登入」, 或会员接口明确说没登录.
        """
        if has_login_required_marker(html) or await self._member_logged_out(page):
            raise ForumStopped(StopReason.LOGIN_REQUIRED)

    # --- ForumGateway ---

    async def fetch_wallet(self) -> Wallet:
        page = await self._open("/passes")
        try:
            await page.wait_for_function(WALLET_READY_JS, timeout=WALLET_WAIT_MS)
        except Exception as exc:
            if type(exc).__name__ == _TARGET_CLOSED:
                raise ForumStopped(StopReason.BROWSER_UNAVAILABLE) from exc
            # 超时: 照原来读一遍, 读不到再走登录检查与 wallet_unparsed
        html = await self._content(page)
        wallet = parse_wallet(html)
        if wallet is None:
            await self._require_login(page, html)
            raise ItemFailed("wallet_unparsed")
        return wallet

    async def search(self, number: str) -> list[SearchHit]:
        page = await self._open(f"/search?q={quote(number, safe='')}")
        try:
            await page.wait_for_selector("div.search-results[aria-busy='false']", timeout=SEARCH_WAIT_MS)
        except Exception as exc:
            if type(exc).__name__ == _TARGET_CLOSED:
                raise ForumStopped(StopReason.BROWSER_UNAVAILABLE) from exc
            await self._require_login(page, await self._content(page))
            raise ItemFailed("search_timeout") from exc
        html = await self._content(page)
        hits = parse_search_results(html)
        if not hits:
            await self._require_login(page, html)  # 没登录时搜索区只显示「請先登入」, 看起来像「没有结果」
        return hits

    async def download(self, resource_id: str, dest_dir: Path, *, allow: Callable[[ResourcePage], bool]) -> Downloaded:
        page = await self._open(f"/resources/{quote(resource_id, safe='')}")
        try:
            await page.wait_for_selector("section#thread-attachments", timeout=ATTACHMENTS_WAIT_MS)
        except Exception as exc:
            if type(exc).__name__ == _TARGET_CLOSED:
                raise ForumStopped(StopReason.BROWSER_UNAVAILABLE) from exc
            html = await self._content(page)
            body = _body_links_page(html)
            if body is not None:
                return body  # 没有附件区、链接在正文 (如 BT 綜合區): 不点任何东西
            await self._require_login(page, html)
            raise ItemFailed("no_attachment") from exc
        html = await self._content(page)
        parsed = parse_resource_page(html)
        if not parsed.attachments:
            body = _body_links_page(html)
            if body is not None:
                return body
            raise ItemFailed("no_attachment")
        attachment = parsed.attachments[0]
        if not attachment.quota_free:
            # 钱: 只点「額度免費」的附件. 付费附件 (点了要花点数) 与判断不了的一律不点; 终态, 不扣次数, 不重试
            logger.warning("forum attachment not quota-free, not clicked", resource=resource_id)
            return Downloaded(parsed, None, rejected="paid_attachment")
        if not allow(parsed):
            return Downloaded(parsed, None)
        if not _SLOT_ID.match(attachment.slot_id):
            raise ItemFailed("bad_attachment_id")
        size = attachment.size_bytes
        if size is not None and size > MAX_ATTACHMENT_BYTES:
            return Downloaded(parsed, None, rejected="attachment_too_large")  # 没点下载, 没扣次数; 终态, 不再重试
        dest_dir.mkdir(parents=True, exist_ok=True)
        selector = f'article.attachment[data-slot-id="{attachment.slot_id}"] .file-get button'
        try:
            async with page.expect_download(timeout=DOWNLOAD_TIMEOUT_MS) as pending:
                await page.click(selector)  # 只点一次
            download = await pending.value
            name = safe_filename(download.suggested_filename or "", fallback=safe_filename(attachment.filename))
            target = dest_dir / name
            await download.save_as(str(target))
        except Exception as exc:
            if type(exc).__name__ == _TARGET_CLOSED:
                raise ForumStopped(StopReason.BROWSER_UNAVAILABLE) from exc
            dialog = await _dismiss_dialog(page)
            logger.warning("forum download failed", error_class=type(exc).__name__, dialog_appeared=dialog)
            raise ItemFailed("download_failed") from exc
        if target.stat().st_size > MAX_ATTACHMENT_BYTES:
            target.unlink(missing_ok=True)
            return Downloaded(parsed, None, rejected="attachment_too_large", charged=True)  # 已下载已扣次数; 终态
        return Downloaded(parsed, target)


def _body_links_page(html: str) -> Downloaded | None:
    """第一楼正文里有可抽的链接就给出 (不下载、不扣次数); 没有为 ``None``."""
    text = parse_post_body_text(html)
    links, _ = extract_text(text) if text else ([], None)
    if not links:
        return None
    return Downloaded(parse_resource_page(html), None, body_text=text)


async def _dismiss_dialog(page: Any) -> bool:
    """点击后没有下载却出现了弹窗 (多半是购买确认): 不点弹窗里的任何按钮, 只按 Escape 关掉. 返回是否有弹窗."""
    try:
        if await page.query_selector("[role=dialog]") is None:
            return False
    except Exception:
        return False
    try:
        await page.keyboard.press("Escape")
    except Exception as exc:
        logger.warning("forum dialog escape failed", error_class=type(exc).__name__)
    return True


async def _close_quietly(stack: AsyncExitStack) -> None:
    try:
        await stack.aclose()
    except Exception as exc:  # 用户 / 系统先关掉了浏览器: 不影响收尾
        logger.debug("forum browser close error", error_class=type(exc).__name__)
