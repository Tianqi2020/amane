"""(fork) 打码还原改正后, 按作废还原文本译的库内译文不再沿用 (``translation_link.made_from_voided_text``)."""

from __future__ import annotations

import hashlib

import pytest

from amane.lineage.translation_link import made_from_voided_text

_NOW = "■集合地点は駅前です。"
_OLD = "改正前の集合地点は駅前です。"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.mark.parametrize(
    ("outputs", "voided", "expected"),
    [
        ({_sha(_OLD): "旧译文"}, [_OLD], True),
        ({_sha(_NOW): "旧译文"}, [_OLD], False),  # 就是按现在这份译的
        ({_sha(_OLD): "旧译文", _sha(_NOW): "旧译文"}, [_OLD], False),  # 两份文本译得一样
        ({_sha(_OLD): "别的译文"}, [_OLD], False),
        ({_sha("人名占位等造成的别的哈希"): "旧译文"}, [_OLD], False),  # 证明不了
        ({}, [_OLD], False),
        ({_sha(_NOW): "别的译文"}, [_NOW], False),
    ],
)
def test_made_from_voided_text(outputs: dict[str, str], voided: list[str], expected: bool):
    assert made_from_voided_text("旧译文", _NOW, voided, outputs, [], []) is expected
