"""rar 命令行的测试替身: 单文件脚本, 由 ``tests/conftest.py::fake_rar`` 包成可执行入口.

压缩包是一份 JSON ({"password", "files": {名字: 十六进制内容}}), 只实现 ``a`` / ``t`` / ``lt`` / ``x`` 四个命令里
amane 用到的开关. 行为由环境变量控制 (用例里 ``monkeypatch.setenv``):

- ``FAKE_RAR_MODE``: 见 ``MODES``; ``FAKE_RAR_MATCH`` 非空时只对路径里含该子串的压缩包生效, 其余照常.
- ``FAKE_RAR_LABELS=zh``: 列表的字段标签换成中文 (amane 不能认标签文字).
- ``FAKE_RAR_LOG``: 把每次调用的 argv 追加到该文件 (JSON 行), 用例据此断言命令行与密码不外泄.
"""

import json
import os
import sys
import time
from pathlib import Path

MODES = {
    "ok",
    "pack_fails",  # a: 写出半个压缩包后退出码 5
    "test_fails",  # t: 退出码 3
    "list_wrong_size",  # lt: 第一个文件的大小多 1
    "list_extra",  # lt: 多出一个条目
    "list_missing",  # lt: 少一个条目
    "list_garbage",  # lt: 输出看不懂的东西
    "slow",  # a: 睡很久 (取消用例)
    "extract_extra",  # x: 多解出一个文件
    "extract_short",  # x: 解出的文件少一个字节
    "mutate_source",  # a: 打包过程中改动第一个源文件
}


def _out(text: str) -> None:
    sys.stdout.buffer.write(text.encode("utf-8"))
    sys.stdout.buffer.flush()


def _parse(argv: list[str]) -> tuple[str, list[str], list[str]]:
    command = argv[0]
    rest = argv[1:]
    cut = rest.index("--")
    return command, rest[:cut], rest[cut + 1 :]


def _password_from(switches: list[str]) -> str | None:
    for switch in switches:
        if switch.startswith("-hp"):
            return switch[3:]
        if switch.startswith("-p") and switch != "-p-":
            return switch[2:]
    return None


def _load(archive: Path, given: str | None) -> dict | None:
    try:
        data = json.loads(archive.read_text(encoding="utf-8"))
    except OSError, ValueError:
        _out("not a rar archive\r\n")
        return None
    if data["password"] is not None and data["password"] != given:
        _out("wrong password\r\n")
        raise SystemExit(11)
    return data


def _active(mode_match: str, archive: str) -> bool:
    return not mode_match or mode_match in archive


def main() -> int:
    command, switches, operands = _parse(sys.argv[1:])
    log = os.environ.get("FAKE_RAR_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(sys.argv[1:], ensure_ascii=False) + "\n")
    mode = os.environ.get("FAKE_RAR_MODE", "ok")
    assert mode in MODES, mode
    archive = Path(operands[0])
    mode = mode if _active(os.environ.get("FAKE_RAR_MATCH", ""), str(archive)) else "ok"
    if command == "a":
        return _add(archive, operands[1:], switches, mode)
    password = _password_from(switches)
    if command == "t":
        data = _load(archive, password)
        if data is None:
            return 2
        if mode == "test_fails":
            _out("CRC failed in the encrypted file\r\n")
            return 3
        return 0
    if command == "lt":
        data = _load(archive, password)
        if data is None:
            return 2
        return _list(archive, data, mode)
    if command == "x":
        data = _load(archive, password)
        if data is None:
            return 2
        if operands[1:-1]:
            data["files"] = {k: v for k, v in data["files"].items() if k in operands[1:-1]}
        return _extract(Path(operands[-1]), data, mode)
    _out(f"unknown command {command}\r\n")
    return 255


def _add(archive: Path, files: list[str], switches: list[str], mode: str) -> int:
    assert "-df" not in switches, switches
    if "-ep1" not in switches:  # 在源文件夹里运行, 存相对路径
        assert not any(Path(name).is_absolute() for name in files), files
    if archive.exists():
        _out("refusing to append\r\n")
        return 255
    if mode == "slow":
        if started := os.environ.get("FAKE_RAR_STARTED"):
            Path(started).touch()  # 让用例知道已经打包到这里
        time.sleep(12)
    if mode == "mutate_source":
        with open(files[0], "ab") as handle:
            handle.write(b"changed during packing")
    content = {
        Path(name).name if "-ep1" in switches else Path(name).as_posix(): Path(name).read_bytes().hex()
        for name in files
    }
    if mode == "pack_fails":
        archive.write_text("{broken", encoding="utf-8")
        _out("Write error in the archive " + " ".join(switches) + "\r\n")
        return 5
    archive.write_text(json.dumps({"password": _password_from(switches), "files": content}), encoding="utf-8")
    return 0


def _list(archive: Path, data: dict, mode: str) -> int:
    if mode == "list_garbage":
        _out("this is not a listing\r\n")
        return 0
    labels = (
        ["名称", "类型", "大小", "打包大小", "压缩率", "已修改", "属性", "CRC32"]
        if os.environ.get("FAKE_RAR_LABELS") == "zh"
        else ["Name", "Type", "Size", "Packed size", "Ratio", "mtime", "Attributes", "CRC32"]
    )
    entries = [(name, len(bytes.fromhex(hexed))) for name, hexed in data["files"].items()]
    if mode == "list_wrong_size":
        entries[0] = (entries[0][0], entries[0][1] + 1)
    if mode == "list_extra":
        entries.append(("surprise.bin", 1))
    if mode == "list_missing":
        entries.pop()
    _out(f"\r\n{labels[0]}: {archive}\r\nDetails: RAR 5\r\n\r\n")
    for name, size in entries:
        values = [name, "File", str(size), str(size), "100%", "2026-01-01 00:00:00", "..A....", "DEADBEEF"]
        _out("".join(f"{label:>20}: {value}\r\n" for label, value in zip(labels, values, strict=True)) + "\r\n")
    return 0


def _extract(destination: Path, data: dict, mode: str) -> int:
    for name, hexed in data["files"].items():
        body = bytes.fromhex(hexed)
        if mode == "extract_short":
            body = body[:-1]
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)  # 替身包可以带子文件夹 (别人打的旧包)
        target.write_bytes(body)
    if mode == "extract_extra":
        (destination / "extra.bin").write_bytes(b"x")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
