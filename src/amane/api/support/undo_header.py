"""(fork) 批量小改动的应答带上修改记录批次号, 页面据此给「撤销」. 放在应答头里, 不改应答体."""

from fastapi import Response

UNDO_BATCH_HEADER = "X-Undo-Batch"


def offer_undo(response: Response, batch: str, changed: int) -> None:
    """什么都没改就没有记录, 不给."""
    if changed:
        response.headers[UNDO_BATCH_HEADER] = batch
