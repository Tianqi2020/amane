"""未设置时生成随机 token 并持久化到 ``data_dir`` 下的文件 (0600), 后续启动复用.
``off`` 显式关闭校验. 文件已存在时直接读取, 不会覆盖.
(fork) 空文件 (或只有空白) 不算关闭校验: 按没有文件处理, 重新生成并记警告.
"""

from __future__ import annotations

import secrets
from pathlib import Path

import structlog  # (fork) 空 token 文件的警告

logger = structlog.get_logger()  # (fork)

API_TOKEN_FILE = "token"
IMAGE_TOKEN_FILE = "image_token"


def resolve_api_token(token_env: str | None, data_dir: Path) -> str | None:
    """``off`` 时返回 ``None``."""
    return _resolve(token_env, data_dir / API_TOKEN_FILE)


def resolve_image_token(token_env: str | None, data_dir: Path) -> str | None:
    """``off`` 时返回 ``None``; 独立于 API token, 只用于资源端点."""
    return _resolve(token_env, data_dir / IMAGE_TOKEN_FILE)


def _resolve(token_env: str | None, token_path: Path) -> str | None:
    if token_env == "off":
        return None
    if token_env:
        return token_env

    # 已有文件则复用, 不覆盖
    if token_path.is_file():
        value = token_path.read_text(encoding="utf-8").strip()
        if value:  # (fork)
            return value
        # (fork) 只有 off 能关校验; 写到一半被打断等留下的空文件往下走, 重新生成
        logger.warning("empty token file, regenerating", path=str(token_path))

    # 生成并持久化 (0600)
    token = secrets.token_urlsafe(32)
    try:  # (fork) 写不进去时拿不到可用的口令: 照旧让启动失败, 但写清原因
        token_path.parent.mkdir(parents=True, exist_ok=True)
        token_path.write_text(token, encoding="utf-8")
    except OSError as exc:
        reason = (
            f"无法写入 token 文件 {token_path} ({exc.strerror}): 让它可写或删除它, "
            f"或设环境变量 AMANE_{token_path.name.upper()} (关闭鉴权用 AMANE_TOKEN=off)"
        )
        logger.error(reason)
        raise RuntimeError(reason) from None
    token_path.chmod(0o600)
    return token
