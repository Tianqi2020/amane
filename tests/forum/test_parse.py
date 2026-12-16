"""论坛页面解析: 夹具是手写的最小页面 (只复刻真实页面的结构, 不含任何账号信息)."""

from __future__ import annotations

import pytest

from amane.forum.parse import (
    Attachment,
    has_login_required_marker,
    has_logout_marker,
    is_challenge_title,
    member_header_challenged,
    member_header_logged_in,
    parse_resource_page,
    parse_search_results,
    parse_size,
    parse_wallet,
    search_results_ready,
)

SEARCH = """
<div class="search-results" aria-busy="false">
  <article class="thread-row">
    <a class="thread-board" href="/boards/b-hd">高清有碼</a>
    <a class="resource-title" href="/resources/r100">[SSIS-961] 某標題 繁體</a>
  </article>
  <article class="thread-row">
    <a class="thread-board" href="/boards/b-sub">外掛字幕</a>
    <a class="resource-title" href="/resources/r200?x=1">SSIS-961 字幕</a>
  </article>
  <article class="thread-row">
    <a class="resource-title" href="/resources/r100">重複的帖子</a>
  </article>
  <article class="thread-row"><a class="resource-title" href="/elsewhere/1">不是帖子</a></article>
</div>
"""

RESOURCE = """
<nav><ol>
  <li class="breadcrumb-item"><a href="/">首頁</a></li>
  <li class="breadcrumb-item"><a href="/boards/b-hd">高清有碼</a></li>
</ol></nav>
<section id="thread-attachments">
  <article class="attachment" data-slot-id="slot_1">
    <span class="file-name" title="ssis00961.zip">ssis00961.zip</span>
    <div class="file-meta"><span>1.9 KB</span></div>
    <div class="file-get"><button>下載</button></div>
  </article>
  <article class="attachment" data-slot-id="slot_2">
    <span class="file-name">second.txt</span>
  </article>
  <article class="attachment"><span class="file-name">無 slot</span></article>
</section>
<div class="attach-quota">本版今日剩餘 <b>47</b> 次</div>
"""

WALLET = (
    '<script>self.__next_f.push([1,"{\\"wallet?downloads=1\\":{\\"valid_until\\":\\"2026-12-14T00:00:00+08:00\\",'
    '\\"today_downloads\\":3,\\"pools\\":[{\\"name\\":\\"高清\\",\\"used\\":8,\\"boards\\":'
    '[{\\"board_id\\":\\"b-hd\\",\\"board_name\\":\\"高清有碼\\",\\"daily_limit\\":55},'
    '{\\"board_id\\":\\"b-x\\",\\"daily_limit\\":null}]}]}}"])</script>'
)


def test_search_results_parsed_in_order_and_deduplicated() -> None:
    hits = parse_search_results(SEARCH)
    assert [(h.resource_id, h.board_id, h.board_name) for h in hits] == [
        ("r100", "b-hd", "高清有碼"),
        ("r200", "b-sub", "外掛字幕"),
    ]
    assert hits[0].title == "[SSIS-961] 某標題 繁體"


def test_search_results_empty_and_garbage() -> None:
    assert parse_search_results("") == []
    assert parse_search_results("<html><body>nothing</body></html>") == []


@pytest.mark.parametrize(
    ("html", "ready"),
    [
        ('<div class="search-results" aria-busy="false"></div>', True),
        ('<div class="search-results" aria-busy="true"></div>', False),
        ('<div class="search-results"></div>', False),
        ("<div></div>", False),
    ],
)
def test_search_results_ready(html: str, ready: bool) -> None:
    assert search_results_ready(html) is ready


def test_resource_page_board_attachments_and_quota() -> None:
    page = parse_resource_page(RESOURCE)
    assert (page.board_id, page.board_name, page.remaining) == ("b-hd", "高清有碼", 47)
    assert page.attachments[0] == Attachment("slot_1", "ssis00961.zip", "1.9 KB")
    assert page.attachments[0].size_bytes == 1945
    assert [a.slot_id for a in page.attachments] == ["slot_1", "slot_2"]
    assert page.attachments[1].size_bytes is None


