import {
  Badge,
  Button,
  Group,
  Modal,
  Pagination,
  Stack,
  Table,
  Text,
  TextInput,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import {
  IconCheck,
  IconLanguage,
  IconPencil,
  IconSearch,
  IconTagOff,
  IconTool,
  IconX,
} from "@tabler/icons-react";
import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  listTagTranslationsOptions,
  submitTaskMutation,
  updateTagTranslationMutation,
} from "@/client/@tanstack/react-query.gen";
import type { TagTranslationItem } from "@/client/types.gen";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";

const PAGE_SIZE = 20;

function TranslationRow({ item }: { item: TagTranslationItem }) {
  const { t } = useTranslation(["metadata", "common"]);
  const queryClient = useQueryClient();
  const [editing, setEditing] = useState(false);
  const [value, setValue] = useState(item.translated);

  const update = useMutation({
    ...updateTagTranslationMutation(),
    onSuccess: () => {
      setEditing(false);
      void queryClient.invalidateQueries({ queryKey: [{ _id: "listTagTranslations" }] });
      void queryClient.invalidateQueries({ queryKey: [{ _id: "listFacets" }] });
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });

  const trimmed = value.trim();
  const save = () => {
    if (trimmed === "" || trimmed === item.translated) {
      setEditing(false);
      return;
    }
    update.mutate({ path: { translation_id: item.id }, body: { translated: trimmed } });
  };

  return (
    <Table.Tr>
      <Table.Td>{item.source}</Table.Td>
      <Table.Td>
        {editing ? (
          <TextInput
            size="xs"
            value={value}
            autoFocus
            onChange={(e) => setValue(e.currentTarget.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") save();
              if (e.key === "Escape") setEditing(false);
            }}
          />
        ) : (
          item.translated
        )}
      </Table.Td>
      <Table.Td>
        <Badge variant="light" color={item.manual ? "blue" : "gray"}>
          {item.manual ? t("tagTranslation.manual") : t("tagTranslation.auto")}
        </Badge>
      </Table.Td>
      <Table.Td>
        {editing ? (
          <Group gap={4} wrap="nowrap">
            <HintedActionIcon
              label={t("common:actions.save")}
              variant="subtle"
              loading={update.isPending}
              disabled={trimmed === ""}
              onClick={save}
            >
              <IconCheck size={16} />
            </HintedActionIcon>
            <HintedActionIcon
              label={t("common:actions.cancel")}
              variant="subtle"
              color="gray"
              onClick={() => {
                setValue(item.translated);
                setEditing(false);
              }}
            >
              <IconX size={16} />
            </HintedActionIcon>
          </Group>
        ) : (
          <HintedActionIcon
            label={t("common:actions.edit")}
            variant="subtle"
            onClick={() => {
              setValue(item.translated);
              setEditing(true);
            }}
          >
            <IconPencil size={16} />
          </HintedActionIcon>
        )}
      </Table.Td>
    </Table.Tr>
  );
}

function RepairButton() {
  const { t } = useTranslation(["metadata", "common"]);
  const submit = useMutation({
    ...submitTaskMutation(),
    onSuccess: () =>
      notifications.show({ color: "blue", message: t("tagTranslation.repairSubmitted") }),
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });
  const run = async () => {
    const ok = await confirm({
      title: t("tagTranslation.repairTitle"),
      message: t("tagTranslation.repairBody"),
      confirmLabel: t("tagTranslation.repair"),
    });
    if (ok) submit.mutate({ body: { type: "tag_translation_repair", confirm_all: true } });
  };
  return (
    <Button
      variant="default"
      size="xs"
      leftSection={<IconTool size={14} />}
      loading={submit.isPending}
      onClick={() => void run()}
    >
      {t("tagTranslation.repair")}
    </Button>
  );
}

function NfoTagRepairButton() {
  const { t } = useTranslation(["metadata", "common"]);
  const submit = useMutation({
    ...submitTaskMutation(),
    onSuccess: () =>
      notifications.show({ color: "blue", message: t("tagTranslation.nfoRepairSubmitted") }),
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });
  const run = async () => {
    const ok = await confirm({
      title: t("tagTranslation.nfoRepairTitle"),
      message: t("tagTranslation.nfoRepairBody"),
      confirmLabel: t("tagTranslation.nfoRepair"),
    });
    if (ok) submit.mutate({ body: { type: "nfo_tag_repair", confirm_all: true } });
  };
  return (
    <Button
      variant="default"
      size="xs"
      leftSection={<IconTagOff size={14} />}
      loading={submit.isPending}
      onClick={() => void run()}
    >
      {t("tagTranslation.nfoRepair")}
    </Button>
  );
}

function LeftoverButtons() {
  const { t } = useTranslation(["metadata", "common"]);
  const onError = (err: unknown) =>
    notifications.show({
      message: extractErrorMessage(err, t("common:toast.operationFailed")),
      color: "red",
    });
  const dryRun = useMutation({
    ...submitTaskMutation(),
    onSuccess: () =>
      notifications.show({ color: "blue", message: t("tagTranslation.leftoverDryRunSubmitted") }),
    onError,
  });
  const submit = useMutation({
    ...submitTaskMutation(),
    onSuccess: () =>
      notifications.show({ color: "blue", message: t("tagTranslation.leftoverSubmitted") }),
    onError,
  });
  const run = async () => {
    const ok = await confirm({
      title: t("tagTranslation.leftoverTitle"),
      message: t("tagTranslation.leftoverBody"),
      confirmLabel: t("tagTranslation.leftover"),
    });
    if (ok) submit.mutate({ body: { type: "tag_translate_leftover", confirm_all: true } });
  };
  return (
    <>
      <Button
        variant="default"
        size="xs"
        loading={dryRun.isPending}
        onClick={() => dryRun.mutate({ body: { type: "tag_translate_leftover", dry_run: true } })}
      >
        {t("tagTranslation.leftoverDryRun")}
      </Button>
      <Button
        variant="default"
        size="xs"
        leftSection={<IconLanguage size={14} />}
        loading={submit.isPending}
        onClick={() => void run()}
      >
        {t("tagTranslation.leftover")}
      </Button>
    </>
  );
}

function TranslationTable() {
  const { t } = useTranslation(["metadata", "common"]);
  const [search, setSearch] = useState("");
  const [page, setPage] = useState(1);
  const { data, isLoading, isError, error } = useQuery({
    ...listTagTranslationsOptions({
      query: {
        search: search.trim() || undefined,
        offset: (page - 1) * PAGE_SIZE,
        limit: PAGE_SIZE,
      },
    }),
    placeholderData: keepPreviousData,
  });
  const total = data?.total ?? 0;

  return (
    <Stack gap="sm">
      <Text size="sm" c="dimmed">
        {t("tagTranslation.intro")}
      </Text>
      <Group justify="flex-end">
        <NfoTagRepairButton />
        <LeftoverButtons />
        <RepairButton />
      </Group>
      <TextInput
        value={search}
        onChange={(e) => {
          setSearch(e.currentTarget.value);
          setPage(1);
        }}
        placeholder={t("tagTranslation.searchPlaceholder")}
        leftSection={<IconSearch size={16} />}
      />
      <Table>
        <Table.Thead>
          <Table.Tr>
            <Table.Th>{t("tagTranslation.source")}</Table.Th>
            <Table.Th>{t("tagTranslation.translated")}</Table.Th>
            <Table.Th>{t("tagTranslation.origin")}</Table.Th>
            <Table.Th />
          </Table.Tr>
        </Table.Thead>
        <Table.Tbody>
          {(data?.items ?? []).map((item) => (
            <TranslationRow key={`${item.id}:${item.translated}`} item={item} />
          ))}
        </Table.Tbody>
      </Table>
      {isError && (
        <Text c="red" size="sm" ta="center" py="md">
          {extractErrorMessage(error, t("common:toast.operationFailed"))}
        </Text>
      )}
      {!isLoading && !isError && total === 0 && (
        <Text c="dimmed" size="sm" ta="center" py="md">
          {t("common:status.empty")}
        </Text>
      )}
      {total > PAGE_SIZE && (
        <Group justify="center">
          <Pagination total={Math.ceil(total / PAGE_SIZE)} value={page} onChange={setPage} />
        </Group>
      )}
      <Text size="xs" c="dimmed">
        {t("tagTranslation.retranslateNote")}{" "}
        <Link to="/meta">{t("tagTranslation.openMetadata")}</Link>
      </Text>
    </Stack>
  );
}

/** 标签译名表: 原文与译名一一对应, 译名可改; 改后库里的影片与 NFO 一并更新. */
export function TagTranslationButton() {
  const { t } = useTranslation("metadata");
  const [opened, setOpened] = useState(false);
  return (
    <>
      <Button
        variant="default"
        leftSection={<IconLanguage size={16} />}
        onClick={() => setOpened(true)}
      >
        {t("tagTranslation.open")}
      </Button>
      <Modal
        opened={opened}
        onClose={() => setOpened(false)}
        title={t("tagTranslation.title")}
        size="lg"
        centered
      >
        <TranslationTable />
      </Modal>
    </>
  );
}
