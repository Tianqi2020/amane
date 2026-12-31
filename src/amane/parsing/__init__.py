from .actor_name import (  # (fork)
    normalize_actor_name,
    split_actor_aliases,
    split_outside_brackets,
    strip_uncensored_marker,
)
from .duration import (
    MGS_RUNTIME_SITES,
    CopyFile,
    CopyGroup,
    DurationGap,
    DurationGapKind,
    DurationMismatch,
    bonus_runtime_hits,
    copy_group_key,
    copy_groups,
    duration_judgeable,
    explain_duration_gap,
    is_far_duration,
    judge_duration_group,
    matching_site_runtimes,
    mgs_bonus_minutes,
    mgs_runtime_sites,
)
from .file_info import (
    CONTENT_TYPE_VALUES,
    DEFINITION_VALUES,
    LEGACY_DEFINITIONS,
    MOSAIC_NATURE_VALUES,
    MOSAIC_VALUES,
    NFO_DEFINITION_LABELS,  # (fork)
    VR_TAGS,
    ContentType,
    FileInfo,
    FilePhase,
    FilePhaseSummary,
    Mosaic,
    MosaicNature,
    StereoFormat,  # (fork)
    SubtitleIndex,
    VideoSize,  # (fork)
    canonical_definition,
    definition_from_size,  # (fork)
    definition_from_vr_size,
    detect_cd,
    effective_definition,  # (fork)
    effective_mosaic,
    effective_stereo_format,
    extract_number,
    file_phase_from_path,
    frame_rate_label,  # (fork)
    guess_stereo_format,
    has_subtitle_in_dir,
    infer_content_type,
    is_amateur,
    is_protected_vr_spelling,  # (fork)
    is_subtitle_of,
    is_uncensored,
    is_vr,
    is_vr_tag,  # (fork)
    max_definition,
    media_file_info,  # (fork)
    mosaic_nature,
    nfo_definition_label,  # (fork)
    nominal_frame_rate,
    parse_file_info,
    shows_uncensored,
    split_number,
    summarize_file_phases,
)

__all__ = [
    "CONTENT_TYPE_VALUES",
    "DEFINITION_VALUES",
    "LEGACY_DEFINITIONS",
    "MGS_RUNTIME_SITES",  # (fork)
    "MOSAIC_NATURE_VALUES",
    "MOSAIC_VALUES",
    "NFO_DEFINITION_LABELS",  # (fork)
    "VR_TAGS",
    "ContentType",
    "CopyFile",  # (fork)
    "CopyGroup",
    "DurationGap",
    "DurationGapKind",
    "DurationMismatch",
    "FileInfo",
    "FilePhase",
    "FilePhaseSummary",
    "Mosaic",
    "MosaicNature",
    "StereoFormat",  # (fork)
    "SubtitleIndex",
    "VideoSize",  # (fork)
    "bonus_runtime_hits",
    "canonical_definition",
    "copy_group_key",  # (fork)
    "copy_groups",
    "definition_from_size",
    "definition_from_vr_size",
    "detect_cd",
    "duration_judgeable",  # (fork)
    "effective_definition",
    "effective_mosaic",
    "effective_stereo_format",
    "explain_duration_gap",
    "extract_number",
    "file_phase_from_path",
    "frame_rate_label",  # (fork)
    "guess_stereo_format",
    "has_subtitle_in_dir",
    "infer_content_type",
    "is_amateur",
    "is_far_duration",  # (fork)
    "is_protected_vr_spelling",
    "is_subtitle_of",
    "is_uncensored",
    "is_vr",
    "is_vr_tag",  # (fork)
    "judge_duration_group",
    "matching_site_runtimes",
    "max_definition",
    "media_file_info",  # (fork)
    "mgs_bonus_minutes",
    "mgs_runtime_sites",
    "mosaic_nature",
    "nfo_definition_label",  # (fork)
    "nominal_frame_rate",
    "normalize_actor_name",
    "parse_file_info",
    "shows_uncensored",
    "split_actor_aliases",
    "split_number",
    "split_outside_brackets",  # (fork)
    "strip_uncensored_marker",
    "summarize_file_phases",
]
