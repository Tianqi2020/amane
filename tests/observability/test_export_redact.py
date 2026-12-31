"""导出包里不带用户名、局域网地址与主机名、UNC 主机 (Q490); 数据全是假的."""

from __future__ import annotations

import io
import json
import zipfile
from typing import TYPE_CHECKING

import pytest

from amane.observability.export import build_record_zip, network_hosts
from amane.observability.export_redact import Redactor
from amane.observability.recorder import task_dir_for

if TYPE_CHECKING:
    from pathlib import Path


def _redact(text: str) -> str:
    """盘符编号按一次导出累计, 每个用例用新的一个."""
    return Redactor(user="zhangsan", host="FAKEBOX")(text)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (r"C:\Users\zhangsan\models\a.gguf", r"[盘1]\Users\<user>\models\a.gguf"),
        (r'{"path": "D:\\Users\\Zhang San\\x.exe"}', r'{"path": "[盘1]\\Users\\<user>\\x.exe"}'),
        (
            "C:/Users/lisi/x and /home/lisi/y and /c/Users/lisi/z",
            "[盘1]/Users/<user>/x and /home/<user>/y and /c/Users/<user>/z",
        ),
        (r"C:\Users\Public\a", r"[盘1]\Users\Public\a"),
        ("owner=zhangsan on FAKEBOX", "owner=<user> on <this-host>"),
        ("proxy 192.168.3.9:1080, 10.1.2.3, 172.20.0.1", "proxy <lan-ip>:1080, <lan-ip>, <lan-ip>"),
        ("127.0.0.1 8.8.8.8 172.32.0.1 Chrome/130.0.0.0", "127.0.0.1 8.8.8.8 172.32.0.1 Chrome/130.0.0.0"),
        ("fe80::1c2d:3e4f", "<lan-ip>"),
        (r"\\media-box\share\a.mkv", r"\\<unc-host>\share\a.mkv"),
        (r'{"folder": "\\\\media-box\\share\\a"}', r'{"folder": "\\\\<unc-host>\\share\\a"}'),
        (r"\\?\UNC\media-box\share", r"\\?\UNC\<unc-host>\share"),
        ("path=//media-box/share/a", "path=//<unc-host>/share/a"),
        ("smb://media-box/share", "smb://<unc-host>/share"),
        ("http://nas:8096/emby and http://user@solver/x", "http://<lan-host>:8096/emby and http://user@<lan-host>/x"),
        ("http://printer.local/ and box.home.arpa", "http://<lan-host>/ and <lan-host>"),
        # 盘符路径: 正反斜杠、JSON 转义、file://、网址编码、映射盘; 同一盘符同一占位
        (
            r"E:\media\films\a.mkv then e:/media/b.mkv and F:\x",
            r"[盘1]\media\films\a.mkv then [盘1]/media/b.mkv and [盘2]\x",
        ),
        (
            r'{"root": "S:\\media", "data": "E:\\app\\data", "again": "S:\\"}',
            r'{"root": "[盘1]\\media", "data": "[盘2]\\app\\data", "again": "[盘1]\\"}',
        ),
        (
            r'{"nested": "E:\\\\media", "line": "scan\nE:\\media"}',
            r'{"nested": "[盘1]\\\\media", "line": "scan\n[盘1]\\media"}',
        ),
        ("file:///E:/media/a.mkv file://F:/b", "file:///[盘1]/media/a.mkv file://[盘2]/b"),
        ("?path=E%3A%5Cmedia&to=F%3A%2Fx", "?path=[盘1]%5Cmedia&to=[盘2]%2Fx"),
        (r"\\?\E:\media and root=E:/", r"\\?\[盘1]\media and root=[盘1]/"),
        # 不该动的: 外网网址、localhost、内部地址、JSON 里的普通路径、设置键名与文件名
        ("https://www.example.com/a http://localhost:8000 r18dev://zzz00011", None),
        ("version 10.0.26300 at 12:30/45, ratio 4:3, S: drive, key:value, http://a.example.com/e:80/x", None),
        ("{e:/\\d+/,a:/x/}", None),
        (r'{"k": "llm.local_service"} settings.local.json', None),
    ],
)
def test_masks_what_identifies_a_person_or_their_network(text: str, expected: str | None) -> None:
    assert _redact(text) == (text if expected is None else expected)


