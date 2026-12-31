import {
  Anchor,
  Badge,
  Box,
  Button,
  Checkbox,
  Group,
  Menu,
  Stack,
  Table,
  Text,
  Tooltip,
  type MantineBreakpoint,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import {
  IconArrowBackUp,
  IconChevronDown,
  IconDots,
  IconFileImport,
  IconFolderDown,
  IconCube3dSphere,
  IconForms,
  IconRefresh,
  IconStar,
  IconTag,
  IconTrash,
} from "@tabler/icons-react";
import { useQueryClient } from "@tanstack/react-query";
import { type ReactNode, useState } from "react";
import { useTranslation } from "react-i18next";
import { listMediaQueryKey } from "@/client/@tanstack/react-query.gen";
import {
  batchDeleteMedia,
  batchRestoreNfo,
  batchSetStereoFormat,
  batchSubmitTasks,
  batchUpdateFileMarks,
  batchUpdateNfoRating,
  deleteMedia,
  submitTask,
  updateMedia,
  getLibrary,
} from "@/client/sdk.gen";
import type {
  ContentType,
  MediaFileResponse,
  MediaFileStatus,
  MediaSortField,
  NfoVersion,
  SortOrder,
} from "@/client/types.gen";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { FilePhaseBadges } from "@/components/media/file-phase-badges";
import { ListToolbar } from "@/components/common/list-toolbar";
import { SortableTh } from "@/components/common/sortable-th";
import { SelectionBar } from "@/components/common/selection-bar";
import { ScrapeOverrideDialog } from "./scrape-override-dialog";
import {
  ScrapePartItems,
  scrapeBody,
  scrapeSitesChoice,
  useScrapeSitesPicker,
  type ScrapeChoice,
} from "@/components/media/scrape-parts";
import { MediaDeleteDialog } from "./media-delete-dialog";
import { RestoreNfoDialog } from "./restore-nfo-dialog";
import { useIdSelection } from "@/hooks/use-id-selection";
import { useResettingState } from "@/hooks/use-resetting-state";
import { extractErrorMessage } from "@/lib/api-error";
import { localDate } from "@/lib/local-date";
import { notificationColor } from "@/lib/ui-colors";
import { confirm } from "@/lib/confirm";
import { confirmOrganize } from "./confirm-organize"; // (fork)
import { assertNever } from "@/lib/exhaustive";
import { MEDIA_FILE_STATUSES } from "@/lib/exhaustive-maps";
import { formatFileSize } from "@/lib/utils";
import { useUIStore } from "@/stores/ui";
import { formatVideoSpec, StereoCell, StereoMenuItems, type StereoChoice } from "./stereo-format";
import { buildFileMarksNotice } from "./file-marks-result";
import { buildNfoRatingNotice } from "./nfo-rating-result";
import classes from "./library-media-table.module.css";
import { invalidateTaskGroupQueries } from "@/lib/connection";
import { OriginLink } from "@/components/common/origin-link";
import { type PageChange } from "@/hooks/use-page-in-range"; // (fork)

function statusColor(status: MediaFileStatus): string {
  switch (status) {
    case "scraped":
      return "teal";
    case "failed":
      return "red";
    case "skip":
      return "gray";
    case "pending":
      return "yellow";
    default:
      return assertNever(status, "MediaFileStatus");
  }
}

/** library.path 前缀去除, 得到库内相对路径; 非该库路径时原样返回. */
function relativePath(libraryPath: string, path: string): string {
  if (path.startsWith(libraryPath)) {
    return path.slice(libraryPath.length).replace(/^\//, "");
  }
  return path;
}

interface DeleteMenuItemsProps {
  onDeleteRecord: () => void;
  onDeleteFiles: () => void;
  onDeleteWorkDir: () => void;
  disabled?: boolean;
}

/** 三个删除口径在批量与单行菜单里完全一致, 只在单行菜单里没有勾选量. */
function DeleteMenuItems({
  onDeleteRecord,
  onDeleteFiles,
  onDeleteWorkDir,
  disabled,
}: DeleteMenuItemsProps) {
  const { t } = useTranslation("library");
  return (
    <>
      <Menu.Item disabled={disabled} onClick={onDeleteRecord}>
        {t("cleanup.deleteRecord")}
      </Menu.Item>
      <Menu.Item disabled={disabled} onClick={onDeleteFiles}>
        {t("cleanup.deleteFiles")}
      </Menu.Item>
      <Menu.Item disabled={disabled} onClick={onDeleteWorkDir}>
        {t("cleanup.deleteWorkDir")}
      </Menu.Item>
    </>
  );
}

const SORTABLE_COLUMNS = [
  "path",
  "status",
  "size",
  "updated_at",
] as const satisfies readonly MediaSortField[];

type SortableColumn = (typeof SORTABLE_COLUMNS)[number];

const COLUMN_I18N_KEY = {
  path: "path",
  status: "status",
  size: "size",
  updated_at: "updated",
} as const satisfies Record<SortableColumn, string>;

const COLUMN_WIDTH: Record<SortableColumn, number | undefined> = {
  path: undefined,
  status: 110,
  size: 90,
  updated_at: 110,
};

const CELL_OVERFLOW = { overflow: "hidden", maxWidth: 0 } as const;

/**
 * 各列的隐藏断点: 可见列宽之和超出容器时表格横向滚动, 路径列随之移出首屏.
 * 该映射同时决定表头与单元格的显隐, 任一处缺失即列错位.
 */
const COLUMN_VISIBLE_FROM: Partial<Record<SortableColumn, MantineBreakpoint>> = {
  size: "sm",
  updated_at: "sm",
};

/** 元数据列不可排序, 与 size / updated 同在 sm 以下隐藏. */
const METADATA_VISIBLE_FROM: MantineBreakpoint = "sm";

export interface LibraryMediaTableProps {
  libraryId: number;
  libraryPath: string;
  items: MediaFileResponse[];
  isLoading: boolean;
  total: number;
  page: number;
  sortBy: MediaSortField | undefined;
  order: SortOrder | undefined;
  /** 可见集合的标识; 变化时清空多选. 见 useIdSelection. */
  selectionScope: string;
  /** (fork) 当前的状态筛选; 「选全部」时批量刮削按它派 REFRESH(scan=[], scrape=[status]). */
  statusFilter?: MediaFileStatus;
  /** (fork) 有搜索词时服务端无法按词批量刮削, 不提供「选全部」. */
  searchActive?: boolean;
  onPageChange: PageChange;
  onSort: (field: MediaSortField) => void;
  trailing?: ReactNode;
}

export function LibraryMediaTable({
  libraryId,
  libraryPath,
  items,
  isLoading,
  total,
  page,
  sortBy,
  order,
  selectionScope,
  statusFilter,
  searchActive = false,
  onPageChange,
  onSort,
  trailing,
}: LibraryMediaTableProps) {
  const { t } = useTranslation(["library", "common"]);
  const queryClient = useQueryClient();
  const limit = useUIStore((s) => s.pageSizes.libraryMedia);
  const {
    selected,
    selectedIds,
    toggleOne: toggleOneId,
    toggleAll: toggleAllIds,
    isAllSelected,
    clear: clearIds,
  } = useIdSelection(`${selectionScope}:${limit}`);
  // (fork) 「选全部匹配项」: 本页全选后可扩到当前筛选下的全部文件; 勾选变化 / 翻页 / 筛选变化即退出.
  const [allMatching, setAllMatching] = useResettingState(
    () => false,
    `${selectionScope}:${limit}`,
  );
  function clear() {
    setAllMatching(false);
    clearIds();
  }
  function toggleOne(id: number) {
    setAllMatching(false);
    toggleOneId(id);
  }
  function toggleAll(ids: readonly number[]) {
    setAllMatching(false);
    toggleAllIds(ids);
  }
  const [batchScraping, setBatchScraping] = useState(false);
  const sitesPicker = useScrapeSitesPicker();
  const [batchOrganizing, setBatchOrganizing] = useState(false);
  const [batchDeleting, setBatchDeleting] = useState(false);
  const [batchImporting, setBatchImporting] = useState(false);
  const [batchRestoring, setBatchRestoring] = useState(false);
  const [restoreIds, setRestoreIds] = useState<number[] | null>(null); // (fork)
  const [batchMarks, setBatchMarks] = useState(false);
  const [batchRating, setBatchRating] = useState(false);
  const [batchStereo, setBatchStereo] = useState(false);
  const [stereoSavingId, setStereoSavingId] = useState<number | null>(null);
  const [deleteTargets, setDeleteTargets] = useState<{ ids: number[]; workDir: boolean } | null>(
    null,
  );
  const [overrideTarget, setOverrideTarget] = useState<MediaFileResponse | null>(null);
  const [overrideSaving, setOverrideSaving] = useState(false);

  const invalidate = () => void queryClient.invalidateQueries({ queryKey: listMediaQueryKey() });

  /** (fork) 选全部匹配项时的批量刮削: 没有按筛选批量提交的接口, 用 REFRESH (scan 空集 = 不扫描) 按状态筛选派刮削. */
  async function handleScrapeAllMatching() {
    const ok = await confirm({
      title: t("batch.scrapeAllTitle"),
      message: t(statusFilter != null ? "batch.scrapeAllDesc" : "batch.scrapeAllDescAll", {
        total,
      }),
      confirmLabel: t("actions.batchScrape"),
      danger: false,
    });
    if (!ok) return;
    setBatchScraping(true);
    try {
      await submitTask({
        body: {
          type: "refresh",
          library_id: libraryId,
          scan: [],
          scrape: statusFilter != null ? [statusFilter] : [...MEDIA_FILE_STATUSES],
        },
        throwOnError: true,
      });
      invalidateTaskGroupQueries(queryClient);
      notifications.show({
        message: t("batch.scrapeAllStarted"),
        color: notificationColor("submitted"),
      });
      clear();
    } catch (err) {
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.batchScrapeFailed")),
        color: notificationColor("error"),
      });
    } finally {
      setBatchScraping(false);
    }
  }

  async function handleBatchScrape() {
    if (allMode) return handleScrapeAllMatching();
    const ids = selectedIds;
    setBatchScraping(true);
    try {
      const { data } = await batchSubmitTasks({
        body: { submissions: ids.map((id) => ({ type: "scrape", media_id: id })) },
        throwOnError: true,
      });
      invalidateTaskGroupQueries(queryClient);
      if (data.submitted > 0) {
        notifications.show({
          message: t("common:toast.batchScrapeStarted", { count: data.submitted }),
          color: "blue",
        });
      }
      if (data.missing > 0) {
        notifications.show({
          message: t("common:toast.batchScrapeFailed", { count: data.missing }),
          color: "red",
        });
      }
    } catch (err) {
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.batchScrapeFailed")),
        color: "red",
      });
    } finally {
      setBatchScraping(false);
    }
    clear();
  }

  /** 只重做一部分 / 只补指定站: 作用于本页勾选的行 (媒体文件); 不排自动整理. */
  async function handleBatchScrapeParts(choice: ScrapeChoice) {
    const ids = selectedIds;
    setBatchScraping(true);
    try {
      const { data } = await batchSubmitTasks({
        body: {
          submissions: ids.map((id) => ({
            type: "scrape",
            media_id: id,
            no_organize: true,
            ...scrapeBody(choice),
          })),
        },
        throwOnError: true,
      });
      invalidateTaskGroupQueries(queryClient);
      if (data.submitted > 0) {
        notifications.show({
          message: t("common:toast.batchScrapeStarted", { count: data.submitted }),
          color: notificationColor("submitted"),
        });
      }
      if (data.missing > 0) {
        notifications.show({
          message: t("common:toast.batchScrapeFailed", { count: data.missing }),
          color: notificationColor("error"),
        });
      }
    } catch (err) {
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.batchScrapeFailed")),
        color: notificationColor("error"),
      });
    } finally {
      setBatchScraping(false);
    }
    clear();
  }

  async function handleBatchOrganize() {
    const ids = selectedIds;
    // (fork) 整理挪的是真实文件: 先问. 库名取不到时用库目录.
    const found = await getLibrary({ path: { library_id: libraryId } }).catch(() => null);
    const name = found?.data?.name ?? libraryPath;
    if (!(await confirmOrganize(t, name, ids.length, "selected"))) return;
    setBatchOrganizing(true);
    try {
      await submitTask({
        body: { type: "organize", library_id: libraryId, media_file_ids: ids },
        throwOnError: true,
      });
      notifications.show({
        message: t("common:toast.organizeStarted"),
        color: "blue",
      });
      clear();
    } catch (err) {
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      });
    } finally {
      setBatchOrganizing(false);
    }
  }

  async function handleBatchLegacyImport() {
    const ids = selectedIds;
    setBatchImporting(true);
    try {
      const { data } = await batchSubmitTasks({
        body: {
          submissions: ids.map((id) => ({ type: "scrape", media_id: id, legacy_nfo: true })),
        },
        throwOnError: true,
      });
      invalidateTaskGroupQueries(queryClient);
      if (data.submitted > 0) {
        notifications.show({
          message: t("actions.legacyImportStarted", { num: data.submitted }),
          color: "blue",
        });
      }
      if (data.missing > 0) {
        notifications.show({
          message: t("common:toast.batchScrapeFailed", { count: data.missing }),
          color: "red",
        });
      }
    } catch (err) {
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      });
    } finally {
      setBatchImporting(false);
    }
    clear();
  }

  async function handleBatchRestoreNfo(ids: number[], version: NfoVersion) {
    setRestoreIds(null);
    setBatchRestoring(true);
    try {
      const { data } = await batchRestoreNfo({ body: { ids, version }, throwOnError: true });
      const parts: string[] = [];
      if (data.restored.length > 0) {
        parts.push(t("actions.restoreResult.restored", { num: data.restored.length }));
      }
      if (data.no_backup.length > 0) {
        parts.push(t("actions.restoreResult.noBackup", { num: data.no_backup.length }));
      }
      if (data.ambiguous.length > 0) {
        parts.push(t("actions.restoreResult.ambiguous", { num: data.ambiguous.length }));
      }
      if (data.failed.length > 0) {
        parts.push(t("actions.restoreResult.failed", { num: data.failed.length }));
      }
      if (data.missing.length > 0) {
        parts.push(t("actions.restoreResult.missing", { num: data.missing.length }));
      }
      const problem =
        data.no_backup.length + data.ambiguous.length + data.failed.length + data.missing.length >
        0;
      notifications.show({
        message: parts.join(", "),
        color: data.restored.length > 0 && !problem ? "teal" : "yellow",
      });
    } catch (err) {
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      });
    } finally {
      setBatchRestoring(false);
    }
    clear();
  }

  /** 重新检测文件标记并原地更新 NFO 标签与 poster / thumb 水印; 库忙时后端返回 409 与说明. */
  async function handleBatchUpdateFileMarks() {
    const ok = await confirm({
      title: t("actions.updateFileMarksTitle"),
      message: t("actions.updateFileMarksDesc", { num: selected.size }),
      confirmLabel: t("actions.updateFileMarks"),
      danger: false,
    });
    if (!ok) return;
    const ids = selectedIds;
    setBatchMarks(true);
    try {
      const { data } = await batchUpdateFileMarks({ body: { ids }, throwOnError: true });
      const { message, warn } = buildFileMarksNotice(data, t);
      notifications.show({
        message,
        color: warn ? "yellow" : "teal",
        autoClose: warn ? 15000 : 6000,
      });
      invalidate();
    } catch (err) {
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      });
    } finally {
      setBatchMarks(false);
    }
    clear();
  }

  /** 把 NFO 的 <rating> 校正为条目当前的生效分 (个人评分优先); 库忙时后端返回 409 与说明. */
  async function handleBatchUpdateNfoRating() {
    const ok = await confirm({
      title: t("actions.updateNfoRatingTitle"),
      message: t("actions.updateNfoRatingDesc", { num: selected.size }),
      confirmLabel: t("actions.updateNfoRating"),
      danger: false,
    });
    if (!ok) return;
    const ids = selectedIds;
    setBatchRating(true);
    try {
      const { data } = await batchUpdateNfoRating({ body: { ids }, throwOnError: true });
      const { message, warn } = buildNfoRatingNotice(data, t);
      notifications.show({
        message,
        color: warn ? "yellow" : "teal",
        autoClose: warn ? 15000 : 6000,
      });
      invalidate();
    } catch (err) {
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      });
    } finally {
      setBatchRating(false);
    }
    clear();
  }

  /** 批量设定 3D 格式; `null` = 清除手动值, 恢复自动. 一次请求, 完成后刷新列表. */
  async function handleBatchStereo(choice: StereoChoice) {
    const ids = selectedIds;
    setBatchStereo(true);
    try {
      const { data } = await batchSetStereoFormat({
        body: { ids, stereo_format: choice },
        throwOnError: true,
      });
      notifications.show({
        message:
          data.missing.length > 0
            ? t("stereo.batchResultMissing", {
                num: data.updated.length,
                missing: data.missing.length,
              })
            : t("stereo.batchResult", { num: data.updated.length }),
        color: data.missing.length > 0 ? "yellow" : "teal",
      });
      invalidate();
    } catch (err) {
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      });
    } finally {
      setBatchStereo(false);
    }
    clear();
  }

  /** 单行设定 3D 格式; `null` = 清除手动值 (PATCH 的 null 即清除). */
  async function handleStereoOne(mediaId: number, choice: StereoChoice) {
    setStereoSavingId(mediaId);
    try {
      await updateMedia({
        path: { media_id: mediaId },
        body: { stereo_format: choice },
        throwOnError: true,
      });
      invalidate();
    } catch (err) {
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      });
    } finally {
      setStereoSavingId(null);
    }
  }

  async function handleBatchDelete() {
    const ok = await confirm({
      title: t("batch.confirmDeleteTitle"),
      message: t("batch.confirmDeleteDesc", { count: selected.size }),
      confirmLabel: t("common:actions.delete"),
    });
    if (!ok) return;
    const ids = selectedIds;
    setBatchDeleting(true);
    try {
      const { data } = await batchDeleteMedia({ body: { ids }, throwOnError: true });
      if (data.deleted > 0) {
        notifications.show({ message: t("common:toast.mediaDeleted"), color: "teal" });
      }
      if (data.missing > 0) {
        notifications.show({
          message: t("cleanup.recordsMissing", { count: data.missing }),
          color: notificationColor("warning"),
        });
      }
    } catch (err) {
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      });
    } finally {
      setBatchDeleting(false);
    }
    clear();
    invalidate();
  }

  async function handleOverrideScrape(number: string, contentType: ContentType | undefined) {
    if (overrideTarget == null) return;
    setOverrideSaving(true);
    try {
      await submitTask({
        body: {
          type: "scrape",
          media_id: overrideTarget.id,
          number,
          ...(contentType != null ? { content_type: contentType } : {}),
        },
        throwOnError: true,
      });
      notifications.show({
        message: t("common:toast.scrapeStarted"),
        color: "blue",
      });
      setOverrideTarget(null);
    } catch (err) {
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      });
    } finally {
      setOverrideSaving(false);
    }
  }

  async function handleDeleteOne(mediaId: number) {
    const ok = await confirm({
      title: t("detail.confirmDeleteTitle"),
      message: t("detail.confirmDeleteDesc"),
      confirmLabel: t("common:actions.delete"),
    });
    if (!ok) return;
    try {
      // (fork) 不带 throwOnError 时请求失败不抛错, 会照样报「已删除」.
      await deleteMedia({ path: { media_id: mediaId }, throwOnError: true });
      notifications.show({ message: t("common:toast.mediaDeleted"), color: "teal" });
    } catch (err) {
      showFailure(err);
    }
    invalidate();
  }

  // (fork) 行内「刮削」: 请求失败如实提示.
  async function handleScrapeOne(mediaId: number) {
    try {
      await submitTask({ body: { type: "scrape", media_id: mediaId }, throwOnError: true });
      notifications.show({ message: t("common:toast.scrapeStarted"), color: "blue" });
    } catch (err) {
      showFailure(err);
    }
  }

  // (fork)
  function showFailure(err: unknown) {
    notifications.show({
      message: extractErrorMessage(err, t("common:toast.operationFailed")),
      color: notificationColor("error"),
    });
  }

  const totalPages = Math.max(1, Math.ceil(total / limit));
  const pageIds = items.map((i) => i.id);
  const allSelected = isAllSelected(pageIds);
  const allMode = allMatching && allSelected;
  const canSelectAll = allSelected && total > pageIds.length && !searchActive;
  // 按钮上显示将作用的件数: 选全部时是筛选下的总数, 否则是勾选数.
  const targetCount = allMode ? total : selected.size;
  const withCount = (label: string) => (targetCount > 0 ? `${label} (${targetCount})` : label);
  // 选全部时只有批量刮削有对应的批量入口; 其它 (整理 / 删除 / 恢复 NFO 等) 只能对本页勾选的行.
  const pageOnlyDisabled = selected.size === 0 || allMode;
  const effectiveSortBy = sortBy ?? "updated_at";
  const effectiveOrder = order ?? "desc";
  const busy =
    batchScraping ||
    batchOrganizing ||
    batchDeleting ||
    batchImporting ||
    batchRestoring ||
    batchMarks ||
    batchRating ||
    batchStereo;

  function openMediaDelete(ids: number[], includeWorkDir: boolean) {
    setDeleteTargets({ ids, workDir: includeWorkDir });
  }

  function handlePageChange(...args: Parameters<PageChange>) {
    clear();
    onPageChange(...args);
  }

  /** 「更多」菜单 (宽屏) 与窄屏操作菜单共用的次要批量动作; 全部只作用于本页勾选的行. */
  function renderMoreItems(disabled: boolean) {
    return (
      <>
        <Menu.Item
          leftSection={<IconFileImport size={14} />}
          disabled={disabled}
          onClick={() => void handleBatchLegacyImport()}
        >
          {t("actions.legacyImport")}
        </Menu.Item>
        <Menu.Item
          leftSection={<IconArrowBackUp size={14} />}
          disabled={disabled}
          onClick={() => setRestoreIds(selectedIds)}
        >
          {t("actions.restoreNfo")}
        </Menu.Item>
        <Menu.Item
          leftSection={<IconTag size={14} />}
          disabled={disabled}
          onClick={() => void handleBatchUpdateFileMarks()}
        >
          {t("actions.updateFileMarks")}
        </Menu.Item>
        <Menu.Item
          leftSection={<IconStar size={14} />}
          disabled={disabled}
          onClick={() => void handleBatchUpdateNfoRating()}
        >
          {t("actions.updateNfoRating")}
        </Menu.Item>
        <Menu.Sub>
          <Menu.Sub.Target>
            <Menu.Sub.Item leftSection={<IconRefresh size={14} />} disabled={disabled}>
              {t("common:actions.scrapePartsLabel")}
            </Menu.Sub.Item>
          </Menu.Sub.Target>
          <Menu.Sub.Dropdown>
            <ScrapePartItems
              onScrape={(choice) => void handleBatchScrapeParts(choice)}
              onPickSites={() =>
                sitesPicker.pick((sites) => void handleBatchScrapeParts(scrapeSitesChoice(sites)))
              }
            />
          </Menu.Sub.Dropdown>
        </Menu.Sub>
        <Menu.Sub>
          <Menu.Sub.Target>
            <Menu.Sub.Item leftSection={<IconCube3dSphere size={14} />} disabled={disabled}>
              {t("stereo.batch")}
            </Menu.Sub.Item>
          </Menu.Sub.Target>
          <Menu.Sub.Dropdown>
            <StereoMenuItems onPick={(choice) => void handleBatchStereo(choice)} />
          </Menu.Sub.Dropdown>
        </Menu.Sub>
        <Menu.Divider />
        <DeleteMenuItems
          disabled={disabled}
          onDeleteRecord={() => void handleBatchDelete()}
          onDeleteFiles={() => openMediaDelete(selectedIds, false)}
          onDeleteWorkDir={() => openMediaDelete(selectedIds, true)}
        />
      </>
    );
  }

  return (
    <ListToolbar
      totalPages={totalPages}
      page={page}
      onChange={handlePageChange}
      header={
        <Stack gap={4}>
          <SelectionBar count={targetCount}>
            {/* 次要动作收进「更多」; 窄屏三个批量按钮分成多行, 占用表体高度, sm 以下整组改由菜单提供. */}
            <Group gap="xs" wrap="wrap" visibleFrom="sm">
              <Button
                size="xs"
                variant="light"
                leftSection={<IconRefresh size={14} />}
                loading={busy}
                disabled={selected.size === 0}
                onClick={() => void handleBatchScrape()}
              >
                {withCount(t("actions.batchScrape"))}
              </Button>
              <Tooltip label={t("batch.pageOnly")} disabled={!allMode}>
                <Box component="span">
                  <Button
                    size="xs"
                    variant="light"
                    leftSection={<IconFolderDown size={14} />}
                    loading={busy}
                    disabled={pageOnlyDisabled}
                    onClick={() => void handleBatchOrganize()}
                  >
                    {withCount(t("actions.batchOrganize"))}
                  </Button>
                </Box>
              </Tooltip>
              <Tooltip label={t("batch.pageOnly")} disabled={!allMode}>
                <Box component="span">
                  <Menu position="bottom-start" withinPortal>
                    <Menu.Target>
                      <Button
                        size="xs"
                        variant="light"
                        rightSection={<IconChevronDown size={14} />}
                        loading={busy}
                        disabled={pageOnlyDisabled}
                      >
                        {withCount(t("batch.more"))}
                      </Button>
                    </Menu.Target>
                    <Menu.Dropdown>{renderMoreItems(busy)}</Menu.Dropdown>
                  </Menu>
                </Box>
              </Tooltip>
            </Group>
            <Box hiddenFrom="sm">
              <Menu position="bottom-start" withinPortal>
                <Menu.Target>
                  <Button size="xs" variant="light" loading={busy} disabled={selected.size === 0}>
                    {withCount(t("columns.actions"))}
                  </Button>
                </Menu.Target>
                <Menu.Dropdown>
                  <Menu.Item
                    leftSection={<IconRefresh size={14} />}
                    disabled={busy}
                    onClick={() => void handleBatchScrape()}
                  >
                    {t("actions.batchScrape")}
                  </Menu.Item>
                  <Menu.Item
                    leftSection={<IconFolderDown size={14} />}
                    disabled={busy || allMode}
                    onClick={() => void handleBatchOrganize()}
                  >
                    {t("actions.batchOrganize")}
                  </Menu.Item>
                  {renderMoreItems(busy || allMode)}
                </Menu.Dropdown>
              </Menu>
            </Box>
          </SelectionBar>
          {selected.size > 0 && canSelectAll && (
            <Text size="sm">
              {allMode
                ? t("batch.allSelected", { total })
                : t("batch.selectedPage", { num: pageIds.length })}{" "}
              <Anchor
                component="button"
                type="button"
                size="sm"
                onClick={() => (allMode ? clear() : setAllMatching(true))}
              >
                {allMode ? t("batch.clearSelection") : t("batch.selectAllMatching", { total })}
              </Anchor>
            </Text>
          )}
        </Stack>
      }
      trailing={trailing}
    >
      <Table
        stickyHeader
        highlightOnHover
        verticalSpacing="sm"
        layout="fixed"
        w="100%"
        className={classes.table}
      >
        <Table.Thead>
          <Table.Tr>
            <Table.Th w={40}>
              <Checkbox checked={allSelected} onChange={() => toggleAll(pageIds)} />
            </Table.Th>
            <Table.Th w={120} visibleFrom={METADATA_VISIBLE_FROM}>
              {t("columns.metadata")}
            </Table.Th>
            {SORTABLE_COLUMNS.map((field) => (
              <SortableTh
                key={field}
                field={field}
                label={t(`columns.${COLUMN_I18N_KEY[field]}`)}
                sortBy={effectiveSortBy}
                order={effectiveOrder}
                onSort={onSort}
                w={COLUMN_WIDTH[field]}
                visibleFrom={COLUMN_VISIBLE_FROM[field]}
              />
            ))}
            <Table.Th ta="right" className={classes.actionsColumn}>
              {t("columns.actions")}
            </Table.Th>
          </Table.Tr>
        </Table.Thead>
        <Table.Tbody>
          {items.map((item) => {
            const rel = relativePath(libraryPath, item.path);
            return (
              <Table.Tr
                key={item.id}
                bg={selected.has(item.id) ? "var(--mantine-color-blue-light)" : undefined}
              >
                <Table.Td>
                  <Checkbox checked={selected.has(item.id)} onChange={() => toggleOne(item.id)} />
                </Table.Td>
                <Table.Td style={CELL_OVERFLOW} visibleFrom={METADATA_VISIBLE_FROM}>
                  {item.metadata_id != null ? (
                    <OriginLink
                      kind="meta"
                      id={item.metadata_id}
                      style={{ textDecoration: "none", display: "block", overflow: "hidden" }}
                    >
                      <Text
                        component="span"
                        size="sm"
                        ff="monospace"
                        c="brand"
                        truncate
                        title={`#${item.metadata_id}`}
                      >
                        #{item.metadata_id}
                      </Text>
                    </OriginLink>
                  ) : (
                    <Text size="sm" c="dimmed">
                      —
                    </Text>
                  )}
                </Table.Td>
                <Table.Td style={CELL_OVERFLOW}>
                  <Stack gap={4}>
                    <Text size="sm" ff="monospace" truncate title={rel}>
                      {rel}
                    </Text>
                    <Group gap="xs" wrap="wrap">
                      <FilePhaseBadges phase={item} />
                      <StereoCell
                        item={item}
                        disabled={stereoSavingId === item.id}
                        onPick={(choice) => void handleStereoOne(item.id, choice)}
                      />
                      {formatVideoSpec(item) && (
                        <Text size="xs" c="dimmed" ff="monospace">
                          {formatVideoSpec(item)}
                        </Text>
                      )}
                    </Group>
                  </Stack>
                </Table.Td>
                <Table.Td style={CELL_OVERFLOW}>
                  <Badge size="sm" variant="light" color={statusColor(item.status)}>
                    {t(`filters.${item.status}`)}
                  </Badge>
                </Table.Td>
                <Table.Td style={CELL_OVERFLOW} visibleFrom={COLUMN_VISIBLE_FROM.size}>
                  <Text size="sm" truncate>
                    {formatFileSize(item.size)}
                  </Text>
                </Table.Td>
                <Table.Td style={CELL_OVERFLOW} visibleFrom={COLUMN_VISIBLE_FROM.updated_at}>
                  <Text size="sm" truncate>
                    {item.updated_at ? localDate(item.updated_at) : "—"}
                  </Text>
                </Table.Td>
                <Table.Td>
                  {/* 窄屏动作列只容得下一个按钮, 三个动作移入菜单. */}
                  <Group gap={4} justify="flex-end" wrap="nowrap" visibleFrom="sm">
                    <HintedActionIcon
                      variant="subtle"
                      label={t("actions.scrape")}
                      onClick={() => void handleScrapeOne(item.id)}
                    >
                      <IconRefresh size={16} />
                    </HintedActionIcon>
                    <HintedActionIcon
                      variant="subtle"
                      label={t("actions.scrapeWithNumber")}
                      onClick={() => setOverrideTarget(item)}
                    >
                      <IconForms size={16} />
                    </HintedActionIcon>
                    <Menu position="bottom-end" withinPortal>
                      <Menu.Target>
                        <HintedActionIcon
                          label={t("cleanup.deleteMenu")}
                          variant="subtle"
                          color="red"
                          size="sm"
                        >
                          <IconTrash size={16} />
                        </HintedActionIcon>
                      </Menu.Target>
                      <Menu.Dropdown>
                        <DeleteMenuItems
                          onDeleteRecord={() => void handleDeleteOne(item.id)}
                          onDeleteFiles={() => openMediaDelete([item.id], false)}
                          onDeleteWorkDir={() => openMediaDelete([item.id], true)}
                        />
                      </Menu.Dropdown>
                    </Menu>
                  </Group>
                  {/* Menu 不接受 visibleFrom / hiddenFrom, 显隐由外层 Box 承担. */}
                  <Box hiddenFrom="sm" style={{ display: "flex", justifyContent: "flex-end" }}>
                    <Menu position="bottom-end" withinPortal>
                      <Menu.Target>
                        <HintedActionIcon label={t("columns.actions")} size="sm" variant="subtle">
                          <IconDots size={14} />
                        </HintedActionIcon>
                      </Menu.Target>
                      <Menu.Dropdown>
                        <Menu.Item
                          leftSection={<IconRefresh size={14} />}
                          onClick={() => void handleScrapeOne(item.id)}
                        >
                          {t("actions.scrape")}
                        </Menu.Item>
                        <Menu.Item
                          leftSection={<IconForms size={14} />}
                          onClick={() => setOverrideTarget(item)}
                        >
                          {t("actions.scrapeWithNumber")}
                        </Menu.Item>
                        <Menu.Divider />
                        <DeleteMenuItems
                          onDeleteRecord={() => void handleDeleteOne(item.id)}
                          onDeleteFiles={() => openMediaDelete([item.id], false)}
                          onDeleteWorkDir={() => openMediaDelete([item.id], true)}
                        />
                      </Menu.Dropdown>
                    </Menu>
                  </Box>
                </Table.Td>
              </Table.Tr>
            );
          })}
        </Table.Tbody>
      </Table>

      {!isLoading && items.length === 0 && (
        <Text c="dimmed" size="sm" ta="center" py="xl">
          {t("empty")}
        </Text>
      )}
      {sitesPicker.modal}
      <ScrapeOverrideDialog
        target={overrideTarget}
        saving={overrideSaving}
        onClose={() => {
          if (!overrideSaving) setOverrideTarget(null);
        }}
        onSubmit={(number, contentType) => void handleOverrideScrape(number, contentType)}
      />
      <RestoreNfoDialog
        mediaFileIds={restoreIds ?? []}
        opened={restoreIds != null}
        onClose={() => setRestoreIds(null)}
        onConfirm={(version) => void handleBatchRestoreNfo(restoreIds ?? [], version)}
      />
      <MediaDeleteDialog
        libraryId={libraryId}
        mediaFileIds={deleteTargets?.ids ?? []}
        includeWorkDir={deleteTargets?.workDir ?? false}
        opened={deleteTargets !== null}
        onClose={() => setDeleteTargets(null)}
        onDeleted={() => {
          clear();
          invalidate();
        }}
      />
    </ListToolbar>
  );
}
