"""论坛页面解析: 夹具是手写的最小页面 (只复刻真实页面的结构, 不含任何账号信息)."""

from __future__ import annotations

import pytest

from amane.forum.parse import (
    Attachment,
    button_verdict,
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
  <div class="attach-quota">本版今日剩餘 <b>47</b> 次</div>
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


def _attachment_html(
    inner: str, quota: str = '<div class="attach-quota"><span>本版今日剩餘</span><b>55 次</b></div>'
) -> str:
    return f'<section id="thread-attachments">{quota}<article class="attachment" data-slot-id="s1">{inner}</article></section>'


def _verdict(inner: str) -> tuple[bool, bool]:
    attachment = parse_resource_page(_attachment_html(inner)).attachments[0]
    return attachment.quota_free, attachment.paid_evidence


TIERS_FREE = '<div class="price-tiers"><strong>額度免費</strong><s>4 點</s></div>'


def test_quota_free_needs_the_clicked_button_to_say_so() -> None:
    free = f'<span class="file-name">a.zip</span><div class="file-get"><button>按次數下載</button></div>{TIERS_FREE}'
    assert _verdict(free) == (True, False)
    assert _verdict(free.replace("按次數下載", "按次数下载")) == (True, False)
    # 价目表写着额度免费, 但要点的按钮是别的: 不免费
    for button in ("下載 4 點", "購買下載（4 點）", "使用點數下載", "4 點數下載", "4 积分下载", "4 點下載"):
        inner = f'<div class="file-get"><button>{button}</button></div>{TIERS_FREE}'
        assert _verdict(inner)[0] is False, button
        assert _verdict(inner)[1] is True, button


def test_button_count_must_be_exactly_one() -> None:
    two = f'<div class="file-get"><button>按次數下載</button><button>按次數下載</button></div>{TIERS_FREE}'
    none = f'<div class="file-get"></div>{TIERS_FREE}'
    assert _verdict(two) == (False, False)
    assert _verdict(none) == (False, False)


def test_paid_evidence_in_file_meta_or_text_blocks_free() -> None:
    meta = '<div class="file-meta"><span>262 B</span><span>原價 <s>8</s></span></div><div class="file-get"><button>按次數下載</button></div>'
    assert _verdict(meta) == (False, False)  # 证据不在按钮上: 不免费, 但也不算明确付费 (判断不了)
    text = '<div class="file-get"><button>按次數下載</button></div><p>4 點下載</p>'
    assert _verdict(text) == (False, False)


@pytest.mark.parametrize(
    "button",
    [
        "按次數下載（需 4 點）",
        "按次數下載 4點",
        "按次數下載 / 4 點",
        "按次數下載 扣點數",
        "按次數下載(扣1次)",
        "按次数下载 4点",
        "升級會員後按次數下載",
    ],
)
def test_quota_wording_with_any_paid_signal_is_unknown_not_free_and_not_paid(button: str) -> None:
    inner = f'<div class="file-get"><button>{button}</button></div>{TIERS_FREE}'
    attachment = parse_resource_page(_attachment_html(inner)).attachments[0]
    assert (attachment.quota_free, attachment.paid_evidence, attachment.no_permission) == (False, False, False)


def test_lone_kou_character_is_not_paid_evidence_but_kou_dian_is() -> None:
    assert button_verdict("扣") == "unknown"
    assert button_verdict("扣點下載") == "paid"
    assert button_verdict("扣点下载") == "paid"
    assert button_verdict("4 點下載") == "paid"
    assert button_verdict("按次數下載") == "free"


@pytest.mark.parametrize("button", ["無下載資格", "无下载资格", "升級", "升级会员"])
def test_no_permission_buttons_without_quota_wording(button: str) -> None:
    inner = f'<div class="file-get"><button>{button}</button></div>{TIERS_FREE}'
    attachment = parse_resource_page(_attachment_html(inner)).attachments[0]
    assert (attachment.quota_free, attachment.paid_evidence, attachment.no_permission) == (False, False, True)


@pytest.mark.parametrize(
    ("quota", "remaining"),
    [
        ("每日 60 次，本版今日剩餘 0 次", 0),
        ("12/16 本版今日剩餘 0 次", 0),
        ("已用 3 次", None),
        ("每日 60 次", None),
        ("本版今日剩餘 7 次", 7),
        ("本版今日剩余：23 次", 23),
    ],
)
def test_remaining_only_reads_the_board_remaining_phrase(quota: str, remaining: int | None) -> None:
    html = _attachment_html("<span>x</span>", quota=f'<div class="attach-quota">{quota}</div>')
    assert parse_resource_page(html).remaining == remaining


def test_remaining_comes_from_the_attachment_section_only() -> None:
    outside = '<div class="attach-quota"><b>9 次</b></div>' + _attachment_html("<span>x</span>", quota="")
    assert parse_resource_page(outside).remaining is None
    assert parse_resource_page(_attachment_html("<span>x</span>")).remaining == 55
    zero = _attachment_html("<span>x</span>", quota='<div class="attach-quota">本版今日剩餘 0 次</div>')
    assert parse_resource_page(zero).remaining == 0
    nothing = _attachment_html("<span>x</span>", quota='<div class="attach-quota">本版今日剩餘</div>')
    assert parse_resource_page(nothing).remaining is None


def test_attachments_outside_the_section_are_ignored() -> None:
    html = '<article class="attachment" data-slot-id="evil"></article>' + _attachment_html("<span>x</span>")
    assert [a.slot_id for a in parse_resource_page(html).attachments] == ["s1"]


@pytest.mark.parametrize(
    ("title", "url", "html", "expected"),
    [
        ("論壇", "https://x/passes", None, False),
        ("論壇", "https://x/passes?__cf_chl_rt_tk=a", None, True),
        ("しばらくお待ちください…", "https://x/passes", None, True),
        ("Attention Required! | Cloudflare", "https://x/passes", None, True),
        (
            "論壇",
            "https://x/passes",
            "<script src='/cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1'></script>",
            True,
        ),
        ("論壇", "https://x/passes", "<div id='cf-chl-widget'></div>", True),
        ("論壇", "https://x/passes", "<script src='/cdn-cgi/challenge-platform/scripts/jsd/main.js'></script>", False),
        (
            "論壇",
            "https://x/passes",
            "<div id='cf-chl-widget'></div>" + "x" * 60_000,
            False,
        ),  # 长页面带 Turnstile 小组件
    ],
)
def test_is_challenge_page(title: str, url: str, html: str | None, expected: bool) -> None:
    from amane.forum.parse import is_challenge_page

    assert is_challenge_page(title, url, html) is expected


def test_detect_search_cooldown_rules() -> None:
    from amane.forum.parse import detect_search_cooldown

    found = detect_search_cooldown("<p>搜尋太頻繁，請稍後再試，還需等待 45 秒</p>")
    assert found is not None
    assert (found.seconds, found.rule) == (45, "text_seconds")
    minutes = detect_search_cooldown("<p>搜索冷卻中，請等待 2 分鐘</p>")
    assert minutes is not None
    assert minutes.seconds == 120
    assert detect_search_cooldown("<p>搜尋結果</p><p>發佈於 3 秒前</p>") is None
    assert detect_search_cooldown('<div class="search-results" aria-busy="false"></div>') is None
    limited = detect_search_cooldown("", status=429, retry_after="30")
    assert limited is not None
    assert (limited.seconds, limited.rule) == (30, "http_429")
    no_header = detect_search_cooldown("", status=429)
    assert no_header is not None
    assert no_header.seconds is None
