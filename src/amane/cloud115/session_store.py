"""115 登录信息: 存在数据目录的 ``cloud115/session.json`` (权限 0600), 不进设置、日志与任务记录.

该文件等同登录凭据, 不要拷贝或分享. 退出登录即删除它.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import tempfile
from datetime import datetime
from pathlib import Path

from .api import Cloud115LoginApp, Session

SESSION_FILE = "cloud115/session.json"
DEVICE_FILE = "cloud115/device-id"
_DEVICE_ID = re.compile(r"[0-9a-f]{40}")


def session_path(data_dir: Path) -> Path:
    return data_dir / SESSION_FILE


def load_session(data_dir: Path) -> Session | None:
    """读不到或内容不完整都当作没登录."""
    path = session_path(data_dir)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    if not isinstance(raw, dict):
        return None
    cookies, user_id, app, logged_in_at = (
        raw.get("cookies"),
        raw.get("user_id"),
        raw.get("app"),
        raw.get("logged_in_at"),
    )
    if not isinstance(cookies, dict) or not isinstance(user_id, str) or not isinstance(logged_in_at, str):
        return None
    try:
        login_app = Cloud115LoginApp(app)
        when = datetime.fromisoformat(logged_in_at)
    except ValueError:
        return None
    user_name = raw.get("user_name")
    return Session(
        cookies={str(k): str(v) for k, v in cookies.items()},
        user_id=user_id,
        user_name=user_name if isinstance(user_name, str) else None,
        app=login_app,
        logged_in_at=when,
    )


def save_session(data_dir: Path, session: Session) -> None:
    """临时文件写完再替换, 中途中止不会留下半个文件."""
    path = session_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(
        {
            "cookies": session.cookies,
            "user_id": session.user_id,
            "user_name": session.user_name,
            "app": session.app.value,
            "logged_in_at": session.logged_in_at.isoformat(),
        },
        ensure_ascii=False,
    )
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".session-", suffix=".tmp")
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(body)
        with contextlib.suppress(OSError):
            tmp.chmod(0o600)
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def clear_session(data_dir: Path) -> bool:
    """删除会话文件; 本来就没有时返回假."""
    try:
        session_path(data_dir).unlink()
    except FileNotFoundError:
        return False
    return True


def device_id(data_dir: Path) -> str:
    """账号密码登录时报给 115 的设备编号 (40 位十六进制), 首次使用时生成并保存. 固定不变, 115 才会把本机当成已信任的设备."""
    path = data_dir / DEVICE_FILE
    with contextlib.suppress(OSError, ValueError):
        saved = path.read_text(encoding="ascii").strip()
        if _DEVICE_ID.fullmatch(saved):
            return saved
    created = secrets.token_hex(20)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(created, encoding="ascii")
    return created
