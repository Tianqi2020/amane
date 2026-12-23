import {
  Badge,
  Button,
  Checkbox,
  Group,
  Loader,
  SimpleGrid,
  Stack,
  Text,
  TextInput,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconPlus, IconSearch, IconTrash } from "@tabler/icons-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { createFileRoute } from "@tanstack/react-router";
import { z } from "zod";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  batchSavedQueriesMutation,
  createSavedQueryMutation,
  listSavedQueriesOptions,
  updateSavedQueryMutation,
} from "@/client/@tanstack/react-query.gen";
import type { SavedQueryEntity, SavedQueryResponse } from "@/client/types.gen";
import { AssistantTabs } from "@/components/agent/assistant-tabs"; // (fork)
import { EnumToggle } from "@/components/common/enum-toggle";
import { FormModal } from "@/components/common/form-modal";
import { PageHeader } from "@/components/common/page-header";
import { SavedQueryCard } from "@/components/saved-query/saved-query-card";
import {
  emptySavedQueryForm,
  isSavedQueryFormDirty,
  isSavedQueryFormSubmittable,
  savedQueryFormFromResponse,
  savedQueryFormToCreateBody,
  savedQueryFormToUpdateBody,
  SavedQueryFormFields,
  type SavedQueryFormState,
} from "@/components/saved-query/saved-query-form";
import { useIdSelection } from "@/hooks/use-id-selection";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";
import { SAVED_QUERY_ENTITIES } from "@/lib/exhaustive-maps";
import { SAVED_QUERY_ENTITY_LABEL_KEY } from "@/lib/saved-query/display";
import { downloadSavedQueryResult } from "@/lib/saved-query/download";

type EntityFilter = SavedQueryEntity | "all";

const ENTITY_FILTERS: readonly EntityFilter[] = ["all", ...SAVED_QUERY_ENTITIES];

const savedQueriesSearchSchema = z.object({
  /** (fork) 搜索词与实体筛选存进地址: 刷新 / 返回后还在. */
  q: z.union([z.string(), z.number()]).transform(String).optional().catch(undefined),
  entity: z.string().optional().catch(undefined),
});

export const Route = createFileRoute("/saved-queries/")({
  validateSearch: savedQueriesSearchSchema,
  component: SavedQueriesPage,
});

