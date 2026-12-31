"""G03a-18: r18 dump 下载跳转到带签名查询串的地址时, 文件名应是合法文件名, 签名不应进日志.

前提: 下载地址 302 到对象存储的预签名地址 (真实跳转形态没核实). 不联网, 假 WebClient."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from amane.config import R18Config
from amane.crawlers.r18dev.importer import R18Importer
from amane.secret_scrub import scrub_event_dict

SIGNED = "https://bucket.example.test/dumps/r18dev_2026.sql.gz?X-Amz-Expires=60&X-Amz-Signature=deadbeefsignature0123"


async def _meta():  # type: ignore[no-untyped-def]
    client = MagicMock()
    client.request = AsyncMock(
        side_effect=[
            SimpleNamespace(headers={"Location": SIGNED}),
            SimpleNamespace(headers={"content-length": "10", "etag": '"e"'}),
        ]
    )
    meta = await R18Importer(R18Config(download_url="https://r18.example.test/dump"), client).fetch_remote_meta()
    assert meta is not None
    return meta


@pytest.mark.asyncio
async def test_filename_drops_the_query_string() -> None:
    meta = await _meta()
    assert meta.filename == "r18dev_2026.sql.gz", meta.filename


@pytest.mark.asyncio
async def test_signature_is_scrubbed_from_log_fields() -> None:
    """对照导入器里的三处日志字段: ``url=``、``file_url`` 与整个 ``meta``."""
    meta = await _meta()
    out = scrub_event_dict(None, "", {"event": "r18 import failed", "meta": meta._asdict(), "url": meta.file_url})
    assert "deadbeefsignature0123" not in repr(dict(out)), repr(dict(out))
