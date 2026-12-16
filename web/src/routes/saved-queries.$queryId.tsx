import {
  Anchor,
  Badge,
  Box,
  Button,
  Code,
  Collapse,
  Group,
  ScrollArea,
  Stack,
  Table,
  Text,
  Title,
  UnstyledButton,
} from "@mantine/core";
import {
  IconChevronDown,
  IconChevronRight,
  IconDownload,
  IconExternalLink,
  IconPencil,
  IconTrash,
} from "@tabler/icons-react";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { createFileRoute, Link, stripSearchParams } from "@tanstack/react-router";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { z } from "zod";
import {
  batchSavedQueriesMutation,
  getSavedQueryOptions,
  getSavedQueryResultOptions,
  updateSavedQueryMutation,
} from "@/client/@tanstack/react-query.gen";
import { FormModal } from "@/components/common/form-modal";
import { SortableTh } from "@/components/common/sortable-th";
import { PageHeader } from "@/components/common/page-header";
import { ListPagination } from "@/components/common/list-pagination";
import { PageSizeSelect } from "@/components/common/page-size-select";
import {
  isSavedQueryFormDirty,
  isSavedQueryFormSubmittable,
  savedQueryFormFromResponse,
  savedQueryFormToUpdateBody,
  SavedQueryFormFields,
  type SavedQueryFormState,
} from "@/components/saved-query/saved-query-form";
import { confirm } from "@/lib/confirm";
import { extractErrorMessage } from "@/lib/api-error";
import { formatRelativeTime } from "@/lib/format-relative-time";
import {
  savedQueryBrowseHref,
  SAVED_QUERY_BADGE_COLOR,
  SAVED_QUERY_ENTITY_LABEL_KEY,
} from "@/lib/saved-query/display";
import { downloadSavedQueryResult } from "@/lib/saved-query/download";
import { useUrlSort } from "@/lib/url-state";
import { useUIStore } from "@/stores/ui";

const savedQuerySearchSchema = z.object({
  page: z.coerce.number().int().min(1).catch(1).default(1),
  /** (fork) 结果表的表头排序: 列名与方向 (列是动态的, 服务端按结果里的列校验); 默认顺序不写进地址. */
  sort: z.string().optional().catch(undefined),
  order: z.enum(["asc", "desc"]).optional().catch(undefined),
});

export const Route = createFileRoute("/saved-queries/$queryId")({
  validateSearch: savedQuerySearchSchema,
  search: { middlewares: [stripSearchParams({ page: 1 })] },
  component: SavedQueryDataPage,
});

function formatCell(value: unknown): string {
  if (value === null) return "NULL";
  if (typeof value === "string") return value;
  return String(value);
}