def test_resource_page_without_attachments_or_quota() -> None:
    page = parse_resource_page("<html></html>")
    assert (page.board_id, page.attachments, page.remaining) == (None, (), None)


def test_wallet_boards_and_reset_time() -> None:
    wallet = parse_wallet(WALLET)
    assert wallet is not None
    assert wallet.boards["b-hd"].daily_limit == 55 and wallet.boards["b-hd"].used == 8
    assert wallet.boards["b-hd"].name == "高清有碼"
    assert wallet.boards["b-x"].daily_limit is None and wallet.boards["b-x"].name == "高清"
    assert wallet.valid_until is not None and wallet.valid_until.utcoffset() is not None
    assert wallet.today_downloads == 3


@pytest.mark.parametrize("html", ["", "<html>請先登入</html>", '{"wallet?downloads=1":{"pools":"x"}}'])
def test_wallet_missing_or_malformed(html: str) -> None:
    assert parse_wallet(html) is None


@pytest.mark.parametrize(
    ("text", "size"),
    [
        ("1.9 KB", 1945),
        ("2 MB", 2 * 1024**2),
        (" 10 b ", 10),
        ("", None),
        (None, None),
        ("大約 2KB", None),
        ("1.5 XB", None),
    ],
)
def test_parse_size(text: str | None, size: int | None) -> None:
    assert parse_size(text) == size


@pytest.mark.parametrize(
    ("title", "expected"),
    [("Just a moment...", True), ("安全驗證", True), ("請稍候…", True), ("SSIS-961 - 論壇", False), ("", False)],
)
def test_challenge_title(title: str, expected: bool) -> None:
    assert is_challenge_title(title) is expected


def test_login_required_marker() -> None:
    assert has_login_required_marker("<p>請先登入後查看</p>")
    assert has_login_required_marker("<p>请先登录</p>")
    assert not has_login_required_marker("<p>你好</p>")


def test_logout_marker_ignores_scripts_and_styles() -> None:
    assert has_logout_marker("<nav><a>登出</a></nav>")
    assert has_logout_marker("<a>Logout</a>")
    assert not has_logout_marker("<script>var t = '登出';</script><style>.logout{}</style><a>登入</a>")


@pytest.mark.parametrize(
    ("response", "logged_in"),
    [
        ({"status": 200, "body": {"id": "u1"}}, True),
        ({"status": 200, "body": {"id": ""}}, False),
        ({"status": 200, "body": {}}, False),
        ({"status": 401, "body": {"id": "u1"}}, False),
        ({"status": 200, "body": None}, False),
        ({"status": 200}, False),
        (None, False),
        ("x", False),
    ],
)
def test_member_header_logged_in(response: object, logged_in: bool) -> None:
    assert member_header_logged_in(response) is logged_in


def test_member_header_challenged() -> None:
    assert member_header_challenged({"status": 403, "challenge": True, "body": None})
    assert not member_header_challenged({"status": 200, "challenge": False})
    assert not member_header_challenged(None)


def _attachment_html(inner: str, *, remaining: bool = True) -> str:
    quota = '<div class="attach-quota"><span>本版今日剩餘</span><b>55 次</b></div>' if remaining else ""
    return f'<section id="thread-attachments">{quota}<article class="attachment" data-slot-id="s1">{inner}</article></section>'


def test_quota_free_needs_marker_and_remaining_text() -> None:
    free = '<span class="file-name">a.zip</span><button>按次數下載</button><strong>額度免費</strong><s>4 點</s>'
    assert parse_resource_page(_attachment_html(free)).attachments[0].quota_free is True
    assert parse_resource_page(_attachment_html(free, remaining=False)).attachments[0].quota_free is False
    assert (
        parse_resource_page(_attachment_html("<span>a.zip</span><button>下載</button>")).attachments[0].quota_free
        is False
    )


def test_paid_attachment_is_not_quota_free_even_with_remaining_text() -> None:
    paid = '<span class="file-name">a.txt</span><span>原價 <s>8</s></span><button>4 點下載</button>'
    assert parse_resource_page(_attachment_html(paid)).attachments[0].quota_free is False
    mixed = paid + "額度免費"
    assert parse_resource_page(_attachment_html(mixed)).attachments[0].quota_free is False
