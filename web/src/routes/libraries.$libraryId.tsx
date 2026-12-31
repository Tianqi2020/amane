import {
  Anchor,
  Badge,
  Collapse,
  Group,
  Select,
  Skeleton,
  Stack,
  Text,
  TextInput,
  Title,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconArrowLeft, IconFilter, IconSearch, IconX } from "@tabler/icons-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { createFileRoute, Link, stripSearchParams, useNavigate } from "@tanstack/react-router";
import { useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { z } from "zod";
import {
  listLibrariesOptions,
  listLibrariesQueryKey,
  listMediaOptions,
  updateLibraryMutation,
} from "@/client/@tanstack/react-query.gen";
import type { MediaFileStatus, MediaSortField } from "@/client/types.gen";
import { QueryError } from "@/components/common/query-error";
import { BrowsePageShell } from "@/components/common/browse-page-shell";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { FormModal } from "@/components/common/form-modal";
import { PageSizeSelect } from "@/components/common/page-size-select";
import { LibraryActionButtons, LibraryScanMenu } from "@/components/library/library-actions";
import {
  emptyLibraryForm,
  LibraryFormFields,
  libraryFormFromResponse,
  LibraryTemplateButtons,
  libraryFormToUpdateBody,
  type LibraryFormState,
} from "@/components/library/library-form";
import { LibraryMediaTable } from "@/components/library/library-media-table";
import { useSearchInput } from "@/hooks/use-search-input";
import { useNarrowViewport } from "@/hooks/use-narrow-viewport";
import { extractErrorMessage } from "@/lib/api-error";
import { isOneOf } from "@/lib/exhaustive";
import { MEDIA_FILE_STATUSES, MEDIA_SORT_FIELDS, SORT_ORDERS } from "@/lib/exhaustive-maps";
import { useUIStore } from "@/stores/ui";
import { EnumToggle } from "@/components/common/enum-toggle";
import { OriginCrumb } from "@/components/common/origin-crumb";
import { originSearchParam } from "@/lib/origin";

const STATUS_FILTER_VALUES = ["", ...MEDIA_FILE_STATUSES] as const;

const libraryDetailSearchSchema = z.object({
  q: z.string().optional(),
  status: z.enum(MEDIA_FILE_STATUSES).optional(),
  sort_by: z.enum(MEDIA_SORT_FIELDS).optional(),
  order: z.enum(SORT_ORDERS).optional(),
  page: z.coerce.number().int().min(1).catch(1).default(1),
  /** (fork) 从影片详情等页点进来时的来处, 返回链接指回那里. */
  from: originSearchParam,
});

export const Route = createFileRoute("/libraries/$libraryId")({
  validateSearch: libraryDetailSearchSchema,
  search: { middlewares: [stripSearchParams({ page: 1, sort_by: "updated_at", order: "desc" })] },
  component: LibraryDetailPage,
});

function BackLink({ from }: { from?: string }) {
  const { t } = useTranslation("library");
  if (from != null) {
    return <OriginCrumb from={from} fallbackTo="/libraries" fallbackLabel={t("backToList")} />;
  }
  return (
    <Link to="/libraries" style={{ textDecoration: "none" }}>
      <Anchor
        component="span"
        size="sm"
        c="dimmed"
        underline="hover"
        style={{ display: "inline-flex", alignItems: "center", gap: 4 }}
      >
        <IconArrowLeft size={14} />
        {t("backToList")}
      </Anchor>
    </Link>
  );
}

/** Select / URL 回传原始字符串; 校验后窄化回 MediaFileStatus, 空串/未知值视为"全部". */
function parseStatusFilter(value: string | null): MediaFileStatus | undefined {
  if (!value) return undefined;
  return isOneOf(MEDIA_FILE_STATUSES, value) ? value : undefined;
}

function LibraryDetailPage() {
  const { libraryId } = Route.useParams();
  const search = Route.useSearch();
  const routeNavigate = Route.useNavigate();
  const { t } = useTranslation(["library", "common"]);
  const navigate = useNavigate();
  const narrow = useNarrowViewport("md");
  const queryClient = useQueryClient();
  const listLimit = useUIStore((s) => s.pageSizes.libraryMedia);

  const id = Number(libraryId);
  const validId = Number.isInteger(id) && id > 0;

  const librariesQuery = useQuery({ ...listLibrariesOptions(), enabled: validId });
  const { data, isLoading } = librariesQuery;
  const library = data?.items.find((lib) => lib.id === id);

  const [editOpen, setEditOpen] = useState(false);
  const [editForm, setEditForm] = useState<LibraryFormState>(emptyLibraryForm());
  const [searchInput, setSearchInput] = useSearchInput(search.q);
  const [advancedOpen, setAdvancedOpen] = useState(false);
  const debounceRef = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);

  const offset = (search.page - 1) * listLimit;
  const mediaQuery = useQuery({
    ...listMediaOptions({
      query: {
        library_id: id,
        search: search.q || undefined,
        status: search.status,
        offset,
        limit: listLimit,
        sort_by: search.sort_by ?? "updated_at",
        order: search.order ?? "desc",
      },
    }),
    enabled: validId && library != null,
  });

  const updateMutation = useMutation({
    ...updateLibraryMutation(),
    onSuccess: () => {
      notifications.show({ message: t("common:toast.watchPathUpdated"), color: "teal" });
      setEditOpen(false);
      void queryClient.invalidateQueries({ queryKey: listLibrariesQueryKey() });
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });

  // 可见集合的标识: 须与列表请求的筛选参数保持一致.
  const selectionScope = JSON.stringify({
    library_id: id,
    q: search.q ?? "",
    status: search.status ?? "",
    sort_by: search.sort_by ?? "updated_at",
    order: search.order ?? "desc",
  });

  const total = mediaQuery.data?.total ?? 0;
  const hasStatusFilter = search.status != null;
  const statusOptions = useMemo(
    () => [
      { value: "", label: t("filters.all") },
      ...MEDIA_FILE_STATUSES.map((s) => ({ value: s, label: t(`filters.${s}`) })),
    ],
    [t],
  );

  function handleSearchChange(value: string) {
    setSearchInput(value);
    if (debounceRef.current) clearTimeout(debounceRef.current);
    debounceRef.current = setTimeout(() => {
      void routeNavigate({
        search: (prev) => ({ ...prev, q: value.trim() || undefined, page: 1 }),
      });
    }, 300);
  }

  function handleSort(field: MediaSortField) {
    void routeNavigate({
      search: (prev) => {
        if ((prev.sort_by ?? "updated_at") === field) {
          const nextOrder = (prev.order ?? "desc") === "asc" ? "desc" : "asc";
          return { ...prev, sort_by: field, order: nextOrder, page: 1 };
        }
        return {
          ...prev,
          sort_by: field,
          order:
            field === "size" || field === "created_at" || field === "updated_at" ? "desc" : "asc",
          page: 1,
        };
      },
    });
  }

  function setStatusFilter(value: string | null) {
    void routeNavigate({
      search: (prev) => ({ ...prev, status: parseStatusFilter(value), page: 1 }),
    });
  }

  if (!validId) {
    return (
      <Stack align="center" justify="center" mih="40vh" gap="xs">
        <Text fw={600}>{t("invalidId")}</Text>
        <BackLink from={search.from} />
      </Stack>
    );
  }

  // (fork) 读取失败不当成「未找到媒体库」.
  if (librariesQuery.isError && !library) {
    return (
      <QueryError error={librariesQuery.error} onRetry={() => void librariesQuery.refetch()} />
    );
  }

  if (!isLoading && !library) {
    return (
      <Stack align="center" justify="center" mih="40vh" gap="xs">
        <Text fw={600}>{t("notFound")}</Text>
        <BackLink from={search.from} />
      </Stack>
    );
  }

  if (!library) {
    return (
      <Stack gap="md">
        <Skeleton height={80} radius="md" />
        <Skeleton height={320} radius="md" />
      </Stack>
    );
  }

  function openEdit() {
    if (!library) return;
    setEditForm(libraryFormFromResponse(library));
    setEditOpen(true);
  }

  function submitEdit() {
    updateMutation.mutate({
      path: { library_id: id },
      body: libraryFormToUpdateBody(editForm),
    });
  }

  return (
    <>
      <BrowsePageShell
        fill
        title={
          <Stack gap={4}>
            <BackLink from={search.from} />
            <Title order={2}>{library.name}</Title>
            <Text size="xs" c="dimmed" ff="monospace" truncate="end">
              {library.path}
            </Text>
          </Stack>
        }
        // (fork) 库级操作图标放在标题区右侧 (窄屏进筛选抽屉), 不再挤在文件表的批量条里
        actions={
          <LibraryActionButtons
            library={library}
            onConfigure={openEdit}
            onDeleted={() => void navigate({ to: "/libraries" })}
            hideScan={narrow}
          />
        }
        // (fork) 窄屏扫描菜单留在标题区, 其余库级图标进筛选抽屉
        primaryAction={narrow ? <LibraryScanMenu library={library} /> : undefined}
        summary={
          <Text size="sm" c="dimmed">
            {t("common:pagination.totalItems", { count: total })}
          </Text>
        }
        search={
          <TextInput
            value={searchInput}
            onChange={(e) => handleSearchChange(e.currentTarget.value)}
            placeholder={t("searchPlaceholder")}
            leftSection={<IconSearch size={16} />}
            w="100%"
          />
        }
        extras={
          /* 窄屏的筛选在底部面板里常驻展开, 该开关只在宽屏有意义. */
          narrow ? null : (
            <HintedActionIcon
              variant={advancedOpen || hasStatusFilter ? "filled" : "default"}
              size={36}
              onClick={() => setAdvancedOpen((v) => !v)}
              label={t("filters.title")}
            >
              <IconFilter size={16} />
            </HintedActionIcon>
          )
        }
        pageSize={
          <PageSizeSelect
            sizeKey="libraryMedia"
            onChanged={() => void routeNavigate({ search: (prev) => ({ ...prev, page: 1 }) })}
          />
        }
        filterOpened={advancedOpen}
        onFilterOpenedChange={setAdvancedOpen}
        filterPanel={
          <Collapse expanded>
            {narrow ? (
              // 窄屏 SegmentedControl 宽度不足, 右侧选项被裁剪且无法滚动; 改用下拉完整列出.
              <Select
                size="sm"
                allowDeselect={false}
                value={search.status ?? ""}
                onChange={setStatusFilter}
                data={statusOptions}
                aria-label={t("filters.title")}
                comboboxProps={{ withinPortal: !narrow }}
              />
            ) : (
              <EnumToggle
                options={STATUS_FILTER_VALUES}
                value={search.status ?? ""}
                onChange={setStatusFilter}
                getLabel={(v) => (v === "" ? t("filters.all") : t(`filters.${v}`))}
              />
            )}
          </Collapse>
        }
      >
        {search.status != null && (
          <Group gap="xs">
            <Group gap={4} wrap="nowrap">
              <Badge variant="outline">{t(`filters.${search.status}`)}</Badge>
              <HintedActionIcon
                label={t("common:actions.clear")}
                size="sm"
                variant="subtle"
                color="gray"
                onClick={() => setStatusFilter("")}
              >
                <IconX size={14} />
              </HintedActionIcon>
            </Group>
          </Group>
        )}

        <LibraryMediaTable
          selectionScope={selectionScope}
          libraryId={library.id}
          libraryPath={library.path}
          items={mediaQuery.data?.items ?? []}
          isLoading={mediaQuery.isLoading}
          total={total}
          page={search.page}
          sortBy={search.sort_by}
          order={search.order}
          onPageChange={(page, options) =>
            void routeNavigate({ search: (prev) => ({ ...prev, page }), ...options })
          }
          onSort={handleSort}
          statusFilter={search.status}
          searchActive={Boolean(search.q)}
        />
      </BrowsePageShell>

      {/* (fork) 界面统一: 配置弹窗用 FormModal. */}
      <FormModal
        opened={editOpen}
        onClose={() => setEditOpen(false)}
        title={t("configureLibrary")}
        onSubmit={submitEdit}
        submitting={updateMutation.isPending}
        submitDisabled={!editForm.video_template.trim()}
        footerStart={<LibraryTemplateButtons form={editForm} onChange={setEditForm} />}
      >
        <LibraryFormFields
          value={editForm}
          onChange={setEditForm}
          showCreateOnly={false}
          libraryId={library.id}
        />
      </FormModal>
    </>
  );
}