function SavedQueryDataPage() {
  const { queryId } = Route.useParams();
  const search = Route.useSearch();
  const navigate = Route.useNavigate();
  const qc = useQueryClient();
  const { t, i18n } = useTranslation(["savedQueries", "common"]);
  const [sqlOpen, setSqlOpen] = useState(false);
  const [editOpen, setEditOpen] = useState(false);
  const [editForm, setEditForm] = useState<SavedQueryFormState | null>(null);
  const pageSize = useUIStore((s) => s.pageSizes.savedQuery);

  const id = Number(queryId);
  const metaQuery = useQuery(getSavedQueryOptions({ path: { query_id: id } }));
  const resultQuery = useQuery({
    ...getSavedQueryResultOptions({
      path: { query_id: id },
      query: {
        offset: (search.page - 1) * pageSize,
        limit: pageSize,
        sort: search.sort,
        order: search.sort ? search.order : undefined,
      },
    }),
    enabled: metaQuery.isSuccess,
    placeholderData: (previous) => previous,
  });

  function invalidateQueries() {
    void qc.invalidateQueries({ queryKey: [{ _id: "getSavedQuery" }] });
    void qc.invalidateQueries({ queryKey: [{ _id: "getSavedQueryResult" }] });
    void qc.invalidateQueries({ queryKey: [{ _id: "listSavedQueries" }] });
  }

  function showError(err: unknown) {
    notifications.show({
      color: "red",
      message: extractErrorMessage(err, t("common:toast.operationFailed")),
    });
  }

  const updateMutation = useMutation({
    ...updateSavedQueryMutation(),
    onSuccess: () => {
      notifications.show({ color: "teal", message: t("updatedToast") });
      setEditOpen(false);
      invalidateQueries();
    },
    onError: showError,
  });
  const persistMutation = useMutation({
    ...batchSavedQueriesMutation(),
    onSuccess: () => {
      notifications.show({ color: "teal", message: t("persistedToast") });
      invalidateQueries();
    },
    onError: showError,
  });
  const deleteMutation = useMutation({
    ...batchSavedQueriesMutation(),
    onSuccess: async (result) => {
      if (result.affected === 0) {
        notifications.show({
          color: "yellow",
          message: t("deleteNothingToast", { missing: result.missing }),
        });
      } else {
        notifications.show({
          color: "teal",
          message: t("deletedToast", { count: result.affected }),
        });
      }
      await qc.invalidateQueries({ queryKey: [{ _id: "listSavedQueries" }] });
      await navigate({ to: "/saved-queries" });
    },
    onError: showError,
  });

  const query = metaQuery.data;
  const entity = query?.entity;
  const href = query != null ? savedQueryBrowseHref({ id, entity: query.entity }) : null;
  const total = resultQuery.data?.total ?? 0;
  const columns = resultQuery.data?.columns ?? [];
  const rows = resultQuery.data?.rows ?? [];
  const { sortBy, order, onSort } = useUrlSort<string>(columns);
  const totalPages = Math.max(1, Math.ceil(total / pageSize));
  const rangeStart = total === 0 ? 0 : (search.page - 1) * pageSize + 1;
  const rangeEnd = Math.min(total, search.page * pageSize);

  async function handleDelete() {
    const ok = await confirm({
      title: t("delete"),
      message: t("confirmDelete", { name: query?.name ?? `#${id}` }),
      confirmLabel: t("common:actions.delete"),
    });
    if (!ok) return;
    deleteMutation.mutate({ body: { action: "delete", ids: [id] } });
  }

  function openEdit() {
    if (query == null) return;
    setEditForm(savedQueryFormFromResponse(query));
    setEditOpen(true);
  }

  if (metaQuery.isLoading) {
    return <Text c="dimmed">{t("common:status.loading")}</Text>;
  }
  if (metaQuery.isError || query == null) {
    return (
      <Stack gap="sm">
        <Title order={2}>#{id}</Title>
        <Text c="dimmed">{t("dataPageNotFound")}</Text>
      </Stack>
    );
  }

  const editDirty =
    editForm != null &&
    isSavedQueryFormDirty(editForm, query) &&
    isSavedQueryFormSubmittable(editForm);

  return (
    <Stack gap="md" style={{ minWidth: 0 }}>
      {/* (fork) 界面统一: 页头用 PageHeader (面包屑 + 动作). */}
      <PageHeader
        breadcrumbs={[
          <Anchor key="list" component={Link} to="/saved-queries" size="sm">
            {t("title")}
          </Anchor>,
        ]}
        title={query.name}
        description={
          <Stack gap={6}>
            <Group gap={8}>
              <Badge size="sm" variant="light" color={SAVED_QUERY_BADGE_COLOR[query.entity]}>
                {t(SAVED_QUERY_ENTITY_LABEL_KEY[query.entity])}
              </Badge>
              {query.persisted && (
                <Badge size="sm" variant="outline" color="teal">
                  {t("persistedBadge")}
                </Badge>
              )}
              <Text size="xs" c="dimmed" ff="monospace">
                #{id}
              </Text>
              <Text size="xs" c="dimmed">
                {t("updatedAt", {
                  time: formatRelativeTime(query.updated_at, i18n.language, t("justNow")),
                })}
              </Text>
            </Group>
            {query.description.trim() !== "" && (
              <Text size="sm" c="dimmed" maw={720}>
                {query.description}
              </Text>
            )}
          </Stack>
        }
        actions={
          <>
            <Button variant="default" leftSection={<IconPencil size={16} />} onClick={openEdit}>
              {t("common:actions.edit")}
            </Button>
            {href != null && (
              <Button
                component="a"
                href={href}
                target="_blank"
                rel="noreferrer"
                variant="default"
                leftSection={<IconExternalLink size={16} />}
              >
                {entity === "actor" ? t("openActors") : t("openMeta")}
              </Button>
            )}
            {!query.persisted && (
              <Button
                variant="default"
                loading={persistMutation.isPending}
                onClick={() => persistMutation.mutate({ body: { action: "persist", ids: [id] } })}
              >
                {t("persist")}
              </Button>
            )}
            <Button
              variant="default"
              leftSection={<IconDownload size={16} />}
              onClick={() => void downloadSavedQueryResult(id, t("common:toast.operationFailed"))}
            >
              {t("download")}
            </Button>
            <Button
              variant="light"
              color="red"
              leftSection={<IconTrash size={16} />}
              loading={deleteMutation.isPending}
              onClick={() => void handleDelete()}
            >
              {t("delete")}
            </Button>
          </>
        }
      />

      <UnstyledButton onClick={() => setSqlOpen((v) => !v)} style={{ textAlign: "left" }}>
        <Group gap="xs" wrap="nowrap">
          <Box c="dimmed" style={{ display: "flex", lineHeight: 0 }}>
            {sqlOpen ? <IconChevronDown size={16} /> : <IconChevronRight size={16} />}
          </Box>
          <Text size="sm" c="dimmed" ff="monospace" lineClamp={1}>
            {query.sql}
          </Text>
        </Group>
      </UnstyledButton>
      <Collapse expanded={sqlOpen}>
        <Code
          block
          style={{
            maxHeight: 240,
            overflow: "auto",
            fontSize: 12,
            borderRadius: "var(--mantine-radius-sm)",
          }}
        >
          {query.sql}
        </Code>
      </Collapse>

      <Group justify="space-between" wrap="wrap">
        <Text size="sm" c="dimmed">
          {t("common:pagination.range", { start: rangeStart, end: rangeEnd, total })}
        </Text>
        <PageSizeSelect
          sizeKey="savedQuery"
          onChanged={() => void navigate({ search: (prev) => ({ ...prev, page: 1 }) })}
        />
      </Group>

      {resultQuery.isLoading ? (
        <Text c="dimmed">{t("common:status.loading")}</Text>
      ) : resultQuery.isError ? (
        <Text c="dimmed">{t("dataPageFailed")}</Text>
      ) : total === 0 ? (
        <Text c="dimmed">{t("dataPageEmpty")}</Text>
      ) : (
        <>
          <ScrollArea type="auto" offsetScrollbars>
            <Table
              stickyHeader
              striped
              highlightOnHover
              withTableBorder
              horizontalSpacing="xs"
              verticalSpacing="xs"
              style={{ tableLayout: "fixed", minWidth: 640 }}
            >
              <Table.Thead>
                <Table.Tr>
                  {columns.map((c) => (
                    <SortableTh
                      key={c}
                      field={c}
                      label={c}
                      sortBy={sortBy}
                      order={order}
                      onSort={onSort}
                    />
                  ))}
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {rows.map((row, i) => (
                  <Table.Tr key={i}>
                    {row.map((cell, j) => (
                      <Table.Td key={j} fz="sm">
                        <Text size="sm" truncate title={formatCell(cell)}>
                          {formatCell(cell)}
                        </Text>
                      </Table.Td>
                    ))}
                  </Table.Tr>
                ))}
              </Table.Tbody>
            </Table>
          </ScrollArea>
          {totalPages > 1 && (
            <Group justify="center">
              <ListPagination
                totalPages={totalPages}
                page={search.page}
                onChange={(page) => void navigate({ search: (prev) => ({ ...prev, page }) })}
              />
            </Group>
          )}
        </>
      )}

      <FormModal
        opened={editOpen}
        onClose={() => setEditOpen(false)}
        title={t("editPreset")}
        size="form"
        submitting={updateMutation.isPending}
        submitDisabled={!editDirty}
        onSubmit={() => {
          if (editForm == null) return;
          updateMutation.mutate({
            path: { query_id: id },
            body: savedQueryFormToUpdateBody(editForm, query),
          });
        }}
      >
        {editForm != null && (
          <SavedQueryFormFields value={editForm} onChange={setEditForm} entityEditable={false} />
        )}
      </FormModal>
    </Stack>
  );
}
