import {
  type Icon,
  IconArchive,
  IconArchiveOff,
  IconArrowBackUp,
  IconArrowMerge,
  IconArrowsDiagonal,
  IconBooks,
  IconCloudCog,
  IconCloudSearch,
  IconCloudUpload,
  IconDatabase,
  IconFileCheck,
  IconEraser,
  IconFileText,
  IconLanguage,
  IconFolder,
  IconGauge,
  IconRefresh,
  IconRepeat,
  IconReplace,
  IconSearch,
  IconSparkles,
  IconStack2,
  IconTagOff,
  IconTags,
  IconTrashX,
  IconUser,
  IconVideo,
  IconZoomExclamation,
} from "@tabler/icons-react";
import type {
  TaskChildStatusCounts,
  TaskListItem,
  TaskResponse,
  TaskStatus,
  TaskType,
} from "@/client/types.gen";
import { assertNever, exhaustiveRecord } from "@/lib/exhaustive";

/** 任务结果: 详情响应里按类型判别的联合; 用其字段类型, 避免依赖内联联合的名字. */
export type TaskResult = NonNullable<TaskResponse["result"]>;

/** 任务类型 → 图标; 与 TaskType 穷尽对应. */
export const TASK_ICONS: Record<TaskType, Icon> = exhaustiveRecord<TaskType>()({
  refresh: IconRefresh,
  organize: IconFolder,
  cleanup: IconEraser,
  scrape: IconSearch,
  upscale: IconArrowsDiagonal,
  r18_import: IconDatabase,
  r18_rollback: IconArrowBackUp,
  actor_scrape: IconUser,
  rescrape: IconRepeat,
  scan_invalid: IconZoomExclamation,
  delete: IconTrashX,
  legacy_cleanup: IconEraser,
  discard: IconArchive,
  discard_restore: IconArchiveOff,
  discard_movie_nfo: IconFileText,
  discard_data_pack: IconArchive,
  sources_backfill: IconDatabase,
  sources_pages_check: IconDatabase,
  lineage_backfill: IconDatabase,
  source_gap_scan: IconDatabase,
  outputs_check: IconFileCheck,
  outputs_stale_check: IconFileCheck,
  recompute: IconDatabase,
  semantic_index: IconSparkles,
  semantic_benchmark: IconGauge,
  actor_push: IconCloudUpload,
  test_mode_undo: IconArrowBackUp,
  series_refresh: IconBooks,
  facet_dedup: IconArrowMerge,
  facet_names_sync: IconLanguage,
  actor_dup_merge: IconArrowMerge,
  performer_flag_sync: IconDatabase,
  performer_flag_recompute: IconDatabase,
  compilation_sync: IconStack2,
  javlibrary_sync: IconDatabase,
  javlibrary_want: IconDatabase,
  forum_search: IconDatabase,
  nfo_field_sync: IconFileText,
  file_marks: IconFileText,
  nfo_tag_repair: IconTagOff,
  genre_canonicalize: IconTags,
  video_info_backfill: IconVideo,
  poster_upscale: IconArrowsDiagonal,
  tag_translation_repair: IconLanguage,
  tag_translate_leftover: IconLanguage,
  actor_overview_translate: IconLanguage,
  review_rejudge: IconArrowBackUp,
  name_localize: IconLanguage, // (fork)
  cloud115_scan: IconCloudSearch, // (fork)
  cloud115_apply: IconCloudCog, // (fork)
  transcode_replace: IconReplace, // (fork)
});

const EMPTY_CHILD_STATUS: Required<TaskChildStatusCounts> = {
  queued: 0,
  running: 0,
  done: 0,
  failed: 0,
  cancelled: 0, // (fork)
};

export function statusColor(status: TaskStatus): string {
  switch (status) {
    case "failed":
      return "red";
    case "done":
      return "teal";
    case "running":
      return "blue";
    case "queued":
      return "gray";
    default:
      return assertNever(status, "TaskStatus");
  }
}

/** (fork) 界面上显示的状态: 取消的任务 (库里是 failed) 显示「已取消」, 不当失败. */
export function shownStatus(
  task: Pick<TaskListItem, "status" | "cancelled">,
): TaskStatus | "cancelled" {
  return task.cancelled ? "cancelled" : task.status;
}

export function shownStatusColor(task: Pick<TaskListItem, "status" | "cancelled">): string {
  return task.cancelled ? "gray" : statusColor(task.status);
}

export function childCountOf(task: TaskListItem): number {
  return task.child_count ?? 0;
}

export function childStatusOf(task: TaskListItem): Required<TaskChildStatusCounts> {
  const s = task.child_status;
  if (s == null) return EMPTY_CHILD_STATUS;
  return {
    queued: s.queued ?? 0,
    running: s.running ?? 0,
    done: s.done ?? 0,
    failed: s.failed ?? 0,
    cancelled: s.cancelled ?? 0, // (fork)
  };
}
