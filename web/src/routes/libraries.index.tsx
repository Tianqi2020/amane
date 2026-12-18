import { Anchor, Badge, Button, Group, Paper, Stack, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconFolders, IconPlus } from "@tabler/icons-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { createFileRoute, Link } from "@tanstack/react-router";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  createLibraryMutation,
  getConfigOptions,
  getPathTemplateSchemaOptions,
  listLibrariesOptions,
  listLibrariesQueryKey,
  updateLibraryMutation,
} from "@/client/@tanstack/react-query.gen";
import type { LibraryResponse } from "@/client/types.gen";
import { FormModal } from "@/components/common/form-modal";
import { PageHeader } from "@/components/common/page-header";
import { LibraryActionButtons } from "@/components/library/library-actions";
import {
  LIBRARY_AUTOMATION_BADGE_COLOR,
  emptyLibraryForm,
  libraryFormFromResponse,
  LibraryFormFields,
  libraryFormToCreateBody,
  libraryFormToUpdateBody,
  LibraryTemplateButtons,
  type LibraryFormState,
} from "@/components/library/library-form";
import { extractErrorMessage } from "@/lib/api-error";

export const Route = createFileRoute("/libraries/")({ component: LibrariesPage });

function LibraryCard({
  library,
  onEdit,
  onCopyConfig,
}: {
  library: LibraryResponse;
  onEdit: () => void;
  onCopyConfig: () => void;
}) {
  const { t } = useTranslation(["library", "common"]);

  return (
    <Paper withBorder radius="md" p="md">
      <Group justify="space-between" wrap="wrap" align="flex-start">
        <Group gap="sm" align="flex-start" style={{ minWidth: 0 }}>
          <IconFolders size={22} style={{ marginTop: 2, flexShrink: 0 }} />
          <div style={{ minWidth: 0 }}>
            <Group gap="xs">
              <Link
                to="/libraries/$libraryId"
                params={{ libraryId: String(library.id) }}
                style={{ textDecoration: "none" }}
              >
                <Anchor component="span" underline="hover" fw={600} c="inherit">
                  {library.name}
                </Anchor>
              </Link>
              <Badge
                size="xs"
                color={LIBRARY_AUTOMATION_BADGE_COLOR[library.automation]}
                variant="light"
              >
                {t(`automation.${library.automation}`)}
              </Badge>
              <Badge size="xs" variant="light">
                {library.recursive ? t("recursive") : t("nonRecursive")}
              </Badge>
            </Group>
            <Text size="xs" c="dimmed" ff="monospace" truncate="end">
              {library.path}
            </Text>
          </div>
        </Group>

        <LibraryActionButtons library={library} onConfigure={onEdit} onCopyConfig={onCopyConfig} />
      </Group>
    </Paper>
  );
}

function LibrariesPage() {
  const { t } = useTranslation(["library", "common"]);
  const queryClient = useQueryClient();
  const { data, isLoading } = useQuery(listLibrariesOptions());
  const { data: config } = useQuery(getConfigOptions());
  const { data: templateSchema } = useQuery(getPathTemplateSchemaOptions());
  /** 新建表单的初始值: 已保存的默认模板优先于 schema 默认. */
  const blankForm = () => emptyLibraryForm(templateSchema, config?.library_defaults);

  const [createOpen, setCreateOpen] = useState(false);
  const [createForm, setCreateForm] = useState<LibraryFormState>(blankForm());
  const [editing, setEditing] = useState<LibraryResponse | null>(null);
  const [editForm, setEditForm] = useState<LibraryFormState>(emptyLibraryForm());

  const invalidate = () =>
    void queryClient.invalidateQueries({ queryKey: listLibrariesQueryKey() });

  const createMutation = useMutation({
    ...createLibraryMutation(),
    onSuccess: () => {
      notifications.show({ message: t("common:toast.watchPathAdded"), color: "teal" });
      setCreateOpen(false);
      setCreateForm(blankForm());
      invalidate();
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });
  const updateMutation = useMutation({
    ...updateLibraryMutation(),
    onSuccess: () => {
      notifications.show({ message: t("common:toast.watchPathUpdated"), color: "teal" });
      setEditing(null);
      invalidate();
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });

  function openCreate(source?: LibraryResponse) {
    setCreateForm(
      source == null
        ? blankForm()
        : {
            ...libraryFormFromResponse(source),
            name: source.name ? t("common:copyName", { name: source.name }) : "",
          },
    );
    setCreateOpen(true);
  }

  function submitCreate() {
    createMutation.mutate({
      body: libraryFormToCreateBody(createForm),
    });
  }

  function submitEdit() {
    if (!editing) return;
    updateMutation.mutate({
      path: { library_id: editing.id },
      body: libraryFormToUpdateBody(editForm),
    });
  }

  return (
    <Stack gap="md">
      {/* (fork) 界面统一: 标题区用 PageHeader; 弹窗用 FormModal. */}
      <PageHeader
        title={t("title")}
        actions={
          <Button leftSection={<IconPlus size={16} />} size="sm" onClick={() => openCreate()}>
            {t("common:actions.add")}
          </Button>
        }
      />

      {!isLoading && (data?.items.length ?? 0) === 0 && (
        <Text c="dimmed" size="sm" ta="center" py="xl">
          {t("emptyList")}
        </Text>
      )}

      <Stack gap="sm">
        {(data?.items ?? []).map((lib) => (
          <LibraryCard
            key={lib.id}
            library={lib}
            onEdit={() => {
              setEditing(lib);
              setEditForm(libraryFormFromResponse(lib));
            }}
            onCopyConfig={() => openCreate(lib)}
          />
        ))}
      </Stack>

      <FormModal
        opened={createOpen}
        onClose={() => setCreateOpen(false)}
        title={t("common:actions.add")}
        onSubmit={submitCreate}
        submitting={createMutation.isPending}
        submitDisabled={!createForm.path.trim() || !createForm.video_template.trim()}
        footerStart={<LibraryTemplateButtons form={createForm} onChange={setCreateForm} />}
      >
        <LibraryFormFields value={createForm} onChange={setCreateForm} showCreateOnly />
      </FormModal>

      <FormModal
        opened={editing != null}
        onClose={() => setEditing(null)}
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
          libraryId={editing?.id}
        />
      </FormModal>
    </Stack>
  );
}
