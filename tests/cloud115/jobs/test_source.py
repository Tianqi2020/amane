"""版本号从哪来: 本程序转的按转码记录, 取回后内容没变的沿用取回那份的, 其余 0, 原版没有."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from amane.cloud115.classify import match_key
from amane.cloud115.jobs.records import JobFile, JobPlan
from amane.cloud115.jobs.source import provenance
from amane.cloud115.repack.inspect import DurationRule
from amane.cloud115.versions import Versions
from amane.db.cloud115_models import Cloud115Job, Cloud115JobKind, Cloud115JobStatus
from amane.db.transcode_models import TranscodeJob, TranscodeOrigin, TranscodeStatus

from ..repack.bench import CONFIG

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

FETCHED, MADE, NEW = "AB" * 20, "CD" * 20, "EF" * 20


@pytest.mark.parametrize(
    ("transcoded", "present", "made", "expected"),
    [
        (True, FETCHED, False, 3),
        (False, FETCHED, False, None),
        (True, NEW, False, 0),
        (False, NEW, False, 0),
        # 本程序转的以转码记录为准, 来源不知道的也一样.
        (True, MADE, True, 1),
    ],
    ids=["取回的转码版没变", "取回的原版没变", "取回的转码版变了", "取回的原版变了", "本程序转的"],
)
async def test_the_number_of_a_discarded_film(
    repo: Repository, transcoded: bool, present: str, made: bool, expected: int | None
) -> None:
    key = match_key("ABC-123")
    plan = JobPlan(
        files=[JobFile(name="ABC-123.mp4", size=9, sha1=FETCHED)],
        version="DMM",
        transcoded=transcoded,
        generation=3 if transcoded else 0,
    )
    row = Cloud115Job(kind=Cloud115JobKind.FETCH, number="ABC-123", match_key=key)
    row.plan, row.status = plan.model_dump(mode="json"), Cloud115JobStatus.DONE
    await repo.cloud115_add_job(row)
    if made:
        job = TranscodeJob(
            origin=TranscodeOrigin.PICKED,
            status=TranscodeStatus.DONE,
            number="ABC-123",
            match_key=key,
            source="/in/ABC-123.mkv",
            source_size=9,
            source_mtime_ns=1,
            output_sha1=MADE,
            replaced_at=datetime.now(UTC),
        )
        await repo.add_transcode_jobs([job])

    async def sums() -> set[str]:
        return {present}

    found = await provenance(repo, Versions.from_config(CONFIG), key, sums=sums, seconds=None, rule=DurationRule(1, 1))

    assert found.generation == expected
