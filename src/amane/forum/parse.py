"""论坛页面解析 (纯函数): 搜索结果、帖子页、会员页里内嵌的次数数据、会员接口应答.

站点是 Next.js: 搜索结果与帖子页的结构取自 2026-12 的真实页面 (只对照结构, 夹具是手写的最小页面); 站方改版时只改这里.
解析结果只含番号相关的公开信息, 不含账号、会员与页面其它文本.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from parsel import Selector

_RESOURCE_HREF = re.compile(r"/resources/([A-Za-z0-9_-]+)")
_BOARD_HREF = re.compile(r"/boards/([A-Za-z0-9_-]+)")
_SIZE = re.compile(r"^\s*([\d.]+)\s*([KMGT]?B)\s*$", re.IGNORECASE)
_UNITS = {"B": 1, "KB": 1024, "MB": 1024**2, "GB": 1024**3, "TB": 1024**4}

#: 页面里表示「没登录」的提示 (搜索区 / 帖子页的权限提示).
LOGIN_REQUIRED_MARKERS = ("請先登入", "请先登录", "請先登錄")
#: Cloudflare 人机验证页的标题.
CHALLENGE_TITLE_MARKERS = (
    "just a moment",
    "attention required",
    "安全驗證",
    "安全验证",
    "请稍候",
    "請稍候",
    "しばらくお待ちください",
)
#: 挑战页的链接里带这个 (Cloudflare 挑战通过前的地址会带 ``__cf_chl_rt_tk`` / ``__cf_chl_tk`` 等参数).
CHALLENGE_URL_MARKER = "__cf_chl"
#: 挑战页的 HTML 里有这些 (``cf-chl``: 挑战脚本与组件的标识; 路径: 挑战脚本). 正常页面有时也带 Cloudflare 的 ``/scripts/jsd/`` 探测脚本, 那个不算.
_CHALLENGE_HTML_PATTERN = re.compile(r"cf-chl|/cdn-cgi/challenge-platform/(?!scripts/jsd/)")
CHALLENGE_HTML_MAX_CHARS = 40_000
"""只有页面不长时才按 HTML 标记判挑战: 真挑战页约 20k, 正常页面 (会员页、搜索、帖子) 都在 60k 以上, 而且有的带着 Turnstile 小组件 (``cf-chl-widget``), 不能因此当成挑战页等 60 秒."""
#: 要点的下载按钮上写「按次數下載」才是额度免费 (按次数下载, 不扣点数); 付费的写「N 點下載」. 「額度免費」在价目表里 (给所有身份看), 只当旁证.
QUOTA_BUTTON_MARKERS = ("按次數下載", "按次数下载")
#: 付费证据: 「N 點下載」「N 點數下載」「N 点数下载」等写法.
_PAID_PATTERN = re.compile(r"\d+\s*[點点][數数]?\s*下[載载]")
#: 点击会花钱的字样 (只在按钮与文件信息行里找; 价目表里给别的身份看的「原價」不算).
PAID_WORDS = ("原價", "原价", "積分", "积分", "購買", "购买", "使用點", "使用点", "扣點", "扣点")
#: 按钮文字里出现点数价格 (``4 點`` / ``4點``)、点数、扣点、「扣」字样, 就不算免费 (哪怕同时写着「按次數下載」: 如「按次數下載（需 4 點）」).
_BUTTON_PRICE = re.compile(r"\d+\s*[點点]")
BUTTON_PAID_WORDS = (*PAID_WORDS, "點數", "点数")  # 「扣點/扣点」已在 PAID_WORDS 里; 单独一个「扣」不算付费证据
#: 按钮上写明没有下载权限 / 要升级: 终态 ``no_permission`` (「升級會員後按次數下載」也不免费).
BUTTON_NO_PERMISSION_WORDS = (
    "無下載資格",
    "无下载资格",
    "沒有權限",
    "没有权限",
    "無權限",
    "无权限",
    "權限不足",
    "权限不足",
    "升級",
    "升级",
)
_REMAINING = re.compile(r"本版今日剩[餘余]\D{0,5}?(\d+)")
#: 登出入口的字样 (只在去掉脚本与样式后的页面文字里找).
LOGOUT_MARKERS = ("登出", "logout", "log out", "sign out")


@dataclass(frozen=True, slots=True)
class SearchHit:
    resource_id: str
    board_id: str | None
    board_name: str | None
    title: str


@dataclass(frozen=True, slots=True)
class Attachment:
    slot_id: str
    filename: str
    size_text: str | None = None
    quota_free: bool = False
    """要点的那个下载按钮 (``.file-get button``, 恰好 1 个) 写「按次數下載」且附件块没有任何付费证据. 判断不了时一律是 ``False`` (不点)."""
    paid_evidence: bool = False
    """要点的按钮本身写着要付费 (点数价格 / 「N 點下載」/「原價」「積分」「購買」等). 证据只出现在文件信息行或整块文字里的不算 (降为判断不了)."""
    no_permission: bool = False
    """要点的按钮写明没有下载权限 / 要升级 (「無下載資格」「升級」)."""

    @property
    def size_bytes(self) -> int | None:
        return parse_size(self.size_text)


@dataclass(frozen=True, slots=True)
class ResourcePage:
    board_id: str | None
    board_name: str | None
    attachments: tuple[Attachment, ...]
    remaining: int | None
    """「本版今日剩餘 N 次」里的 N; 页面没有这块时为 ``None``."""


@dataclass(frozen=True, slots=True)
class BoardQuota:
    name: str
    daily_limit: int | None
    used: int
    pool_id: str = ""
    """所属次数池; 同一个池的几个板块共用 ``used`` (空 = 板块自己一个池)."""


@dataclass(frozen=True, slots=True)
class Wallet:
    boards: dict[str, BoardQuota]
    valid_until: datetime | None
    """次数的重置时间 (站方给的带时区时间; 北京时间 0 点)."""
    today_downloads: int


def _text(node: Selector) -> str:
    return " ".join(node.xpath("string(.)").get("").split())


def parse_size(text: str | None) -> int | None:
    """「1.9 KB」→ 字节数; 认不出为 ``None``."""
    if not text:
        return None
    match = _SIZE.match(text)
    if match is None:
        return None
    return int(float(match.group(1)) * _UNITS[match.group(2).upper()])


def has_login_required_marker(html: str) -> bool:
    return any(marker in html for marker in LOGIN_REQUIRED_MARKERS)


def is_challenge_title(title: str) -> bool:
    lowered = title.casefold()
    return any(marker in lowered for marker in CHALLENGE_TITLE_MARKERS)


def has_challenge_html_marker(html: str) -> bool:
    return len(html) < CHALLENGE_HTML_MAX_CHARS and _CHALLENGE_HTML_PATTERN.search(html) is not None


def is_challenge_page(title: str, url: str, html: str | None = None) -> bool:
    """是否 Cloudflare 人机验证页: 标题 (含日文 / 英文写法)、链接带 ``__cf_chl``、或 (短页面的) HTML 带挑战标记. ``html`` 读不到时传 ``None``, 只看标题与链接."""
    if is_challenge_title(title) or CHALLENGE_URL_MARKER in url:
        return True
    return html is not None and has_challenge_html_marker(html)


def visible_text(html: str) -> str:
    """去掉脚本与样式后的页面文字. 登录判定只看它: 页面脚本里常同时写着登录与登出字样 (JavLibrary 踩过), 源码标记没有意义."""
    page = Selector(text=html)
    for node in page.css("script, style, noscript"):
        parent = node.root.getparent()
        if parent is not None:
            parent.remove(node.root)
    return _text(page)


SEARCH_COOLDOWN_SEARCH_WORDS = ("搜尋", "搜索", "搜寻")
SEARCH_COOLDOWN_WAIT_WORDS = ("稍後", "稍后", "請等待", "请等待", "請稍", "请稍", "冷卻", "冷却", "頻繁", "频繁")
_COOLDOWN_SECONDS = re.compile(r"(\d{1,4})\s*(?:秒|seconds?|secs?|s\b)", re.IGNORECASE)
_COOLDOWN_MINUTES = re.compile(r"(\d{1,3})\s*(?:分鐘|分钟|分)")
COOLDOWN_TEXT_MAX_CHARS = 400
"""冷却提示按「同一小段文字」判: 搜索页整页文字里偶然同时有「搜尋」「秒」不算, 只看含这些词的句子 / 提示块."""


@dataclass(frozen=True, slots=True)
class SearchCooldown:
    """论坛搜索冷却 (搜得太频繁): ``seconds`` 是页面 / 响应头写的等待秒数, 没写 (``None``) 时调用方用默认值; ``rule`` 是命中的规则名 (写日志用)."""

    seconds: int | None
    rule: str


def detect_search_cooldown(
    html: str, *, status: int | None = None, retry_after: str | None = None
) -> SearchCooldown | None:
    """是否搜索冷却. 提示文字未实测, 按通用规则识别: HTTP 429 (``Retry-After`` 为秒数时取它); 或可见文字的一小段里同时有「搜尋 / 搜索」「稍後 / 請等待 …」「秒」."""
    if status == 429:
        seconds = int(retry_after.strip()) if retry_after and retry_after.strip().isdigit() else None
        return SearchCooldown(seconds, "http_429")
    if not html:
        return None
    text = visible_text(html)
    for chunk in re.split(r"[。\n!！]", text):
        chunk = chunk.strip()
        if not chunk or len(chunk) > COOLDOWN_TEXT_MAX_CHARS:
            continue
        if not any(w in chunk for w in SEARCH_COOLDOWN_SEARCH_WORDS) or not any(
            w in chunk for w in SEARCH_COOLDOWN_WAIT_WORDS
        ):
            continue
        seconds = _COOLDOWN_SECONDS.search(chunk)
        if seconds is not None:
            return SearchCooldown(int(seconds.group(1)), "text_seconds")
        minutes = _COOLDOWN_MINUTES.search(chunk)
        if minutes is not None:
            return SearchCooldown(int(minutes.group(1)) * 60, "text_minutes")
        if "秒" in chunk:
            return SearchCooldown(None, "text_no_number")
    return None


def has_logout_marker(html: str) -> bool:
    text = visible_text(html).casefold()
    return any(marker in text for marker in LOGOUT_MARKERS)


def search_results_ready(html: str) -> bool:
    """搜索结果容器存在且不在加载中 (``aria-busy`` 为 false)."""
    container = Selector(text=html).css("div.search-results")
    return bool(container) and container[0].attrib.get("aria-busy") == "false"


def parse_search_results(html: str) -> list[SearchHit]:
    """搜索结果 → ``(帖子 id, 板块 id, 板块名, 完整标题)``, 按页面顺序、帖子 id 去重."""
    page = Selector(text=html)
    hits: dict[str, SearchHit] = {}
    for row in page.css("div.search-results article.thread-row"):
        link = row.css("a.resource-title")
        match = _RESOURCE_HREF.search(link[0].attrib.get("href", "")) if link else None
        if match is None or match.group(1) in hits:
            continue
        board = row.css("a.thread-board")
        board_match = _BOARD_HREF.search(board[0].attrib.get("href", "")) if board else None
        hits[match.group(1)] = SearchHit(
            resource_id=match.group(1),
            board_id=board_match.group(1) if board_match else None,
            board_name=(_text(board[0]) or None) if board else None,
            title=_text(link[0]),
        )
    return list(hits.values())


def parse_resource_page(html: str) -> ResourcePage:
    """帖子页 → 板块 (面包屑)、附件列表、本版今日剩余次数."""
    page = Selector(text=html)
    board_id: str | None = None
    board_name: str | None = None
    for link in page.css(".breadcrumb-item a"):
        match = _BOARD_HREF.search(link.attrib.get("href", ""))
        if match is not None:
            board_id, board_name = match.group(1), _text(link) or None
    attachments: list[Attachment] = []
    section = page.css("section#thread-attachments")
    for article in section.css("article.attachment") if section else []:
        slot = article.attrib.get("data-slot-id")
        if not slot:
            continue
        name_node = article.css(".file-name")
        name = (name_node[0].attrib.get("title") or _text(name_node[0])) if name_node else ""
        size_node = article.css(".file-meta span")
        attachments.append(
            Attachment(slot, name, (_text(size_node[0]) or None) if size_node else None, *classify_attachment(article))
        )
    quota = section.css(".attach-quota") if section else []
    count = (
        _REMAINING.search(_text(quota[0])) if quota else None
    )  # 只认「本版今日剩餘 N」, 不取整段里的第一个数字 (「每日 60 次」「12/16」「已用 3 次」)
    return ResourcePage(board_id, board_name, tuple(attachments), int(count.group(1)) if count else None)


def button_verdict(text: str) -> str:
    """下载按钮上的文字 → ``free`` / ``paid`` / ``no_permission`` / ``unknown``.

    写「按次數下載」又带任何付费 / 点数 / 升级信号的一律 ``unknown`` (不点、不记终态: 自相矛盾, 判断不了);
    只有付费信号、没有「按次數下載」才是 ``paid``; 升级 / 没权限字样 (没有「按次數下載」时) 是 ``no_permission``.
    """
    quota = any(marker in text for marker in QUOTA_BUTTON_MARKERS)
    paid = bool(_BUTTON_PRICE.search(text) or _PAID_PATTERN.search(text) or any(w in text for w in BUTTON_PAID_WORDS))
    denied = any(word in text for word in BUTTON_NO_PERMISSION_WORDS)
    if quota:
        return (
            "unknown" if paid or denied or "扣" in text else "free"
        )  # 带「扣」字 (如「扣1次」) 也不点, 但不当付费证据
    if paid:
        return "paid"
    return "no_permission" if denied else "unknown"


def classify_attachment(article: Selector) -> tuple[bool, bool, bool]:
    """一个附件块 → ``(额度免费, 按钮写着付费, 按钮写着没权限)``. 钱: 只看真正要点的按钮; 价目表里的「額度免費」不能当依据.

    文件信息行或整块文字里的付费字样只让附件「不算免费」, 不算明确付费 (终态): 判断不了.
    """
    buttons = [_text(button) for button in article.css(".file-get button")]
    verdicts = [button_verdict(text) for text in buttons]
    info = " ".join(_text(node) for node in article.css(".file-meta"))
    weak = _PAID_PATTERN.search(_text(article)) is not None or any(word in info for word in PAID_WORDS)
    free = not weak and len(buttons) == 1 and verdicts[0] == "free"
    return free, "paid" in verdicts, "no_permission" in verdicts and "paid" not in verdicts


def parse_post_body_text(html: str) -> str:
    """帖子页**第一楼正文**的文字 (含正文里的链接地址); 回复、站点导航、签名不取. 找不到第一楼容器时为空串.

    站方结构: ``article#first-post`` 里 ``.post-text`` 是正文 (``.author-signature`` 在它外面). 文本节点逐个换行连接 (代码框里每条链接单独一行).
    """
    page = Selector(text=html)
    container = page.css("article#first-post .post-text")
    if not container:
        return ""
    node = container[0]
    parts = [text.strip() for text in node.xpath(".//text()").getall() if text.strip()]
    parts.extend(href for href in node.xpath(".//a/@href").getall() if href.strip())
    return "\n".join(parts)


def _embedded_objects(text: str, key: str) -> list[dict[str, Any]]:
    """页面文本里 ``"<key>":{...}`` 形式的 JSON 对象 (Next.js 把数据塞进转义过的脚本字符串, 先原样找, 找不到再还原引号)."""
    found: list[dict[str, Any]] = []
    needle = f'"{key}":'
    decoder = json.JSONDecoder()
    for source in (text, text.replace('\\"', '"')):
        pos = source.find(needle)
        while pos >= 0:
            index = pos + len(needle)
            if source[index : index + 1] == "{":
                try:
                    value, _ = decoder.raw_decode(source, index)
                except ValueError:
                    value = None
                if isinstance(value, dict):
                    found.append(value)
            pos = source.find(needle, pos + 1)
        if found:
            break
    return found


def _int(value: object, default: int | None = None) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else default


def parse_wallet(html: str) -> Wallet | None:
    """会员页 (``/passes``) 内嵌的 ``wallet?downloads=1`` 数据 → 各板块每日上限与已用次数; 没有这块数据 (未登录 / 改版) 为 ``None``.

    站方的结构是 ``pools[]``, 每个池带 ``used``, 池里 ``boards[]`` 给板块 id / 名 / 每日上限.
    """
    for data in _embedded_objects(html, "wallet?downloads=1"):
        pools = data.get("pools")
        if not isinstance(pools, list):
            continue
        boards: dict[str, BoardQuota] = {}
        for pool_index, pool in enumerate(pools):
            if not isinstance(pool, dict):
                continue
            pool_id = str(pool.get("pool_id") or pool.get("id") or f"pool{pool_index}")
            used = _int(pool.get("used"), 0) or 0
            for board in pool.get("boards") or []:
                if not isinstance(board, dict) or not isinstance(board.get("board_id"), str):
                    continue
                boards[board["board_id"]] = BoardQuota(
                    name=str(board.get("board_name") or pool.get("name") or ""),
                    daily_limit=_int(board.get("daily_limit")),
                    used=used,
                    pool_id=pool_id,
                )
        until = data.get("valid_until")
        valid_until: datetime | None = None
        if isinstance(until, str):
            try:
                valid_until = datetime.fromisoformat(until)
            except ValueError:
                valid_until = None
        return Wallet(boards, valid_until, _int(data.get("today_downloads"), 0) or 0)
    return None


def member_header_logged_in(response: Any) -> bool:
    """``/api/member/header`` 的应答 (``{"status": 200, "body": {...}}``) 是否是已登录: 状态 200 且正文带会员 ``id``."""
    if not isinstance(response, dict) or response.get("status") != 200:
        return False
    body = response.get("body")
    return isinstance(body, dict) and bool(body.get("id"))


def member_header_logged_out(response: Any) -> bool:
    """会员接口明确说没登录: 状态 401, 或 200 但正文没有会员 ``id``. 状态 0 / 5xx / 读不到 JSON 不算 (是读不到, 不是没登录)."""
    if not isinstance(response, dict):
        return False
    status = response.get("status")
    if status == 401:
        return True
    if status != 200:
        return False
    body = response.get("body")
    return isinstance(body, dict) and not body.get("id")


def member_header_challenged(response: Any) -> bool:
    """会员接口的应答是被 Cloudflare 人机验证拦下的 (不是「没登录」)."""
    return isinstance(response, dict) and response.get("challenge") is True
