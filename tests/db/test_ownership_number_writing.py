"""(fork) Q477: 115 上的番号带门店码或补零写法不同, 照样算拥有."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.cloud115_models import Cloud115File

if TYPE_CHECKING:
    from amane.db.repository import Repository


async def _add_cloud_file(repo: Repository, number: str) -> None:
    async with repo._write_session() as session:
        session.add(
            Cloud115File(
                id=number,
                parent_id="0",
                path=f"/{number}.mp4",
                name=f"{number}.mp4",
                is_dir=False,
                category="video",
                match_key=number.casefold().replace("-", ""),
            )
        )
        await session.commit()


@pytest.mark.parametrize(
    ("library", "cloud", "owned"),
    [
        pytest.param(["VDD-177"], "24VDD-177", True, id="store-code"),
        pytest.param(["AV-66"], "AV-066", True, id="zero-padding"),
        pytest.param(["AV-066"], "AV-66", True, id="zero-padding-reversed"),
        pytest.param(["VDD-177", "24VDD-177"], "24VDD-177", False, id="belongs-to-another-film"),
        pytest.param(["DSVR-045"], "3DSVR-045", False, id="single-digit-series"),
        pytest.param(["300GANA-5"], "200GANA-5", False, id="different-store-codes"),
        pytest.param(["AV-66"], "AV-660", False, id="other-number"),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_cloud_number_written_differently(repo: Repository, library: list[str], cloud: str, owned: bool) -> None:
    for number in library:
        await repo.upsert_metadata(number)
    await _add_cloud_file(repo, cloud)
    film = await repo.get_metadata_by_number(library[0])
    assert film is not None and film.id is not None
    key = library[0].casefold().replace("-", "")

    _, on_cloud = await repo.javlibrary_owned_evidence([film.id], [key])

    assert (key in on_cloud) is owned