def test_binary_files_are_left_alone() -> None:
    blob = b"\x89PNG\r\n\x1a\n\x00\x00 192.168.0.1"
    assert Redactor(user="zhangsan", host="FAKEBOX").data(blob) == blob


def test_the_record_zip_is_masked_and_the_record_on_disk_is_not(tmp_path: Path) -> None:
    root = task_dir_for(tmp_path, 5)
    (root / "http" / "bodies").mkdir(parents=True)
    (root / "manifest.json").write_text("{}", encoding="utf-8")
    config = json.dumps({"media_server": {"url": "http://192.168.1.20:8096"}, "x": r"\\media-box\films"})
    (root / "config.hot.json").write_text(config, encoding="utf-8")
    line = json.dumps({"event": "scan", "path": r"C:\Users\zhangsan\Videos\a.mkv", "library": "E:/films/b.mkv"})
    (root / "task.log").write_text(line + "\n", encoding="utf-8")
    (root / "http" / "bodies" / "1.html").write_text("<a href='http://10.0.0.2/'>", encoding="utf-8")

    with zipfile.ZipFile(io.BytesIO(build_record_zip(tmp_path, 5))) as zf:
        packed = "".join(zf.read(name).decode("utf-8") for name in zf.namelist())

    for secret in ("192.168.1.20", "media-box", "zhangsan", "10.0.0.2", "C:", "E:/"):
        assert secret not in packed
    assert "[盘2]/films/b.mkv" in packed  # 同一个包里按盘符编号, 相对部分留着
    assert json.loads(zipfile.ZipFile(io.BytesIO(build_record_zip(tmp_path, 5))).read("task-5/config.hot.json"))
    assert "192.168.1.20" in (root / "config.hot.json").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (r"c:\users\ZhangSan\a", r"[盘1]\users\<user>\a"),
        ("owner=ZHANGSAN", "owner=<user>"),
        ("?p=%5CUsers%5Czhangsan%5Ca", "?p=%5CUsers%5C<user>%5Ca"),
        ("?p=%5C%5Cmedia-box%5Cfilms", "?p=%5C%5C<unc-host>%5Cfilms"),
        (r"share:\\media-box\films", r"share:\\<unc-host>\films"),
        ("nas.fritz.box nas.tail0.ts.net", "<lan-host> <lan-host>"),
        ("fe80:: febf::1 192.168.001.010.", "<lan-ip> <lan-ip> <lan-ip>."),
        ("cannot reach FILMBOX (timeout)", "cannot reach <lan-host> (timeout)"),
    ],
)
def test_masks_the_other_spellings(text: str, expected: str) -> None:
    assert Redactor(user="zhangsan", host="FAKEBOX", others=["filmbox"])(text) == expected


def test_text_that_is_not_utf8_is_still_masked_and_keeps_its_bytes() -> None:
    body = b"\xff\xfe 192.168.1.20"
    masked = Redactor(user="zhangsan", host="FAKEBOX").data(body)
    assert masked == body.replace(b"192.168.1.20", b"<lan-ip>")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (r"c:\users\Li\a", r"[盘1]\users\<user>\a"),
        ("see Path.home() here", None),
        (r"HKLM:\\SOFTWARE\\x", None),
        ("build 10.12.31.08 done", None),
        ("host 10.12.31.18", "host <lan-ip>"),
    ],
)
def test_leaves_what_only_looks_like_an_address(text: str, expected: str | None) -> None:
    assert Redactor(user="zhangsan", host="FAKEBOX")(text) == (text if expected is None else expected)


def test_network_hosts_of_library_paths() -> None:
    paths = [r"\\?\UNC\alpha\s", r"\\beta\s", "//gamma/x", r"\\?\C:\x", "E:/x", "/films", ""]
    assert network_hosts(paths) == ["alpha", "beta", "gamma"]
