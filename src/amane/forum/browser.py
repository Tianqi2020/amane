"""论坛站点读写的真实现: 持久化 camoufox 里的一个页面 (``ForumGateway``).

- 与登录窗口共用同一个配置目录与互斥锁 (``hub.ProfileLock``): 登录窗口开着时起不来 (``ForumStopped(BROWSER_BUSY)``).
- 屏外模式 (Windows) 只在用户空闲时启动浏览器: 空闲不足 ``idle_minutes`` 分钟就 ``ForumStopped(USER_ACTIVE)``, 不启动 (见 ``offscreen`` 模块说明).
- 开页面后若标题是 Cloudflare 人机验证页, 最多等 ``CHALLENGE_WAIT_S`` 秒 (每 ``CHALLENGE_POLL_S`` 秒看一次); 有窗口时它多半自己就过了.
  没过就 ``ForumStopped(CHALLENGE_REQUIRED)``, 不重试. 看到验证页时让屏外守护 ``hold`` (窗口留在 / 挪回屏幕角落, 验证页只有窗口可见才自己过),
  验证过了 (或本来就不是验证页) 再 ``release`` (挪到屏外).
- 登录失效 (被带去登录页、页面写着「請先登入」、会员接口说没登录) 就 ``ForumStopped(LOGIN_REQUIRED)``.
- 日志只写页面路径与结果类别, 不写页面文本、cookie 与账号.
"""

from __future__ import annotations

import asyncio
import re
import sys
import time
from contextlib import AsyncExitStack
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import quote, urlparse

import structlog

