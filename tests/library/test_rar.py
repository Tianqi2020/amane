"""rar 封装: 列表解析、命令行约束 (密码不外泄、不删源、取消与超时) 与真 rar 的往返."""

from __future__ import annotations

import hashlib
import hmac
import shutil
import threading
import time
from pathlib import Path

import pytest

from amane.library.rar import (
    RarCancelled,
    RarEntry,
    RarError,
    RarTool,
    locate_rar,
    parse_listing,
    password_fingerprint,
    password_matches_fingerprint,
)

_EN_LISTING = """
Archive: out\\x.rar
Details: RAR 5

          Name: ABC-123.mp4
          Type: File
          Size: 3000000
   Packed size: 3000000
         Ratio: 100%

          Name: ABC-123.zh.srt
          Type: File
          Size: 4
   Packed size: 16
"""
_ZH_LISTING = """
压缩文件: out\\x.rar
详细信息: RAR 5, 恢复记录, 已加密的标头

          名称: 弃置テスト.mp4
          类型: 文件
          大小: 3000
      打包大小: 3000
"""
_SERVICE_LISTING = """
Archive: b.rar
Details: RAR 5, recovery record, encrypted headers

        Name: RR
        Type: File
        Size: 3
 Packed size: 16

        Name: QO
        Type: Service
        Size: 128
 Packed size: 128

        Name: RR
        Type: Service
        Size: 302
 Packed size: 302
       Ratio: 100%
         RR%: 3%
"""


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (_EN_LISTING, [RarEntry("ABC-123.mp4", 3000000), RarEntry("ABC-123.zh.srt", 4)]),
        (_ZH_LISTING, [RarEntry("弃置テスト.mp4", 3000)]),
        (
            "\nArchive: a.rar\nDetails: RAR 5\n\n  Name: a: b.mp4\n  Type: File\n  Size: 7\n  Packed: 7\n",
            [RarEntry("a: b.mp4", 7)],
        ),
        (_SERVICE_LISTING, [RarEntry("RR", 3)]),
        (
            "\nArchive: a.rar\nDetails: RAR 5\n\n  Name: 图\\a.jpg\n  Type: File\n  Size: 7\n  Packed: 7\n",
            [RarEntry("图/a.jpg", 7)],
        ),
    ],
    ids=["english", "chinese-labels", "colon-in-name", "service-records", "windows-folder"],
)
def test_parse_listing(text: str, expected: list[RarEntry]) -> None:
    assert parse_listing(text) == expected


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("", "没有条目"),
        ("this is not a listing\n", "没有条目"),
        ("\nArchive: a.rar\nDetails: RAR 5\n", "没有条目"),
        ("\nArchive: a.rar\nDetails: RAR 5\n\n  Name: a.mp4\n  Type: File\n", "只有 2 行"),
        ("\nArchive: a.rar\nDetails: RAR 5\n\n  Name: a.mp4\n  Type: File\n  Size: many\n  Packed: 1\n", "格式不符"),
        ("\nArchive: a.rar\nDetails: RAR 5\n\n  Name: \n  Type: File\n  Size: 1\n  Packed: 1\n", "格式不符"),
    ],
    ids=["empty", "garbage", "header-only", "short-block", "size-not-integer", "empty-name"],
)
def test_parse_listing_rejects_what_it_cannot_read(text: str, message: str) -> None:
    with pytest.raises(RarError, match=message):
        parse_listing(text)


def _sources(tmp_path: Path) -> tuple[Path, Path]:
    video = tmp_path / "ABC-123.mp4"
    subtitle = tmp_path / "ABC-123.srt"
    video.write_bytes(b"v" * 100)
    subtitle.write_bytes(b"s" * 7)
    return video, subtitle


def test_round_trip_with_password_and_labels(tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch) -> None:
    video, subtitle = _sources(tmp_path)
    monkeypatch.setenv("FAKE_RAR_LABELS", "zh")
    tool = RarTool(fake_rar, password="pw1", recovery_percent=3)
    archive = tmp_path / "out.rar"
    cancel = threading.Event()

    tool.pack(archive, [video, subtitle], cancel=cancel, timeout=60)
    tool.test(archive, cancel=cancel, timeout=60)
    entries = tool.list_entries(archive, cancel=cancel, timeout=60)
    target = tmp_path / "x"
    target.mkdir()
    tool.extract(archive, target, cancel=cancel, timeout=60)

    assert entries == [RarEntry("ABC-123.mp4", 100), RarEntry("ABC-123.srt", 7)]
    assert (target / "ABC-123.mp4").read_bytes() == video.read_bytes()
    assert video.exists() and subtitle.exists()  # 打包不动源文件


