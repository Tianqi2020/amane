"""(fork) 撤销记录的测试一律开外键 (与生产一致): 级联删掉的行要真的删掉."""

from collections.abc import AsyncGenerator
from pathlib import Path

import pytest_asyncio

from amane.db.embeddings import EmbeddingStore
from amane.db.repository import Repository
from tests.conftest import _file_engine
from tests.schema_template import copy_schema


@pytest_asyncio.fixture
async def repo(tmp_path: Path) -> AsyncGenerator[Repository]:
    copy_schema(tmp_path / "amane.db")
    engine = _file_engine(tmp_path / "amane.db", foreign_keys=True)
    embeddings = EmbeddingStore(tmp_path / "embeddings.db")
    yield Repository(engine, embeddings=embeddings)
    await embeddings.close()
    await engine.dispose()
