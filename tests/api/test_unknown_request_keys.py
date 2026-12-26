"""(fork) 写错键名不能被当成「没给」而清空数据或扩大范围: 这些请求体多余的键一律 422."""

import pytest
from pydantic import BaseModel, ValidationError

from amane.api.models.actors import ActorLocksRequest
from amane.api.models.cloud115_jobs import Cloud115UploadRequest
from amane.api.models.facet_dedup_reviews import FacetDedupBatchConfirmRequest
from amane.api.models.genres import GenreMappingRequest, GenreNameRequest
from amane.api.models.localized_names import LocalizedNameManualRequest
from amane.api.models.maintenance import OrphanCleanupRequest
from amane.api.models.metadata import MetadataLocksRequest
from amane.api.models.nfo_reviews import NfoReadjudicateRequest
from amane.api.models.review_suggestions import ReviewSuggestionBatchConfirmRequest
from amane.api.models.series_catalogs import SeriesSeenRequest, SeriesWorkKindRequest
from amane.api.models.task_groups import TaskGroupClearRequest

MODELS: tuple[type[BaseModel], ...] = (
    MetadataLocksRequest,
    ActorLocksRequest,
    GenreNameRequest,
    GenreMappingRequest,
    LocalizedNameManualRequest,
    SeriesWorkKindRequest,
    OrphanCleanupRequest,
    NfoReadjudicateRequest,
    TaskGroupClearRequest,
    SeriesSeenRequest,
    FacetDedupBatchConfirmRequest,
    ReviewSuggestionBatchConfirmRequest,
    Cloud115UploadRequest,
)


@pytest.mark.parametrize("model", MODELS, ids=lambda m: m.__name__)
def test_unknown_key_is_rejected(model: type[BaseModel]) -> None:
    with pytest.raises(ValidationError) as error:
        model.model_validate({"feilds": ["title"]})
    assert "extra_forbidden" in {e["type"] for e in error.value.errors()}