function SavedQueriesPage() {
  const { t } = useTranslation(["savedQueries", "common"]);
  const queryClient = useQueryClient();
  const navigate = Route.useNavigate();
  const urlSearch = Route.useSearch();
  const search = urlSearch.q ?? "";
  const entityFilter: EntityFilter = ENTITY_FILTERS.find((e) => e === urlSearch.entity) ?? "all";
  const setSearch = (value: string) =>
    void navigate({
      search: (prev) => ({ ...prev, q: value === "" ? undefined : value }),
      replace: true,
    });
  const setEntityFilter = (value: EntityFilter) =>
    void navigate({
      search: (prev) => ({ ...prev, entity: value === "all" ? undefined : value }),
      replace: true,
    });
  // 本页是纯前端过滤: 可见集合由搜索词与实体筛选决定, 变化时清空多选.
  const selection = useIdSelection(JSON.stringify({ search, entityFilter }));
  const [createOpen, setCreateOpen] = useState(false);
  const [createForm, setCreateForm] = useState<SavedQueryFormState>(emptySavedQueryForm);
  const [editing, setEditing] = useState<SavedQueryResponse | null>(null);
  const [editForm, setEditForm] = useState<SavedQueryFormState>(emptySavedQueryForm);

  // 本页只管理已保留的预设; 会话内的临时预设留在会话页查看.
  const listQuery = useQuery(listSavedQueriesOptions({ query: { persisted_only: true } }));
  const items = listQuery.data?.items ?? [];

  const needle = search.trim().toLowerCase();
  const visible = items.filter((query) => {
    if (entityFilter !== "all" && query.entity !== entityFilter) return false;
    if (needle === "") return true;
    return (
      query.name.toLowerCase().includes(needle) || query.description.toLowerCase().includes(needle)
    );
  });
  const visibleIds = visible.map((query) => query.id);
  const allVisibleSelected = selection.isAllSelected(visibleIds);

  function invalidateLists() {
    void queryClient.invalidateQueries({ queryKey: [{ _id: "listSavedQueries" }] });
  }

  function showError(err: unknown) {
    notifications.show({
      color: "red",
      message: extractErrorMessage(err, t("common:toast.operationFailed")),
    });
  }

  const createMutation = useMutation({
    ...createSavedQueryMutation(),
    onSuccess: (created) => {
      notifications.show({ color: "teal", message: t("createdToast") });
      setCreateOpen(false);
      setCreateForm(emptySavedQueryForm());
      invalidateLists();
      void navigate({
        to: "/saved-queries/$queryId",
        params: { queryId: String(created.id) },
      });
    },
    onError: showError,
  });
  const updateMutation = useMutation({
    ...updateSavedQueryMutation(),
    onSuccess: () => {
      notifications.show({ color: "teal", message: t("updatedToast") });
      setEditing(null);
      invalidateLists();
      void queryClient.invalidateQueries({ queryKey: [{ _id: "getSavedQuery" }] });
      void queryClient.invalidateQueries({ queryKey: [{ _id: "getSavedQueryResult" }] });
    },
    onError: showError,
  });
  const deleteMutation = useMutation({
    ...batchSavedQueriesMutation(),
    onSuccess: (result) => {
      if (result.affected === 0) {
        notifications.show({
          color: "yellow",
          message: t("deleteNothingToast", { missing: result.missing }),
        });
      } else if (result.missing > 0) {
        notifications.show({
          color: "teal",
          message: t("deletedPartialToast", { deleted: result.affected, missing: result.missing }),
        });
      } else {
        notifications.show({
          color: "teal",
          message: t("deletedToast", { count: result.affected }),
        });
      }
      selection.clear();
      invalidateLists();
    },
    onError: showError,
  });

  function submitCreate() {
    createMutation.mutate({ body: savedQueryFormToCreateBody(createForm) });
  }

  function submitEdit() {
    if (editing == null) return;
    updateMutation.mutate({
      path: { query_id: editing.id },
      body: savedQueryFormToUpdateBody(editForm, editing),
    });
  }

  async function handleDelete(query: SavedQueryResponse) {
    const ok = await confirm({
      title: t("delete"),
      message: t("confirmDelete", { name: query.name }),
      confirmLabel: t("common:actions.delete"),
    });
    if (!ok) return;
    deleteMutation.mutate({ body: { action: "delete", ids: [query.id] } });
  }

  async function handleBatchDelete() {
    const ids = selection.selectedIds;
    const ok = await confirm({
      title: t("delete"),
      message: t("confirmBatchDelete", { count: ids.length }),
      confirmLabel: t("common:actions.delete"),
    });
    if (!ok) return;
    deleteMutation.mutate({ body: { action: "delete", ids } });
  }

  const editDirty = editing != null && isSavedQueryFormDirty(editForm, editing);
  const createDisabled = !isSavedQueryFormSubmittable(createForm);
  const editDisabled = !editDirty || !isSavedQueryFormSubmittable(editForm);

  return (
    <Stack gap="md">
      {/* (fork) 界面统一: 标题区用 PageHeader, 去掉限宽. */}
      <PageHeader
        title={t("title")}
        actions={
          <Button
            leftSection={<IconPlus size={16} />}
            size="sm"
            onClick={() => setCreateOpen(true)}
          >
            {t("newPreset")}
          </Button>
        }
      />
      <AssistantTabs active="/saved-queries" /> {/* (fork) */}
      <TextInput
        value={search}
        onChange={(e) => setSearch(e.currentTarget.value)}
        placeholder={t("searchPlaceholder")}
        leftSection={<IconSearch size={16} />}
      />
      <Group gap="xs" wrap="wrap">
        <EnumToggle
          options={ENTITY_FILTERS}
          value={entityFilter}
          onChange={setEntityFilter}
          getLabel={(entity) =>
            entity === "all" ? t("filterAll") : t(SAVED_QUERY_ENTITY_LABEL_KEY[entity])
          }
        />
      </Group>
      <Group gap="sm" wrap="wrap" align="center">
        <Checkbox
          size="sm"
          checked={allVisibleSelected}
          indeterminate={!allVisibleSelected && selection.selectedIds.length > 0}
          disabled={visibleIds.length === 0}
          onChange={() => selection.toggleAll(visibleIds)}
          label={t("selectAll")}
        />
        {selection.selectedIds.length > 0 && (
          <>
            <Button
              size="compact-sm"
              color="red"
              variant="light"
              leftSection={<IconTrash size={14} />}
              loading={deleteMutation.isPending}
              onClick={() => void handleBatchDelete()}
            >
              {t("batchDelete")}
            </Button>
            <Badge size="sm" variant="light">
              {t("common:batch.selected", { count: selection.selectedIds.length })}
            </Badge>
          </>
        )}
      </Group>
      {listQuery.isPending && (
        <Group justify="center" py="xl">
          <Loader size="sm" />
        </Group>
      )}
      {listQuery.isError && (
        <Text c="red" size="sm">
          {t("loadFailed")}
        </Text>
      )}
      {!listQuery.isPending && !listQuery.isError && items.length === 0 && (
        <Text c="dimmed" size="sm" ta="center" py="xl">
          {t("empty")}
        </Text>
      )}
      {!listQuery.isPending && !listQuery.isError && items.length > 0 && visible.length === 0 && (
        <Text c="dimmed" size="sm" ta="center" py="xl">
          {t("emptyFiltered")}
        </Text>
      )}
      {visible.length > 0 && (
        <SimpleGrid cols={{ base: 1, sm: 2, lg: 3 }} spacing="md">
          {visible.map((query) => (
            <SavedQueryCard
              key={query.id}
              query={query}
              selected={selection.selected.has(query.id)}
              onToggleSelect={() => selection.toggleOne(query.id)}
              onDownload={() =>
                void downloadSavedQueryResult(query.id, t("common:toast.operationFailed"))
              }
              onEdit={() => {
                setEditing(query);
                setEditForm(savedQueryFormFromResponse(query));
              }}
              onDelete={() => void handleDelete(query)}
            />
          ))}
        </SimpleGrid>
      )}
      <FormModal
        opened={createOpen}
        onClose={() => setCreateOpen(false)}
        title={t("newPreset")}
        size="form"
        submitting={createMutation.isPending}
        submitDisabled={createDisabled}
        onSubmit={submitCreate}
      >
        <SavedQueryFormFields value={createForm} onChange={setCreateForm} entityEditable />
      </FormModal>
      <FormModal
        opened={editing != null}
        onClose={() => setEditing(null)}
        title={t("editPreset")}
        size="form"
        submitting={updateMutation.isPending}
        submitDisabled={editDisabled}
        onSubmit={submitEdit}
      >
        <SavedQueryFormFields value={editForm} onChange={setEditForm} entityEditable={false} />
      </FormModal>
    </Stack>
  );
}
