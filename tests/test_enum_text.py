"""(fork) 拼给用户看的文字里不带英文代号: 用到的枚举都有中文说法, 同番号提醒默认值不写."""

from enum import StrEnum

import pytest

from amane.aggregate.actor_second_evidence import Side, gender_contradiction
from amane.api.models.identity_reviews import IdentityAction
from amane.api.models.tasks import ScrapeRequest
from amane.cloud115.cloud_download.api import CloudTaskStatus
from amane.db.models import (
    FacetDedupSource,
    FacetKind,
    IdentityVerdict,
    ImageReviewKind,
    NfoReviewStatus,
    SavedQueryEntity,
    SeriesWorkKind,
    TaskStatus,
)
from amane.enum_text import category_text, enum_text, field_text
from amane.enums import ActorField, ActorGender, MetadataField, NfoTagCategory
from amane.handlers.scan_duplicates import DuplicateGroup, DuplicateMember, _describe
from amane.organize.duplicates import DuplicateVersion, FileVersion, VersionSource
from amane.reviews.rejudge.protocol import RejudgeKind
from amane.sources.pages_check import CATEGORIES


@pytest.mark.parametrize(
    "kind",
    [
        ActorField,
        ActorGender,
        CloudTaskStatus,
        DuplicateVersion,
        FacetDedupSource,
        FacetKind,
        IdentityAction,
        IdentityVerdict,
        ImageReviewKind,
        MetadataField,
        NfoReviewStatus,
        NfoTagCategory,
        RejudgeKind,
        SavedQueryEntity,
        SeriesWorkKind,
        TaskStatus,
        VersionSource,
    ],
)
def test_every_member_has_text(kind: type[StrEnum]):
    for member in kind:
        assert enum_text(member) != member.value, f"{kind.__name__}.{member.name}"


def test_field_and_category_text():
    assert field_text("birthday") == "生日"
    assert field_text("plot") == "简介"
    assert field_text("source:minnano") == "来源 minnano"
    for category in CATEGORIES:
        assert category_text(category) != category


def _group(version: DuplicateVersion, source: VersionSource) -> DuplicateGroup:
    member = DuplicateMember(1, "库", "/v/ABC-1.mp4", FileVersion(version, source))
    return DuplicateGroup("ABC-1", (member,))


def test_duplicate_alert_hides_default_version():
    plain = _group(DuplicateVersion.NORMAL, VersionSource.NONE)
    assert _describe(plain) == "ABC-1: [库] /v/ABC-1.mp4"
    cracked = _group(DuplicateVersion.CRACKED, VersionSource.FILENAME)
    assert _describe(cracked) == "ABC-1: [库] /v/ABC-1.mp4 (破解, 按文件名判)"
    assert _describe(cracked, english=True) == "ABC-1: [库] /v/ABC-1.mp4 (cracked, from file name)"


def test_gender_contradiction_text():
    a = Side(name="甲", snapshots={}, gender="female")
    b = Side(name="乙", snapshots={}, gender="male")
    assert gender_contradiction(a, b) == "性别不同 (甲: 女 / 乙: 男)"


@pytest.mark.parametrize(
    ("body", "message"),
    [({}, "至少填一个"), ({"number": "ABC-1", "legacy_nfo": True}, "需要填「媒体文件 ID」")],
)
def test_scrape_submission_errors_are_chinese(body: dict[str, object], message: str):
    with pytest.raises(ValueError, match=message):
        ScrapeRequest.model_validate(body)
