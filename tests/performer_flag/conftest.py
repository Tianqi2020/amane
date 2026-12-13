"""夹具: 真实站点响应原样 (gzip), 见 fixtures/ ."""

import gzip
import json
from pathlib import Path
from typing import Any

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


def load_json(name: str) -> Any:
    return json.loads(gzip.decompress((FIXTURES / name).read_bytes()))


def load_text(name: str, encoding: str) -> str:
    return gzip.decompress((FIXTURES / name).read_bytes()).decode(encoding)


@pytest.fixture
def som_categories() -> list[dict[str, Any]]:
    return load_json("som_categories_p1.json.gz")


@pytest.fixture
def som_posts() -> list[dict[str, Any]]:
    return load_json("som_posts_content.json.gz")


@pytest.fixture
def nanami_page() -> str:
    return load_text("nhpedia_nanami.html.gz", "euc_jis_2004")


@pytest.fixture
def nhpedia_top() -> str:
    return load_text("nhpedia_top.html.gz", "euc_jis_2004")
