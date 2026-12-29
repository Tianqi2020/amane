"""(fork) 留档文件: ``<数据目录>/archive/undo/<年月>/<编号>.json.zst``. 数据目录就是主库所在目录."""

import base64
import contextlib
import json
import os
import re
import uuid
from compression import zstd
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlmodel.ext.asyncio.session import AsyncSession

from .. import failures
from ..db.raw_archive import ARCHIVE_DIRNAME
from ..secret_scrub import redact_url

UNDO_DIRNAME = "undo"

REDACTED: dict[str, Any] = {"$redacted": True}
"""密钥、cookie 列不留旧值."""
MASKED = "$masked"
"""``{"$masked": 遮掉密钥后的文本}``: 地址或 JSON 里带密钥的列."""
CONFIG_TABLES = frozenset({"libraries", "feeds", "schedules", "saved_queries", "agent_sessions", "tasks"})
"""装用户设置的表: 这些表里的 JSON 与地址要看里面有没有密钥. 库里没有插件表 (插件设置在配置文件里).

抓取来的资料 (``raw`` 等) 不在此列: 里面叫 ``key`` 的字段不是密钥, 遮掉就放不回原样了."""
_SECRET_QUERY = re.compile(r"([?&](?:passkey|rsskey|pwd|sid|session)=)[^&#]+", re.IGNORECASE)
_URL_QUERY = re.compile(r"([?&][^=&#]*=)[^&#]+")
_SECRET_JSON_KEY = re.compile(
    r"cookie|token|secret|passw|passphrase|passkey|rsskey|credential|authorization|api[-_]?key|access[-_]?key|^(pwd|sid|session)$",
    re.IGNORECASE,
)
_SECRET_COLUMN = re.compile(r"(^|_)(cookie|cookies|token|secret|password|passwd|api_key|apikey)($|_)", re.IGNORECASE)


class ArchiveBroken(OSError):
    """留档解不开 (内容坏了). 和「暂时读不了」(被占用) 分开."""


class UndoWriteError(OSError):
    """留档写不进: 这一步整个不做."""


def is_secret_column(name: str) -> bool:
    return not name.endswith("_id") and _SECRET_COLUMN.search(name) is not None


def _strip(value: Any) -> tuple[Any, bool]:
    """去掉 JSON 里的密钥键, 地址里的凭据打码; 第二项 = 动过."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        changed = False
        for key, item in value.items():
            if _SECRET_JSON_KEY.search(str(key)) and item not in (None, "", [], {}) and not isinstance(item, bool):
                changed = True
                continue
            out[key], hit = _strip(item)
            changed |= hit
        return out, changed
    if isinstance(value, list):
        pairs = [_strip(item) for item in value]
        return [item for item, _ in pairs], any(hit for _, hit in pairs)
    if isinstance(value, str) and "://" in value:
        masked = _SECRET_QUERY.sub(r"\1***", redact_url(value))
        return masked, masked != value
    return value, False


def clean_value(table: str, column: str, value: Any) -> Any:
    """写进留档的样子: 密钥不留."""
    if value in (None, ""):
        return value
    if is_secret_column(column):
        return REDACTED
    if table not in CONFIG_TABLES or not isinstance(value, str):
        return value
    if table == "feeds" and column == "url":  # 订阅地址的凭据参数叫什么的都有: 查询参数一律不留
        masked = _URL_QUERY.sub(r"\1***", redact_url(value))
        return {MASKED: masked} if masked != value else value
    if value[:1] in "[{":
        try:
            parsed = json.loads(value)
        except ValueError:
            return value
        stripped, changed = _strip(parsed)
        return {MASKED: json.dumps(stripped, ensure_ascii=False)} if changed else value
    stripped, changed = _strip(value)
    return {MASKED: stripped} if changed else value


def is_hidden(value: Any) -> bool:
    """这一格的原值没有留全."""
    return isinstance(value, dict) and (value == REDACTED or set(value) == {MASKED})


def undo_dir(session: AsyncSession) -> Path:
    database = session.get_bind().url.database  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]
    if not database or database == ":memory:":
        raise UndoWriteError("主库不是文件, 没有地方留档")
    return Path(database).parent / ARCHIVE_DIRNAME / UNDO_DIRNAME


def new_name() -> str:
    """文件名不用记录号: 文件要先于记录行写出."""
    now = datetime.now(UTC)
    return f"{now:%Y%m}/{now:%d%H%M%S}-{uuid.uuid4().hex[:12]}.json.zst"


def _encode(value: Any) -> Any:
    if isinstance(value, bytes):
        return {"$bytes": base64.b64encode(value).decode("ascii")}
    raise TypeError(f"not JSON serializable: {type(value).__name__}")


def _decode(value: dict[str, Any]) -> Any:
    if set(value) == {"$bytes"}:
        return base64.b64decode(value["$bytes"])
    return value


def _sync_directory(directory: Path) -> None:
    """改名本身也落盘; Windows 打不开目录, 跳过."""
    with contextlib.suppress(OSError):
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def write_archive(directory: Path, name: str, body: dict[str, Any]) -> int:
    """写临时文件再换名, 返回压缩后的字节数."""
    path = directory / name
    message = "撤销留档写不进, 要留档的改动这次没做 (写片时只是不清空条目, 影片照常写入)"
    with failures.watch("undo_archive", message, threshold=1):
        try:
            raw = json.dumps(body, ensure_ascii=False, default=_encode).encode("utf-8")
            # 带校验和: 中间坏一个字节时解压直接报错, 不会把乱码当旧值放回
            data = zstd.compress(raw, options={zstd.CompressionParameter.checksum_flag: 1})
            path.parent.mkdir(parents=True, exist_ok=True)
            part = path.with_name(path.name + ".part")
            with part.open("wb") as fh:  # 落盘之后才换名: 断电不能出现「库提交了、留档是空的」
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            part.replace(path)
            _sync_directory(path.parent)
        except OSError as exc:
            raise UndoWriteError(f"撤销留档写不进: {exc}") from exc
    return len(data)


def read_archive(directory: Path, name: str) -> dict[str, Any]:
    data = (directory / name).read_bytes()
    try:
        return json.loads(zstd.decompress(data), object_hook=_decode)
    except (zstd.ZstdError, ValueError) as exc:  # 坏文件与缺文件一样按 OSError 处理
        raise ArchiveBroken(f"留档解不开: {name}") from exc