from .codes import safe_filename
from .errors import ForumStopped, ItemFailed, StopReason
from .extract import extract_text
from .gateway import MAX_ATTACHMENT_BYTES, Downloaded
from .offscreen import WindowGate, guard_wanted, launch_blocker
from .parse import (
    CHALLENGE_URL_MARKER,
    ResourcePage,
    SearchCooldown,
    SearchHit,
    Wallet,
    button_verdict,
    detect_search_cooldown,
    has_challenge_html_marker,
    has_login_required_marker,
    is_challenge_page,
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


class _NavigationResponse(Protocol):
    """Playwright ``Response`` 里这里用到的部分."""

    @property
    def status(self) -> int: ...

    @property
    def headers(self) -> dict[str, str]: ...


CHALLENGE_WAIT_S = 60.0
RELAUNCH_ATTEMPTS = 3
RELAUNCH_WAIT_S = 2.0
"""重启浏览器时因配置目录锁等原因起不来: 最多试这么多次, 每次之间等这么多秒, 仍失败才报 ``BROWSER_UNAVAILABLE``."""
CHALLENGE_POLL_S = 3.0
NAVIGATION_TIMEOUT_MS = 45_000
SEARCH_WAIT_MS = 30_000
ATTACHMENTS_WAIT_MS = 20_000
WALLET_WAIT_MS = 20_000
WALLET_POLL_MS = 500
WALLET_ATTEMPTS = 2
DOWNLOAD_TIMEOUT_MS = 60_000
SEARCH_MIN_INTERVAL_S = 30.0
"""两次搜索之间至少隔这么久 (站方每搜一次要冷却 30 秒到 2 分钟, 用户 12-18 说); 设置 ``forum.search_min_interval_s`` 可改."""
SEARCH_COOLDOWN_DEFAULT_S = 120.0
"""被冷却但页面没写秒数时的保守等待."""
SEARCH_COOLDOWN_MAX_S = 180.0
"""冷却等待的封顶."""
SEARCH_COOLDOWN_MARGIN_S = 5.0
"""页面写的秒数之外再多等的余量."""

_SLOT_ID = re.compile(r"^[A-Za-z0-9_-]+$")
_TARGET_CLOSED = "TargetClosedError"

BUTTON_WAIT_MS = 5_000
BUTTON_READY_JS = """() => {
  const b = document.querySelector('section#thread-attachments .file-get button');
  return !!b && b.innerText.trim().length > 0;
}"""
DIALOG_SELECTOR = "dialog[open], [role=dialog], [role=alertdialog], [aria-modal=true]"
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


class _NeedRelaunch(Exception):
    """放行过之后又遇到人机验证页 (内部信号, 不出本模块)."""


type Sleep = Callable[[float], Awaitable[None]]
type Blocker = Callable[[], StopReason | None]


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
        idle_minutes: int = 0,
        blocker: Blocker | None = None,
        platform: str | None = None,
        search_min_interval_s: float = SEARCH_MIN_INTERVAL_S,
        search_cooldown_default_s: float = SEARCH_COOLDOWN_DEFAULT_S,
        search_cooldown_max_s: float = SEARCH_COOLDOWN_MAX_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._hub = hub
        self._min_interval = search_min_interval_s
        self._cooldown_default = search_cooldown_default_s
        self._cooldown_max = search_cooldown_max_s
        self._clock = clock
        self._last_search_at: float | None = None
        self._last_status: int | None = None
        self._last_retry_after: str | None = None
        self._base = base_url.rstrip("/")
        self._gate = WindowGate()
        self._options = ForumLaunchOptions(proxy or None, window_mode, self._gate)
        self._sleep = sleep
        self._blocker: Blocker = blocker or (lambda: launch_blocker(window_mode, idle_minutes, platform=platform))
        self._guarded = guard_wanted(window_mode, sys.platform if platform is None else platform)
        self._relaunches = 0
        self._stack: AsyncExitStack | None = None
        self._page: Any = None

    # --- 浏览器 ---

    def _require_launchable(self) -> None:
        """现在不适合启动会抢前台的浏览器 (用户在用电脑 / 锁屏 / 全屏, 见 ``offscreen.launch_blocker``) 就不启动, 推迟."""
        reason = self._blocker()
        if reason is not None:
            logger.info("forum browser not started, postponed", reason=reason.value)
            raise ForumStopped(reason)

    async def _ensure_page(self) -> Any:
        if self._page is not None:
            return self._page
        self._require_launchable()
        self._gate.hold()  # 新启动的窗口在角落, 守护先保持, 过了验证再放行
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
        for _ in range(2):
            try:
                response = await page.goto(
                    self._base + path, wait_until="domcontentloaded", timeout=NAVIGATION_TIMEOUT_MS
                )
                self._remember_response(response)
            except Exception as exc:
                if type(exc).__name__ == _TARGET_CLOSED:
                    raise ForumStopped(StopReason.BROWSER_UNAVAILABLE) from exc
                self._gate.release()  # 还没确认是验证页: 别让窗口一直停在角落
                logger.warning("forum navigation failed", path=urlparse(path).path, error_class=type(exc).__name__)
                raise ItemFailed("navigation_failed") from exc
            try:
                await self._pass_challenge(page)
            except _NeedRelaunch:
                page = await self._relaunch()
                continue
            break
        if urlparse(page.url).path.startswith("/login"):
            raise ForumStopped(StopReason.LOGIN_REQUIRED)
        return page

    def _remember_response(self, response: _NavigationResponse | None) -> None:
        """记下导航响应的状态码与 ``Retry-After`` (识别搜索冷却用); 没有响应 (同页跳转) 就当没有."""
        self._last_status = response.status if response is not None else None
        self._last_retry_after = response.headers.get("retry-after") if response is not None else None

    async def _relaunch(self) -> Any:
        """放行过之后又遇到验证页 (站方的通行状态约 30 分钟过期): 不把窗口挪回角落 (那会在用户眼前弹窗), 而是在适合启动的时候关掉浏览器、
        在同一个任务里重启一次 (启动时走首次流程: 窗口在角落过验证, 过了再挪走). 不适合启动 -> 推迟 (``USER_ACTIVE`` / ``SCREEN_LOCKED``);
        每个任务最多重启一次, 再遇到按 ``CHALLENGE_REQUIRED``."""
        if self._relaunches >= 1:
            raise ForumStopped(StopReason.CHALLENGE_REQUIRED)
        self._require_launchable()
        self._relaunches += 1
        logger.info("forum browser relaunching, challenge appeared again")
        await self.aclose()
        for attempt in range(RELAUNCH_ATTEMPTS):
            try:
                return await self._ensure_page()
            except ForumStopped as stop:
                # 刚关掉的 Firefox 还没放开配置目录的锁时新实例起不来 (BROWSER_UNAVAILABLE): 短暂等待再试几次; 别的原因 (用户在用电脑等) 直接抛
                if stop.reason is not StopReason.BROWSER_UNAVAILABLE or attempt + 1 >= RELAUNCH_ATTEMPTS:
                    raise
                await self._sleep(RELAUNCH_WAIT_S)
        raise ForumStopped(StopReason.BROWSER_UNAVAILABLE)  # 不会走到这里 (循环里要么返回要么抛)

    async def _pass_challenge(self, page: Any) -> None:
        """是人机验证页 (标题 / 链接带 ``__cf_chl`` / 短页面的 HTML 带挑战标记, 见 ``is_challenge_page``) 时每 3 秒看一次, 最多等 60 秒; 没过就停整个任务.

        第一次看到验证页时窗口在屏幕角落 (守护保持, 验证才自己过); 通过 (或本来就不是验证页) 后 ``release`` 挪到屏外.
        守护已放行 (gate 没在保持: 通过过验证、或导航失败时放行过) 之后又看到验证页: 抛 ``_NeedRelaunch``, 由调用方 ``_relaunch``."""
        polls = int(CHALLENGE_WAIT_S // CHALLENGE_POLL_S)
        seen = False
        for attempt in range(polls + 1):
            try:
                title = await page.title()
            except Exception:  # 页面正在跳转 (验证过了之后站点会重新载入): 看过验证页就再等一轮, 否则当作不是验证页
                if not seen:
                    self._gate.release()
                    return
                title = ""
            try:
                html: str | None = await page.content()
            except Exception:  # 读不到 HTML 只看标题和链接
                html = None
            challenged = is_challenge_page(title, str(page.url or ""), html)
            if not challenged and (title or not seen):
                self._gate.release()
                return
            if challenged and not seen and self._guarded and not self._gate.held:
                raise _NeedRelaunch
            seen = seen or challenged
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

    async def _verify_button(self, page: Any, selector: str, resource_id: str) -> str:
        """点击前再核对一次: 选择器恰好命中 1 个按钮, 且按钮当前的文字仍是免费写法 (``free``); 否则不点: ``paid`` (有付费证据) / ``unknown``."""
        try:
            locator = page.locator(selector)
            count = await locator.count()
            text = await locator.inner_text() if count == 1 else ""
        except Exception as exc:
            if type(exc).__name__ == _TARGET_CLOSED:
                raise ForumStopped(StopReason.BROWSER_UNAVAILABLE) from exc
            count, text = -1, ""
        verdict = button_verdict(text) if count == 1 else "unknown"
        if verdict != "free":
            logger.warning("forum download button check failed, not clicked", resource=resource_id, matches=count)
        return verdict

    # --- ForumGateway ---

    async def _wait_wallet(self, page: Any) -> None:
        try:
            await page.wait_for_function(WALLET_READY_JS, polling=WALLET_POLL_MS, timeout=WALLET_WAIT_MS)
        except Exception as exc:
            if type(exc).__name__ == _TARGET_CLOSED:
                raise ForumStopped(StopReason.BROWSER_UNAVAILABLE) from exc
            # 超时: 调用方照原来读一遍

    async def fetch_wallet(self) -> Wallet:
        """开 /passes 等次数数据出现. 等不到时 (多半是 Cloudflare 挑战页没被认出来 / 数据没载入) 先再过一次挑战检测, 重新打开 /passes 再等一次 (最多两次)."""
        html = ""
        for attempt in range(WALLET_ATTEMPTS):
            page = await self._open("/passes")
            await self._wait_wallet(page)
            html = await self._content(page)
            wallet = parse_wallet(html)
            if wallet is not None:
                return wallet
            if attempt + 1 < WALLET_ATTEMPTS and not has_login_required_marker(html):
                try:
                    await self._pass_challenge(page)  # 挑战页没过 -> CHALLENGE_REQUIRED, 停任务
                except _NeedRelaunch:
                    await self._relaunch()
        await self._require_login(page, html)
        await self._log_wallet_diagnostics(page, html)
        raise ItemFailed("wallet_unparsed")

    async def _log_wallet_diagnostics(self, page: Any, html: str) -> None:
        """读不到次数时只记几个布尔 / 数字 (不记页面内容与标题文字), 看是哪一类原因."""
        try:
            title_len = len(await page.title())
        except Exception:
            title_len = -1
        logger.warning(
            "forum wallet unavailable",
            title_len=title_len,
            url_has_cf_chl=CHALLENGE_URL_MARKER in str(page.url or ""),
            html_len=len(html),
            challenge_marker=has_challenge_html_marker(html),
            wallet_marker="wallet?downloads=1" in html,
        )

    async def _pace_search(self) -> None:
        """距上一次搜索不足最小间隔就补足 (用可注入的 ``sleep`` 与 ``clock``)."""
        if self._last_search_at is not None:
            remaining = self._min_interval - (self._clock() - self._last_search_at)
            if remaining > 0:
                logger.info("forum search spaced out", wait_s=round(remaining, 1))
                await self._sleep(remaining)

    def _cooldown_wait(self, cooldown: SearchCooldown) -> float:
        base = (
            float(cooldown.seconds) + SEARCH_COOLDOWN_MARGIN_S
            if cooldown.seconds is not None
            else self._cooldown_default
        )
        return min(base, self._cooldown_max)

    async def _search_once(self, query: str) -> tuple[list[SearchHit], SearchCooldown | None]:
        """搜一次. 返回 (结果, 冷却); 冷却不是「没有结果」, 也不是超时: 有冷却时结果为空."""
        self._last_search_at = self._clock()
        page = await self._open(f"/search?q={quote(query, safe='')}")
        cooldown = detect_search_cooldown("", status=self._last_status, retry_after=self._last_retry_after)
        if cooldown is not None:
            return [], cooldown
        try:
            await page.wait_for_selector("div.search-results[aria-busy='false']", timeout=SEARCH_WAIT_MS)
        except Exception as exc:
            if type(exc).__name__ == _TARGET_CLOSED:
                raise ForumStopped(StopReason.BROWSER_UNAVAILABLE) from exc
            html = await self._content(page)
            cooldown = detect_search_cooldown(html)
            if cooldown is not None:
                return [], cooldown
            await self._require_login(page, html)
            raise ItemFailed("search_timeout") from exc
        html = await self._content(page)
        hits = parse_search_results(html)
        if not hits:
            cooldown = detect_search_cooldown(html)  # 冷却提示可能就写在空的结果区里, 不能当「没有结果」
            if cooldown is not None:
                return [], cooldown
            await self._require_login(page, html)  # 没登录时搜索区只显示「請先登入」, 看起来像「没有结果」
        return hits, None

    async def search(self, number: str) -> list[SearchHit]:
        """按番号搜帖. 搜索词里的 ``-`` 一律换成空格 (站方搜索有时带 ``-`` 搜不到, 用户 12-18 定, 只搜这一种写法);
        遇到搜索冷却就按提示的秒数等一次、同一个查询只重试一次, 再冷却按 ``search_cooldown`` 失败 (不记成没有结果)."""
        query = number.replace("-", " ")
        await self._pace_search()
        hits, cooldown = await self._search_once(query)
        if cooldown is None:
            return hits
        wait = self._cooldown_wait(cooldown)
        logger.warning("forum search cooldown", wait_s=wait, page_seconds=cooldown.seconds, rule=cooldown.rule)
        await self._sleep(wait)
        hits, cooldown = await self._search_once(query)
        if cooldown is not None:
            logger.warning("forum search cooldown again, giving up", page_seconds=cooldown.seconds, rule=cooldown.rule)
            raise ItemFailed("search_cooldown")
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
        await _wait_for_button_text(page)
        html = await self._content(page)
        parsed = parse_resource_page(html)
        if not parsed.attachments:
            body = _body_links_page(html)
            if body is not None:
                return body
            raise ItemFailed("no_attachment")
        if parsed.remaining is not None and parsed.remaining <= 0:
            return Downloaded(parsed, None)  # 页面写明本版今日剩余 0: 按配额跳过 (在付费判断之前), 明天再来
        # 钱: 只点要点的按钮上写「按次數下載」的附件 (多个附件时取第一个这样的, 判定与点击是同一个 slot)
        free = next((a for a in parsed.attachments if a.quota_free), None)
        if free is None or parsed.remaining is None:
            verdict = _terminal_verdict(parsed)
            if free is None and verdict is not None:
                logger.warning("forum attachment not downloadable, not clicked", resource=resource_id, result=verdict)
                return Downloaded(parsed, None, rejected=verdict)  # 终态: 不扣次数, 不重试
            logger.warning("forum attachment cost unknown, not clicked", resource=resource_id)
            raise ItemFailed("quota_unknown")  # 判断不了: 不点, 不记 downloaded_at, 下次搜索再处理
        attachment = free
        if not allow(parsed):
            return Downloaded(parsed, None)
        if not _SLOT_ID.match(attachment.slot_id):
            raise ItemFailed("bad_attachment_id")
        size = attachment.size_bytes
        if size is not None and size > MAX_ATTACHMENT_BYTES:
            return Downloaded(parsed, None, rejected="attachment_too_large")  # 没点下载, 没扣次数; 终态, 不再重试
        dest_dir.mkdir(parents=True, exist_ok=True)
        selector = (
            f'section#thread-attachments article.attachment[data-slot-id="{attachment.slot_id}"] .file-get button'
        )
        if await self._verify_button(page, selector, resource_id) != "free":
            raise ItemFailed("quota_unknown")  # 静态解析说免费、实时按钮不是: 判断不了, 不点 (不记付费终态)
        clicked = False
        try:
            async with page.expect_download(timeout=DOWNLOAD_TIMEOUT_MS) as pending:
                await page.click(selector)  # 只点一次
                clicked = True
            download = await pending.value
            name = safe_filename(download.suggested_filename or "", fallback=safe_filename(attachment.filename))
            target = dest_dir / name
            await download.save_as(str(target))
            saved_bytes = target.stat().st_size
        except Exception as exc:
            if type(exc).__name__ == _TARGET_CLOSED:
                raise ForumStopped(StopReason.BROWSER_UNAVAILABLE) from exc
            dialog = await _dismiss_dialog(page)
            logger.warning("forum download failed", error_class=type(exc).__name__, dialog_appeared=dialog)
            raise ItemFailed("download_failed", clicked=clicked) from exc
        if saved_bytes > MAX_ATTACHMENT_BYTES:
            target.unlink(missing_ok=True)
            return Downloaded(parsed, None, rejected="attachment_too_large", charged=True)  # 已下载已扣次数; 终态
        return Downloaded(parsed, target)


def _terminal_verdict(parsed: ResourcePage) -> str | None:
    """没有可点的免费附件时的终态: 所有附件的按钮都写着付费 → ``paid_attachment``; 都是付费或没权限 (至少一个没权限) → ``no_permission``; 其余判断不了为 ``None``."""
    attachments = parsed.attachments
    if attachments and all(a.paid_evidence for a in attachments):
        return "paid_attachment"
    if attachments and all(a.paid_evidence or a.no_permission for a in attachments):
        return "no_permission"
    return None


def _body_links_page(html: str) -> Downloaded | None:
    """第一楼正文里有可抽的链接就给出 (不下载、不扣次数); 没有为 ``None``."""
    text = parse_post_body_text(html)
    links, _ = extract_text(text) if text else ([], None)
    if not links:
        return None
    return Downloaded(parse_resource_page(html), None, body_text=text)


async def _wait_for_button_text(page: Any) -> None:
    """读页面前等下载按钮出现且文字不为空 (按钮文字是判断免费与否的依据, 页面还在渲染时会读到空); 超时照常往下走 (读到空按判断不了, 不点)."""
    try:
        await page.wait_for_function(BUTTON_READY_JS, polling=WALLET_POLL_MS, timeout=BUTTON_WAIT_MS)
    except Exception as exc:
        if type(exc).__name__ == _TARGET_CLOSED:
            raise ForumStopped(StopReason.BROWSER_UNAVAILABLE) from exc


async def _dismiss_dialog(page: Any) -> bool:
    """点击后没有下载却出现了弹窗 (多半是购买确认): 不点弹窗里的任何按钮, 只按 Escape 关掉. 返回是否有可见的弹窗 (关着的 ``<dialog>`` 不算)."""
    try:
        visible = False
        for element in await page.query_selector_all(DIALOG_SELECTOR):
            if await element.is_visible():
                visible = True
                break
        if not visible:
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
