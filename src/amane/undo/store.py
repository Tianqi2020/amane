"""(fork) 留档文件: ``<数据目录>/archive/undo/<年月>/<编号>.json.zst``. 数据目录就是主库所在目录."""

import base64
import json
import re
import uuid
from compression import zstd
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlmodel.ext.asyncio.session import AsyncSession

from .. import failures
from ..db.raw_archive import ARCHIVE_DIRNAME

UNDO_DIRNAME = "undo"

REDACTED: dict[str, Any] = {"$redacted": True}
"""密钥、cookie 列不留旧值."""
_SECRET_COLUMN = re.compile(r"(^|_)(cookie|cookies|token|secret|password|passwd|api_key|apikey)($|_)", re.IGNORECASE)


class UndoWriteError(OSError):
    """留档写不进: 这一步整个不做."""


def is_secret_column(name: str) -> bool:
    return not name.endswith("_id") and _SECRET_COLUMN.search(name) is not None


def undo_dir(session: AsyncSession) -> Path:
    database = session.get_bind().url.database  # type: ignore[union-attr]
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


def write_archive(directory: Path, name: str, body: dict[str, Any]) -> int:
    """写临时文件再换名, 返回压缩后的字节数."""
    path = directory / name
    with failures.watch("undo_archive", "撤销留档写不进, 这次什么都没改", threshold=1):
        try:
            data = zstd.compress(json.dumps(body, ensure_ascii=False, default=_encode).encode("utf-8"))
            path.parent.mkdir(parents=True, exist_ok=True)
            part = path.with_name(path.name + ".part")
            part.write_bytes(data)
            part.replace(path)
        except OSError as exc:
            raise UndoWriteError(f"撤销留档写不进: {exc}") from exc
    return len(data)


def read_archive(directory: Path, name: str) -> dict[str, Any]:
    return json.loads(zstd.decompress((directory / name).read_bytes()), object_hook=_decode)
