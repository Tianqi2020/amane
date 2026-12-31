"""导出包里不带用户名、局域网地址与主机名、UNC 主机 (Q490); 数据全是假的."""

from __future__ import annotations

import io
import json
import zipfile
from typing import TYPE_CHECKING

import pytest

from amane.observability.export import build_record_zip
from amane.observability.export_redact import Redactor
from amane.observability.recorder import task_dir_for

if TYPE_CHECKING:
    from pathlib import Path

REDACT = Redactor(user="zhangsan", host="FAKEBOX")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (r"C:\Users\zhangsan\models\a.gguf", r"C:\Users\<user>\models\a.gguf"),
        (r'{"path": "D:\\Users\\Zhang San\\x.exe"}', r'{"path": "D:\\Users\\<user>\\x.exe"}'),
        (
            "C:/Users/lisi/x and /home/lisi/y and /c/Users/lisi/z",
            "C:/Users/<user>/x and /home/<user>/y and /c/Users/<user>/z",
        ),
        (r"C:\Users\Public\a", r"C:\Users\Public\a"),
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
        # 不该动的: 外网网址、localhost、内部地址、JSON 里的普通路径、设置键名与文件名
        ("https://www.example.com/a http://localhost:8000 r18dev://zzz00011", None),
        (r'{"p": "S:\\Users Guide\\a", "k": "llm.local_service"} settings.local.json', None),
    ],
)
def test_masks_what_identifies_a_person_or_their_network(text: str, expected: str | None) -> None:
    assert REDACT(text) == (text if expected is None else expected)


def test_binary_files_are_left_alone() -> None:
    blob = b"\x89PNG\r\n\x1a\n\x00\x00 192.168.0.1"
    assert REDACT.data(blob) == blob


def test_the_record_zip_is_masked_and_the_record_on_disk_is_not(tmp_path: Path) -> None:
    root = task_dir_for(tmp_path, 5)
    (root / "http" / "bodies").mkdir(parents=True)
    (root / "manifest.json").write_text("{}", encoding="utf-8")
    config = json.dumps({"media_server": {"url": "http://192.168.1.20:8096"}, "x": r"\\media-box\films"})
    (root / "config.hot.json").write_text(config, encoding="utf-8")
    line = json.dumps({"event": "scan", "path": r"C:\Users\zhangsan\Videos\a.mkv"})
    (root / "task.log").write_text(line + "\n", encoding="utf-8")
    (root / "http" / "bodies" / "1.html").write_text("<a href='http://10.0.0.2/'>", encoding="utf-8")

    with zipfile.ZipFile(io.BytesIO(build_record_zip(tmp_path, 5))) as zf:
        packed = "".join(zf.read(name).decode("utf-8") for name in zf.namelist())

    for secret in ("192.168.1.20", "media-box", "zhangsan", "10.0.0.2"):
        assert secret not in packed
    assert json.loads(zipfile.ZipFile(io.BytesIO(build_record_zip(tmp_path, 5))).read("task-5/config.hot.json"))
    assert "192.168.1.20" in (root / "config.hot.json").read_text(encoding="utf-8")
