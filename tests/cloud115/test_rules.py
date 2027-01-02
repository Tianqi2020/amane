"""分类、番号与命名规则, 设置校验, 以及 115 应答的解析与错误分类 (纯函数, 不联网)."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from amane.aggregate import tunables
from amane.cloud115 import web_api
from amane.cloud115.api import (
    Cloud115ListApi,
    Cloud115LoginApp,
    Cloud115QrStatus,
    LoginLost,
    QrToken,
    Rejected,
    Session,
    Throttled,
    Unreachable,
)
from amane.cloud115.classify import (
    MAX_NAME_BYTES,
    Classifier,
    Cloud115Category,
    JunkHit,
    JunkRule,
    archived_name,
    derive,
    has_copy_suffix,
    looks_truncated,
    match_key,
    same_film,
)
from amane.cloud115.session_store import clear_session, load_session, save_session, session_path
from amane.cloud115.web_api import WebApi, check, parse_app_entry, parse_page, parse_recycled, parse_web_entry
from amane.config.manager import Cloud115Config, HotSettings
from amane.handlers.cloud115 import build_web_api
from amane.javlibrary_sync.codes import fold_key

from .fake import file_row

MB = 1024 * 1024
RULES = Classifier.from_config(Cloud115Config())


@pytest.mark.parametrize(
    ("name", "size", "is_dir", "expected"),
    [
        ("SSIS-001.MP4", 5 * MB, False, Cloud115Category.VIDEO),
        ("SSIS-001.iso", 5 * MB, False, Cloud115Category.VIDEO),
        ("SSIS-001.ass", 1, False, Cloud115Category.SUBTITLE),
        ("cover.JPG", 1, False, Cloud115Category.IMAGE),
        ("SSIS-001.torrent", 1, False, Cloud115Category.ATTACHMENT),
        ("SSIS-001.part2.rar", 1, False, Cloud115Category.ARCHIVE),
        ("SSIS-001.r00", 1, False, Cloud115Category.ARCHIVE),
        ("SSIS-001.7z.001", 1, False, Cloud115Category.ARCHIVE),
        # 弃置时打的元数据包与附加内容包不是影片.
        ("SSIS-001.data.rar", 1, False, Cloud115Category.OTHER),
        ("SSIS-001.internal.part1.rar", 1, False, Cloud115Category.OTHER),
        ("data.rar", 1, False, Cloud115Category.ARCHIVE),
        ("最新地址.url", 1, False, Cloud115Category.JUNK),
        ("安装包.APK", 1, False, Cloud115Category.JUNK),
        ("加群看更多.mp4", 10 * MB, False, Cloud115Category.JUNK),
        # 名字带关键词但超过大小上限: 当正片, 不当垃圾.
        ("加群看更多 完整版.mp4", 300 * MB, False, Cloud115Category.VIDEO),
        ("广告", 0, True, Cloud115Category.DIR),
        ("noext", 1, False, Cloud115Category.OTHER),
        ("", 0, False, Cloud115Category.OTHER),
    ],
)
def test_classify(name: str, size: int, is_dir: bool, expected: Cloud115Category) -> None:
    assert RULES.classify(name, size, is_dir=is_dir) is expected


def test_keyword_rule_off_and_fingerprint_follows_rules() -> None:
    off = Classifier.from_config(Cloud115Config(junk_keyword_max_mb=0))
    assert off.classify("加群.mp4", 1, is_dir=False) is Cloud115Category.VIDEO
    assert off.junk_hit("加群.mp4", 1) is None
    assert RULES.junk_hit("加群.mp4", 1) == JunkHit(JunkRule.KEYWORD, "加群")
    assert RULES.junk_hit("a.URL", 1) == JunkHit(JunkRule.EXTENSION, ".url")
    assert off.fingerprint != RULES.fingerprint
    assert Classifier.from_config(Cloud115Config()).fingerprint == RULES.fingerprint


@pytest.mark.parametrize(
    ("name", "folders", "is_dir", "number", "source", "cd"),
    [
        ("[色花堂]SSIS-001-C.mp4", [], False, "SSIS-001", "name", None),
        ("MIDE-500-cd2.mkv", ["杂"], False, "MIDE-500", "name", 2),
        ("1.mp4", ["下载", "abp-123 [中字]"], False, "ABP-123", "folder", None),
        ("2.mp4", ["SSIS-001", "第二部 ipx-777"], False, "IPX-777", "folder", None),
        ("最新地址.url", ["SSIS-001"], False, None, None, None),
        ("说明.txt", ["下载"], False, None, None, None),
        ("SSIS-001.HD", [], True, "SSIS-001", "name", None),
        ("我的视频", [], True, None, None, None),
    ],
)
def test_derive_recognizes_number_from_name_then_folders(
    name: str, folders: list[str], is_dir: bool, number: str | None, source: str | None, cd: int | None
) -> None:
    derived = derive(RULES, name, 10 * MB, is_dir=is_dir, folders=folders)
    assert (derived.number, derived.number_from, derived.cd) == (number, source, cd)


@pytest.mark.parametrize(
    ("name", "copy", "truncated"),
    [
        ("SSIS-001(1).mp4", True, False),
        ("SSIS-001 （12）.mp4", True, False),
        ("SSIS-001.mp4", False, False),
        ("SSIS-001 (2023).mp4", False, False),
        ("很长的名字...mp4", False, True),
        ("很长的名字..", False, True),
    ],
)
def test_copy_suffix_and_truncation(name: str, copy: bool, truncated: bool) -> None:
    assert (has_copy_suffix(name), looks_truncated(name)) == (copy, truncated)


@pytest.mark.parametrize(
    ("name", "folders", "number", "expected"),
    [
        ("[x]ssis-001_SP2.MP4", [], "SSIS-001", "[x]ssis-001_SP2.MP4"),
        ("1.mp4", ["abp-123"], "ABP-123", "ABP-123 1.mp4"),
        # 手动填的番号和名字里认出的不同.
        ("IPX-777.mp4", [], "ipx-778", "IPX-778 IPX-777.mp4"),
        # 名字里有, 只是程序没当番号认.
        ("abp123预告.rar", ["别的 XYZ-009"], "ABP-123", "abp123预告.rar"),
        (f"{'長' * 82}.mp4", ["ABP-123"], "ABP-123", f"{'長' * 82}.mp4"),
    ],
)
def test_archived_name_adds_only_a_missing_number(name: str, folders: list[str], number: str, expected: str) -> None:
    derived = derive(RULES, name, 10 * MB, is_dir=False, folders=folders)
    result = archived_name(file_row("1", f"/{name}", number=derived.number, number_from=derived.number_from), number)
    assert result == expected and len(result.encode()) <= MAX_NAME_BYTES


@pytest.mark.parametrize(
    ("left", "right", "same"),
    [
        ("ABC-123", "abc123", True),
        ("300MIUM-123", "MIUM-123", True),
        ("104ABCDE-818", "ABCDE-818", True),
        ("FC2-PPV-1234567", "FC2-1234567", True),
        ("200MIUM-123", "300MIUM-123", False),
        ("3DSVR-123", "DSVR-123", False),
        ("300MIUM-123", "MIUM-1234", False),
        ("300MIUM-123", "MIUM-0123", False),
        ("010115-001", "010115-002", False),
    ],
)
def test_same_film_ignores_a_series_code_on_one_side(left: str, right: str, same: bool) -> None:
    assert same_film(left, right) is same and same_film(right, left) is same


def test_match_key_agrees_with_javlibrary_sync() -> None:
    # 片库番号与 115 文件靠它对上.
    for number in ("SSIS-001", "ssis 001", "FC2-PPV-1234567", "ＡＢＰ-123"):
        assert match_key(number) == fold_key(number)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"exclude_paths": ["/"]}, "不能是根目录"),
        ({"include_paths": ["/a", " / "]}, "不能是根目录"),
        ({"archive_root": "原档", "exclude_paths": ["原档"]}, "不能同时设成跳过"),
        ({"archive_root": "a/b"}, "只写一个文件夹名"),
        ({"unsorted_folder": "系列"}, "不能重复"),
        ({"unverified_folder": "未分类"}, "不能重复"),
        ({"archive_groups": [{"folder": "未核实/甲"}]}, "不能放在"),
        ({"archive_groups": [{"folder": "甲"}, {"folder": "甲"}]}, "不能重复"),
        ({"archive_groups": [{"folder": "甲//乙"}]}, "只写一个文件夹名"),
        ({"archive_groups": [{"folder": ""}]}, "at least 1"),
        ({"archive_groups": [{"folder": "甲", "split_by": "series"}]}, "只能收有系列的片"),
        ({"archive_groups": [{"folder": "甲", "types": ["nope"]}]}, "censored"),
        ({"archive_groups": [{"folder": "甲", "formats": ["3d"]}]}, "2d"),
        ({"sources": [{"name": "甲"}, {"name": "甲", "label": "x"}]}, "来源名不能重复"),
        ({"sources": [{"name": "甲-乙", "label": ""}, {"name": "甲", "label": "乙"}]}, "文件夹名不能重复"),
        ({"sources": [{"name": "a/b"}]}, "只写一个文件夹名"),
        ({"sources": [{"name": "甲", "label": "a:b"}]}, "只写一个文件夹名"),
        ({"sources": [{"name": "AI破解-X"}]}, "破解模型"),
        ({"crack_models": [{"name": "l2dx"}, {"name": "L2DX"}]}, "破解模型名不能重复"),
        ({"folder_rules": [{"path": "/a"}, {"path": "a/"}]}, "定了来源的文件夹不能重复"),
        ({"folder_rules": [{"path": "/"}]}, "不能是根目录"),
        ({"archive_root": ".."}, "只写一个文件夹名"),
        ({"archive_root": ""}, "at least 1"),
        ({"request_gap_min_s": 5, "request_gap_max_s": 2}, "不能小于"),
        ({"page_size": 2000}, "less than or equal"),
        ({"login_app": "web"}, "tv"),
    ],
)
def test_config_rejects_bad_values(changes: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        Cloud115Config.model_validate(changes)


def test_config_normalizes_paths() -> None:
    cfg = Cloud115Config.model_validate(
        {
            "include_paths": ["云下载/", "/云下载"],
            "exclude_paths": ["我的接收/", " /a//b ", "\\c\\d", "", "/a/b"],
            "archive_root": " 原档 ",
        }
    )
    assert cfg.include_paths == ["/云下载"]
    assert cfg.exclude_paths == ["/我的接收", "/a/b", "/c/d"]
    assert cfg.archive_root == "原档"


@pytest.mark.parametrize(
    ("body", "status", "error"),
    [
        ({"state": True, "data": []}, 200, None),
        ({"data": []}, 200, None),
        ({}, 401, LoginLost),
        ({}, 405, Throttled),
        ({}, 429, Throttled),
        ({}, 502, Unreachable),
        ("<html>", 200, Unreachable),
        ({"state": False, "errno": 99, "error": "请重新登录"}, 200, LoginLost),
        ({"state": False, "errno": "990001"}, 200, LoginLost),
        ({"state": False, "errNo": 990009, "error": "删除尚未完成"}, 200, Throttled),
        ({"state": 0, "code": 20004, "msg": "目录已存在"}, 200, Rejected),
        ({"state": False}, 200, Rejected),
    ],
)
def test_check_classifies_responses(body: object, status: int, error: type[Exception] | None) -> None:
    if error is None:
        assert check(body, status=status) == body
        return
    with pytest.raises(error) as raised:
        check(body, status=status)
    assert "cookie" not in str(raised.value).casefold()


def test_parse_entries_and_pages() -> None:
    folder = parse_web_entry({"cid": "10", "pid": "0", "n": "下载", "tp": 1700000000})
    assert folder is not None and folder.is_dir and folder.created_at == datetime.fromtimestamp(1700000000, UTC)
    file = parse_web_entry(
        {"fid": "11", "cid": "10", "n": "a.mp4", "s": "123", "sha": "ab" * 20, "pc": "p", "play_long": 60, "vdi": 4}
    )
    assert file is not None and (file.size, file.sha1, file.duration_s, file.definition) == (123, "AB" * 20, 60, 4)
    assert parse_web_entry({"fid": "1"}) is None and parse_web_entry({"n": "x", "cid": "1"}) is None
    app_dir = parse_app_entry({"fid": "10", "pid": "0", "fn": "下载", "fc": "0"})
    app_file = parse_app_entry({"fid": "11", "pid": "10", "fn": "a.mp4", "fc": 1, "fs": 5, "sha1": "cd" * 20})
    assert app_dir is not None and app_dir.is_dir and app_dir.sha1 is None
    assert app_file is not None and not app_file.is_dir and app_file.sha1 == "CD" * 20
    assert parse_app_entry({"fid": "11"}) is None

    page = parse_page(
        {
            "data": [{"fid": "11", "cid": "10", "n": "a.mp4", "s": 1}, "junk"],
            "count": 3,
            "path": [{"cid": "0"}, {"cid": "10"}],
        },
        "10",
        Cloud115ListApi.WEB,
    )
    assert [e.id for e in page.entries] == ["11"] and page.total == 3
    # 115 把不存在的目录当根目录列出: 目录链或条目上级对不上就当不存在.
    with pytest.raises(Rejected):
        parse_page({"data": [], "count": 0, "path": [{"cid": "0"}]}, "10", Cloud115ListApi.WEB)
    with pytest.raises(Rejected):
        parse_page({"data": [{"cid": "12", "pid": "0", "n": "x"}], "count": 1}, "10", Cloud115ListApi.WEB)
    with pytest.raises(Unreachable):
        parse_page({"data": "x"}, "10", Cloud115ListApi.WEB)
    app_page = parse_page(
        {"data": {"list": [{"fid": "5", "pid": "0", "fn": "d", "fc": "0"}], "count": 1}}, "0", Cloud115ListApi.APP
    )
    assert app_page.total == 1 and app_page.entries[0].is_dir

    assert parse_recycled({"id": "r1", "file_id": "11", "file_name": "a.mp4", "file_size": "9"}) == parse_recycled(
        {"rid": "r1", "fid": "11", "n": "a.mp4", "s": 9}
    )
    assert parse_recycled({"id": "r1"}) is None


@pytest.mark.asyncio(loop_scope="function")
async def test_web_api_paces_requests_and_sends_cookie(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[str, str, dict[str, Any]]] = []
    waits: list[float] = []

    async def fake_request(http: object, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        sent.append((method, url, kwargs))
        if url.endswith("/files"):
            return {"data": [{"fid": "1", "cid": "0", "n": "a.mp4"}], "count": 1}
        if url.endswith("/files/add"):
            return {"state": True, "cid": "77"}
        return {"state": True}

    async def fake_sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(web_api, "request_json", fake_request)
    session = Session(
        cookies={"UID": "1_A1_x", "CID": "c"},
        user_id="1",
        user_name=None,
        app=Cloud115LoginApp.TV,
        logged_in_at=datetime.now(UTC),
    )
    api = WebApi(session, gap=(3.0, 3.0), sleep=fake_sleep)
    try:
        assert (await api.list_page("0", 0, 10)).entries[0].name == "a.mp4"
        assert await api.mkdir("0", "原档") == "77"
        await api.move("1", "77")
        await api.rename("1", "SSIS-001.mp4")
        await api.delete("1")
    finally:
        await api.close()
    assert len(waits) == 4 and all(0 < wait <= 3.0 for wait in waits)
    assert all(kwargs["headers"] == {"cookie": "UID=1_A1_x; CID=c"} for _, _, kwargs in sent)
    assert sent[2][2]["data"] == {"fid[0]": "1", "pid": "77"}
    assert sent[3][2]["data"] == {"files_new_name[1]": "SSIS-001.mp4"}


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("write", "failures", "retry_waits", "sent", "waits", "ok"),
    [
        (False, 2, (5.0, 15.0), 3, [5.0, 15.0], True),
        (False, 3, (5.0, 15.0), 3, [5.0, 15.0], False),
        (False, 1, (), 1, [], False),
        (True, 1, (5.0, 15.0), 1, [], False),
    ],
    ids=["read-recovers", "read-gives-up", "read-without-retry", "write-never-resent"],
)
async def test_web_api_resends_only_reads(
    monkeypatch: pytest.MonkeyPatch,
    write: bool,
    failures: int,
    retry_waits: tuple[float, ...],
    sent: int,
    waits: list[float],
    ok: bool,
) -> None:
    calls: list[str] = []
    slept: list[float] = []

    async def fake_request(http: object, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        calls.append(method)
        if len(calls) <= failures:
            raise Unreachable("连不上 115: Timeout")
        return {"state": True, "data": [], "count": 0}

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr(web_api, "request_json", fake_request)
    session = Session(
        cookies={"UID": "1_A1_x"},
        user_id="1",
        user_name=None,
        app=Cloud115LoginApp.TV,
        logged_in_at=datetime.now(UTC),
    )
    api = WebApi(session, gap=(0.0, 0.0), sleep=fake_sleep, retry_waits=retry_waits)
    call = api.delete("1") if write else api.list_page("0", 0, 10)
    try:
        if ok:
            await call
        else:
            with pytest.raises(Unreachable, match="Timeout"):
                await call
    finally:
        await api.close()
    assert (len(calls), slept) == (sent, waits)


@pytest.mark.asyncio(loop_scope="function")
async def test_web_api_retry_waits_follow_the_settings(monkeypatch: pytest.MonkeyPatch) -> None:  # (fork, Q576)
    async def fake_request(http: object, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        raise Unreachable("连不上 115: Timeout")

    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr(web_api, "request_json", fake_request)
    session = Session(
        cookies={"UID": "1_A1_x"},
        user_id="1",
        user_name=None,
        app=Cloud115LoginApp.TV,
        logged_in_at=datetime.now(UTC),
    )
    hot = HotSettings()
    hot.cloud115.read_retry_waits = "1,2,3"
    tunables.bind(lambda: hot)
    api = WebApi(session, gap=(0.0, 0.0), sleep=fake_sleep, retry_waits=web_api.RETRY_WAITS)
    try:
        with pytest.raises(Unreachable):
            await api.list_page("0", 0, 10)
    finally:
        tunables.bind(None)
        await api.close()
    assert slept == [1.0, 2.0, 3.0]


@pytest.mark.asyncio(loop_scope="function")
async def test_qr_flow_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    replies: dict[str, dict[str, Any]] = {
        "token/": {"data": {"uid": "u1", "time": 1700000000, "sign": "s", "qrcode": "https://115.com/scan/dg-u1"}},
        "status/": {"data": {"status": 2}},
        "login/qrcode/": {"data": {"cookie": {"UID": "9_T1_x", "CID": "c", "SEID": "s", "KID": "k"}, "user_name": "u"}},
    }

    async def fake_request(http: object, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        return next(reply for suffix, reply in replies.items() if url.endswith(suffix))

    monkeypatch.setattr(web_api, "request_json", fake_request)
    http = web_api.new_http()
    try:
        token = await web_api.qr_token(http)
        assert token == QrToken(uid="u1", time=1700000000, sign="s", content="https://115.com/scan/dg-u1")
        assert await web_api.qr_status(http, token) is Cloud115QrStatus.CONFIRMED
        session = await web_api.qr_login(http, "u1", Cloud115LoginApp.TV)
        assert (session.user_id, session.user_name, session.app) == ("9", "u", Cloud115LoginApp.TV)
        replies["login/qrcode/"] = {"data": {"cookie": {"CID": "c"}}}
        with pytest.raises(Unreachable, match="UID"):
            await web_api.qr_login(http, "u1", Cloud115LoginApp.TV)
        replies["token/"] = {"data": {"uid": "u1"}}
        with pytest.raises(Unreachable, match="缺少字段"):
            await web_api.qr_token(http)
        replies["status/"] = {"data": {"status": 7}}
        assert await web_api.qr_status(http, token) is Cloud115QrStatus.WAITING
    finally:
        await http.close()


def test_session_file_roundtrip_and_tolerates_damage(tmp_path: Path) -> None:
    assert load_session(tmp_path) is None and clear_session(tmp_path) is False
    session = Session(
        cookies={"UID": "1_T1_x", "CID": "c"},
        user_id="1",
        user_name="u",
        app=Cloud115LoginApp.TV,
        logged_in_at=datetime.now(UTC),
    )
    save_session(tmp_path, session)
    assert load_session(tmp_path) == session
    if os.name == "posix":
        assert session_path(tmp_path).stat().st_mode & 0o077 == 0
    for broken in ("not json", '{"cookies": {}}', '{"cookies": {"UID": "x"}, "user_id": "1", "app": "web"}'):
        session_path(tmp_path).write_text(broken, encoding="utf-8")
        assert load_session(tmp_path) is None
    assert clear_session(tmp_path) is True and not session_path(tmp_path).exists()


@pytest.mark.parametrize(
    ("changes", "url", "gap", "proxy"),
    [
        ({}, "https://webapi.115.com/files", (2.0, 5.0), None),
        (
            {"list_api": "app", "request_gap_min_s": 7, "request_gap_max_s": 9, "proxy": "http://127.0.0.1:1"},
            "https://proapi.115.com/android/2.0/ufile/files",
            (7.0, 9.0),
            "http://127.0.0.1:1",
        ),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_build_web_api_follows_settings(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    changes: dict[str, Any],
    url: str,
    gap: tuple[float, float],
    proxy: str | None,
) -> None:
    proxies: list[str | None] = []
    urls: list[str] = []

    class RecordingSession:
        def __init__(self, *, proxy: str | None = None) -> None:
            proxies.append(proxy)

        async def close(self) -> None:
            return None

    async def fake_request(http: object, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        urls.append(url)
        return {"data": [], "count": 0}

    monkeypatch.setattr(web_api, "AsyncSession", RecordingSession)
    monkeypatch.setattr(web_api, "request_json", fake_request)
    session = Session(
        cookies={"UID": "1"}, user_id="1", user_name=None, app=Cloud115LoginApp.TV, logged_in_at=datetime.now(UTC)
    )
    api = build_web_api(session, Cloud115Config.model_validate(changes), tmp_path)
    assert isinstance(api, WebApi)
    waits: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        waits.append(seconds)

    api._sleep = fake_sleep
    for _ in range(3):
        await api.list_page("0", 0, 10)
    await api.close()
    assert proxies == [proxy] and urls == [url] * 3
    assert len(waits) == 2 and all(gap[0] - 0.5 <= wait <= gap[1] for wait in waits)


@pytest.mark.parametrize(
    ("changes", "name", "expected"),
    [
        ({}, "a.mkv", Cloud115Category.VIDEO),
        ({"video_extensions": ["mp4"]}, "a.mkv", Cloud115Category.OTHER),
        ({"video_extensions": ["MKV", ".webm"]}, "a.webm", Cloud115Category.VIDEO),
        ({}, "a.sup", Cloud115Category.SUBTITLE),
        ({"subtitle_extensions": [".srt"]}, "a.sup", Cloud115Category.OTHER),
        ({"junk_extensions": []}, "a.url", Cloud115Category.OTHER),
        ({"junk_extensions": ["mp4"]}, "a.mp4", Cloud115Category.JUNK),
        ({"junk_keywords": ["预告"]}, "预告.mp4", Cloud115Category.JUNK),
        ({"junk_keywords": ["预告"]}, "加群.mp4", Cloud115Category.VIDEO),
        ({"junk_keyword_max_mb": 1}, "加群.mp4", Cloud115Category.VIDEO),
    ],
)
def test_extension_and_keyword_settings(changes: dict[str, Any], name: str, expected: Cloud115Category) -> None:
    rules = Classifier.from_config(Cloud115Config.model_validate(changes))
    assert rules.classify(name, 5 * MB, is_dir=False) is expected