def test_command_line_shape(tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch) -> None:
    log = tmp_path / "calls.jsonl"
    monkeypatch.setenv("FAKE_RAR_LOG", str(log))
    video, _ = _sources(tmp_path)
    cancel = threading.Event()
    secret = RarTool(fake_rar, password="pw1", recovery_percent=3)
    plain = RarTool(fake_rar, password="", recovery_percent=0)

    secret.pack(tmp_path / "a.rar", [video], cancel=cancel, timeout=60)
    secret.test(tmp_path / "a.rar", cancel=cancel, timeout=60)
    plain.pack(tmp_path / "b.rar", [video], cancel=cancel, timeout=60)
    plain.test(tmp_path / "b.rar", cancel=cancel, timeout=60)

    calls = [__import__("json").loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    pack_secret, test_secret, pack_plain, test_plain = calls
    assert pack_secret[0] == "a" and {"-m0", "-ep1", "-idq", "-rr3%", "-hppw1"} <= set(pack_secret)
    assert not any(switch.startswith("-df") for call in calls for switch in call)  # 绝不让 rar 删源文件
    assert "-ppw1" in test_secret and "-p-" in test_plain  # 没密码时显式 -p-, 不会卡在密码提示上
    assert not any(switch.startswith(("-rr", "-hp")) for switch in pack_plain)
    assert pack_plain.index("--") < pack_plain.index(str(video))  # 文件名在 -- 之后, 不会被当成开关


@pytest.mark.parametrize(
    ("mode", "call", "message"),
    [
        ("pack_fails", "pack", "退出码 5"),
        ("test_fails", "test", "退出码 3"),
        ("list_garbage", "list", "没有条目"),
    ],
)
def test_failures_raise_without_leaking_password(
    tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch, mode: str, call: str, message: str
) -> None:
    video, _ = _sources(tmp_path)
    cancel = threading.Event()
    tool = RarTool(fake_rar, password="s3cret", recovery_percent=3)
    archive = tmp_path / "a.rar"
    tool.pack(archive, [video], cancel=cancel, timeout=60) if call != "pack" else None
    monkeypatch.setenv("FAKE_RAR_MODE", mode)
    operations = {
        "pack": lambda: tool.pack(tmp_path / "new.rar", [video], cancel=cancel, timeout=60),
        "test": lambda: tool.test(archive, cancel=cancel, timeout=60),
        "list": lambda: tool.list_entries(archive, cancel=cancel, timeout=60),
    }

    with pytest.raises(RarError, match=message) as caught:
        operations[call]()

    assert "s3cret" not in str(caught.value)


def test_pack_error_message_masks_password_echoed_by_rar(
    tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    video, _ = _sources(tmp_path)
    monkeypatch.setenv("FAKE_RAR_MODE", "pack_fails")

    with pytest.raises(RarError) as caught:
        RarTool(fake_rar, password="s3cret").pack(tmp_path / "a.rar", [video], cancel=threading.Event(), timeout=60)

    assert "-hp***" in str(caught.value)
    assert "s3cret" not in str(caught.value)


def test_pack_refuses_existing_archive(tmp_path: Path, fake_rar: str) -> None:
    video, _ = _sources(tmp_path)
    archive = tmp_path / "a.rar"
    archive.write_bytes(b"precious")

    with pytest.raises(RarError, match="已存在"):
        RarTool(fake_rar).pack(archive, [video], cancel=threading.Event(), timeout=60)

    assert archive.read_bytes() == b"precious"


def test_wrong_password_fails_test(tmp_path: Path, fake_rar: str) -> None:
    video, _ = _sources(tmp_path)
    archive = tmp_path / "a.rar"
    cancel = threading.Event()
    RarTool(fake_rar, password="right").pack(archive, [video], cancel=cancel, timeout=60)

    with pytest.raises(RarError, match="退出码 11"):
        RarTool(fake_rar, password="wrong").test(archive, cancel=cancel, timeout=60)


def test_cancel_kills_running_rar(tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch) -> None:
    video, _ = _sources(tmp_path)
    monkeypatch.setenv("FAKE_RAR_MODE", "slow")
    cancel = threading.Event()
    threading.Timer(1.0, cancel.set).start()
    started = time.monotonic()

    with pytest.raises(RarCancelled):
        RarTool(fake_rar).pack(tmp_path / "a.rar", [video], cancel=cancel, timeout=300)

    assert time.monotonic() - started < 30


def test_timeout_kills_rar(tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch) -> None:
    video, _ = _sources(tmp_path)
    monkeypatch.setenv("FAKE_RAR_MODE", "slow")

    with pytest.raises(RarError, match="未结束"):
        RarTool(fake_rar).pack(tmp_path / "a.rar", [video], cancel=threading.Event(), timeout=1)


def test_missing_executable(tmp_path: Path) -> None:
    with pytest.raises(RarError, match="无法启动"):
        RarTool(str(tmp_path / "no-such-rar")).test(tmp_path / "a.rar", cancel=threading.Event(), timeout=5)


def test_locate_rar(tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", str(Path(fake_rar).parent))
    folder = tmp_path / "somewhere"
    folder.mkdir()

    assert locate_rar(fake_rar) == fake_rar
    assert locate_rar("rar") == shutil.which("rar")
    for bad, message in [
        ("", "尚未设置"),
        ("   ", "尚未设置"),
        (str(tmp_path / "missing" / "Rar.exe"), "找不到 rar 程序"),
        (str(folder), "找不到 rar 程序"),
        ("definitely-not-a-rar-binary", "PATH 里找不到"),
    ]:
        with pytest.raises(RarError, match=message):
            locate_rar(bad)


def _real_rar() -> str | None:
    for candidate in (shutil.which("rar"), r"C:\Program Files\WinRAR\Rar.exe"):
        if candidate and Path(candidate).is_file():
            return candidate
    return None


@pytest.mark.skipif(
    _real_rar() is None, reason="没有 rar 命令行程序: CI 不装 rar (收费软件); 在装了 WinRAR 7.12+ 的本机跑"
)
@pytest.mark.parametrize("password", ["", "p w&1%"])
def test_real_rar_round_trip(tmp_path: Path, password: str) -> None:
    exe = _real_rar()
    assert exe is not None
    video = tmp_path / "弃置テスト.mp4"
    subtitle = tmp_path / "弃置テスト.zh.srt"
    video.write_bytes(bytes(range(256)) * 400)
    subtitle.write_bytes("字幕".encode())
    tool = RarTool(exe, password=password, recovery_percent=3)
    archive = tmp_path / "a.rar"
    cancel = threading.Event()

    tool.pack(archive, [video, subtitle], cancel=cancel, timeout=120)
    tool.test(archive, cancel=cancel, timeout=120)
    entries = tool.list_entries(archive, cancel=cancel, timeout=120)
    target = tmp_path / "x"
    target.mkdir()
    tool.extract(archive, target, cancel=cancel, timeout=120)

    assert {(e.name, e.size) for e in entries} == {(video.name, video.stat().st_size), (subtitle.name, 6)}
    assert (target / video.name).read_bytes() == video.read_bytes()
    assert (target / subtitle.name).read_bytes() == subtitle.read_bytes()
    if password:
        with pytest.raises(RarError):
            RarTool(exe, password="wrong").test(archive, cancel=cancel, timeout=120)


def test_password_fingerprint_is_salted_pbkdf2() -> None:
    first = password_fingerprint("s3cret-pw")
    assert first is not None and first.startswith("pbkdf2$")
    prefix, rounds, salt, digest = first.split("$")
    assert (prefix, int(rounds) >= 200_000) == ("pbkdf2", True) and salt and digest
    assert "s3cret" not in first
    # 每条记录随机盐: 同一密码两次指纹不同, 但都能匹配.
    second = password_fingerprint("s3cret-pw")
    assert second is not None and second != first
    assert password_matches_fingerprint("s3cret-pw", first) and password_matches_fingerprint("s3cret-pw", second)
    assert not password_matches_fingerprint("s3cret-pW", first)
    assert not password_matches_fingerprint("", first)
    assert password_fingerprint("") is None


def test_legacy_hmac_fingerprint_still_matches() -> None:
    """升级前写下的 16 位十六进制 HMAC 指纹仍能校验 (旧记录撤销时靠它认密码)."""
    legacy = hmac.new(b"amane.discard.password-id.v1", b"s3cret-pw", hashlib.sha256).hexdigest()[:16]
    assert password_matches_fingerprint("s3cret-pw", legacy)
    assert not password_matches_fingerprint("s3cret-pW", legacy)


@pytest.mark.parametrize(
    "fingerprint",
    [
        "",
        "pbkdf2",
        "pbkdf2$x$y$z",
        "pbkdf2$200000$!!$!!",
        "pbkdf2$0$AAAA$AAAA",
        "pbkdf2$99999999999$AAAA$AAAA",
        "garbage",
    ],
)
def test_malformed_fingerprint_never_matches_and_never_raises(fingerprint: str) -> None:
    assert password_matches_fingerprint("s3cret-pw", fingerprint) is False
