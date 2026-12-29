from ...db.models import CostarRecord
from ..models.costars import CostarItem


def costar_item(row: CostarRecord, *, number: str | None = None, title: str | None = None) -> CostarItem:
    assert row.id is not None
    return CostarItem.model_validate(
        {
            "id": row.id,
            "metadata_id": row.metadata_id,
            "number": number,
            "title": title,
            "name": row.name,
            "status": row.status.value,
            "reason": row.reason,
            "sources": list(row.sources),
            "groups": list(row.groups),
            "written": dict(row.written),
            "basis": row.basis,
            "updated_at": row.updated_at,
        }
    )
