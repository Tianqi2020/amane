"""(fork, Q620) 名单来源的索引页 404: 记下是哪个站, 别的来源照常, 任务不失败."""

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from amane.handlers import performer_flag_sync as module
from amane.performer_flag.fetch import PageMissing
from amane.performer_flag.sync import SyncReport


@pytest.mark.asyncio
@pytest.mark.parametrize(("gone", "label"), [("sync_av_somurie", "av-somurie"), ("sync_nhpedia", "NHpedia")])
async def test_missing_index_page_is_reported_per_site(
    gone: str, label: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ran: list[str] = []

    async def missing(*_a: object, **_k: object) -> None:
        raise PageMissing("https://example.test/index")

    async def fine(*_a: object, **_k: object) -> None:
        ran.append("other")

    for name in ("sync_av_somurie", "sync_nhpedia"):
        monkeypatch.setattr(module, name, missing if name == gone else fine)
    handler = module.PerformerFlagSyncHandler(MagicMock(), MagicMock(), MagicMock(), data_dir=tmp_path)
    report = SyncReport()
    await handler._sync(True, True, 1, 1, MagicMock(), report, somurie_min_kept_ratio=0.5)
    assert ran == ["other"]
    assert report.stopped is not None
    assert report.stopped.startswith(f"{label}: ")
    assert report.stopped_url == "https://example.test/index"
