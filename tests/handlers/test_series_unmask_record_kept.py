"""(fork, Q568 打码还原记录) 系列保持库里现值时, 它的还原记录也原样留着."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.aggregate.series_gate import SeriesCensus
from amane.aggregate.unmask import FieldUnmask, UnmaskOptions, unmask_text
from amane.enums import MetadataField

from .test_source_order import _ONLINE, DMM, _Crawler, _handler, _payload

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore


@pytest.mark.asyncio
async def test_unmask_record_of_a_series_kept_for_want_of_statistics_stays_current(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """库内系列统计读取失败: 系列值没动, 打码还原记录 (含待审) 不能被当成「这次没打码」取代掉."""
    masked = "女子●生シリーズ"
    restored, spans = unmask_text(masked, {}, UnmaskOptions())
    record = FieldUnmask(field=MetadataField.SERIES, original=masked, restored=restored, spans=spans)
    meta = await repo.upsert_metadata(number="ABC-123", series=restored, field_sources={"series": DMM})
    assert meta.id is not None
    await repo.record_unmask(meta.id, [record])
    handler = _handler(repo, resource_store, {DMM: _Crawler(**_ONLINE)}, routes=[DMM])

    async def unavailable() -> SeriesCensus:
        return SeriesCensus(unavailable=True)

    monkeypatch.setattr(handler, "_series_census", unavailable)
    result = await handler.handle(_payload(None, legacy=False))

    assert result.success is True
    stored = await repo.get_metadata_by_number("ABC-123")
    assert stored is not None and stored.series == restored
    assert [r.field for r in await repo.list_unmask_records(meta.id)] == [MetadataField.SERIES]
