from .cover_check import CoverKind, assess_cover
from .images import (
    CropRotation,
    allows_poster_crop,
    apply_cover_watermarks,
    apply_cover_watermarks_from_info,
    crop_box,
    crop_poster,
    format_crop_box_args,
    needs_upscale,
    probe_oriented_size,
    probe_size,
    rotated_size,
    should_crop_poster,
    validate_crop_box,
)
from .nfo import write_nfo
from .nfo_marks import FileMarksNfoOutcome, FileMarksNfoResult, PatchOutcome, TagRule, patch_nfo_file_marks, patch_tags
from .pipeline import MaterializedImages, manual_crop_image, materialize_images
from .resource_store import AcquireResult, ResourceStore, UpscaleOutcome, derived_locator

__all__ = [
    "AcquireResult",
    "CoverKind",
    "CropRotation",
    "FileMarksNfoOutcome",
    "FileMarksNfoResult",
    "MaterializedImages",
    "PatchOutcome",
    "ResourceStore",
    "TagRule",
    "UpscaleOutcome",
    "allows_poster_crop",
    "apply_cover_watermarks",
    "apply_cover_watermarks_from_info",
    "assess_cover",
    "crop_box",
    "crop_poster",
    "derived_locator",
    "format_crop_box_args",
    "manual_crop_image",
    "materialize_images",
    "needs_upscale",
    "patch_nfo_file_marks",
    "patch_tags",
    "probe_oriented_size",
    "probe_size",
    "rotated_size",
    "should_crop_poster",
    "validate_crop_box",
    "write_nfo",
]
