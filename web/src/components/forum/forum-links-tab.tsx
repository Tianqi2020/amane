import { Badge, Button, Group, Loader, Paper, Stack, Switch, Text, TextInput } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconCopy, IconPlus } from "@tabler/icons-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  addForumTrackingMutation,
  forumStatusQueryKey,
  listForumLinksOptions,
  listForumLinksQueryKey,
  listForumTrackingQueryKey,
  listTasksQueryKey,
} from "@/client/@tanstack/react-query.gen";
import type { ForumLinkGroup, ForumLinkItem, ForumSource } from "@/client/types.gen";
import { EmptyState } from "@/components/common/empty-state";
import { EnumToggle } from "@/components/common/enum-toggle";
import { ListPagination } from "@/components/common/list-pagination";
import { extractErrorMessage } from "@/lib/api-error";
import { copyText } from "@/lib/clipboard";
import { FORUM_SOURCES } from "@/lib/exhaustive-maps";
import { notificationColor } from "@/lib/ui-colors";
import { useUrlPage } from "@/lib/url-state";

const PAGE_SIZE = 20;

/** 按空格 / 逗号 / 顿号 / 换行切开用户输入的番号. */
function splitNumbers(text: string): string[] {
  return text
    .split(/[\s,，、;；]+/)
    .map((item) => item.trim())
    .filter((item) => item.length > 0);
}

export function ForumLinksTab() {
  const { t } = useTranslation(["forum", "common"]);
  const [page, setPage] = useUrlPage();
  const [sources, setSources] = useState<ForumSource[]>([]);
  const [firstOnly, setFirstOnly] = useState(false);
  const [number, setNumber] = useState("");
  const query = useQuery(
    listForumLinksOptions({
      query: {
        number: number.trim() || undefined,
        source: sources.length > 0 ? sources : undefined,
        first_only: firstOnly,
        limit: PAGE_SIZE,
        offset: (page - 1) * PAGE_SIZE,
      },
    }),
  );
  const data = query.data;
  const filtered = sources.length > 0 || firstOnly || number.trim().length > 0;
  const clearFilters = () => {
    setSources([]);
    setFirstOnly(false);
    setNumber("");
    setPage(1);
  };
  return (
    <Stack gap="md">
      <AddNumbers />
      <Group gap="sm" align="flex-end" wrap="wrap">
        <TextInput
          size="sm"
          label={t("forum:links.filter.number")}
          value={number}
          onChange={(event) => {
            setNumber(event.currentTarget.value);
            setPage(1);
          }}
        />
        <Stack gap={4}>
          <Text size="sm" fw={500}>
            {t("forum:links.filter.sources")}
          </Text>
          <EnumToggle
            multiple
            options={FORUM_SOURCES}
            value={sources}
            getLabel={(source) => t(`forum:links.source.${source}`)}
            onChange={(next) => {
              setSources(next);
              setPage(1);
            }}
            ariaLabel={t("forum:links.filter.sources")}
          />
        </Stack>
        <Switch
          label={t("forum:links.filter.firstOnly")}
          description={t("forum:links.filter.firstOnlyHint")}
          checked={firstOnly}
          onChange={(event) => {
            setFirstOnly(event.currentTarget.checked);
            setPage(1);
          }}
        />
      </Group>
      {query.isLoading && <Loader size="sm" />}
      {query.error && (
        <Text c="red" size="sm">
          {extractErrorMessage(query.error, t("common:status.error"))}
        </Text>
      )}
      {data && data.items.length === 0 && (
        <EmptyState
          variant={filtered ? "filtered" : "empty"}
          message={filtered ? undefined : t("forum:links.empty")}
          onClearFilters={clearFilters}
        />
      )}
      {data?.items.map((group) => (
        <GroupCard key={group.number} group={group} />
      ))}
      {data && (
        <ListPagination
          totalPages={Math.max(1, Math.ceil(data.total / PAGE_SIZE))}
          page={page}
          onChange={setPage}
        />
      )}
    </Stack>
  );
}

function AddNumbers() {
  const { t } = useTranslation("forum");
  const queryClient = useQueryClient();
  const [text, setText] = useState("");
  const add = useMutation({
    ...addForumTrackingMutation(),
    onSuccess: (result) => {
      const queued = result.task_id != null;
      notifications.show({
        message: t(queued ? "links.add.addedQueued" : "links.add.added", { count: result.added }),
        color: notificationColor(queued ? "submitted" : "success"),
      });
      setText("");
      void queryClient.invalidateQueries({ queryKey: listForumTrackingQueryKey() });
      void queryClient.invalidateQueries({ queryKey: listForumLinksQueryKey() });
      void queryClient.invalidateQueries({ queryKey: forumStatusQueryKey() });
      void queryClient.invalidateQueries({ queryKey: listTasksQueryKey() });
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("links.add.failed")),
        color: notificationColor("error"),
      }),
  });
  const numbers = splitNumbers(text);
  const submit = () => {
    if (numbers.length > 0) add.mutate({ body: { numbers, search_now: true } });
  };
  return (
    <Group gap="xs" align="flex-end" wrap="wrap">
      <TextInput
        size="sm"
        style={{ flex: "1 1 18rem" }}
        placeholder={t("links.add.placeholder")}
        value={text}
        onChange={(event) => setText(event.currentTarget.value)}
        onKeyDown={(event) => {
          if (event.key === "Enter") submit();
        }}
      />
      <Button
        size="sm"
        leftSection={<IconPlus size={16} />}
        loading={add.isPending}
        disabled={numbers.length === 0}
        onClick={submit}
      >
        {t("links.add.button")}
      </Button>
    </Group>
  );
}

function GroupCard({ group }: { group: ForumLinkGroup }) {
  return (
    <Paper withBorder radius="md" p="md">
      <Stack gap="xs">
        <Text fw={600}>{group.number}</Text>
        {group.links.map((link) => (
          <LinkRow key={link.id} link={link} />
        ))}
      </Stack>
    </Paper>
  );
}

function CopyButton({ text }: { text: string }) {
  const { t } = useTranslation("forum");
  return (
    <Button
      size="compact-xs"
      variant="light"
      leftSection={<IconCopy size={14} />}
      style={{ flexShrink: 0 }}
      onClick={() => {
        void copyText(text).then((ok) =>
          notifications.show({
            message: ok ? t("links.copied") : t("links.copyFailed"),
            color: notificationColor(ok ? "success" : "error"),
          }),
        );
      }}
    >
      {t("links.copy")}
    </Button>
  );
}

function LinkRow({ link }: { link: ForumLinkItem }) {
  const { t } = useTranslation("forum");
  const isQr = link.source === "baidu_qr";
  return (
    <Stack gap={4}>
      <Group gap="xs" wrap="nowrap" align="center">
        <Badge style={{ flexShrink: 0 }}>{t(`links.source.${link.source}`)}</Badge>
        {isQr ? (
          <Text size="xs" c="dimmed" style={{ minWidth: 0 }} truncate>
            {link.title ?? ""}
          </Text>
        ) : (
          <>
            <Text size="sm" style={{ minWidth: 0, flex: 1 }} truncate>
              {link.value}
            </Text>
            <CopyButton text={link.value} />
          </>
        )}
      </Group>
      {isQr && (
        <img
          src={`/api/forum/links/${link.id}/image`}
          alt={t("links.qrAlt")}
          style={{ maxWidth: 200, maxHeight: 200, objectFit: "contain", alignSelf: "flex-start" }}
        />
      )}
      {(link.extract_code || link.unzip_password) && (
        <Group gap="md" wrap="wrap">
          {link.extract_code && (
            <Group gap={4} wrap="nowrap">
              <Text size="xs" c="dimmed">
                {t("links.extractCode")}: {link.extract_code}
              </Text>
              <CopyButton text={link.extract_code} />
            </Group>
          )}
          {link.unzip_password && (
            <Group gap={4} wrap="nowrap">
              <Text size="xs" c="dimmed">
                {t("links.unzipPassword")}: {link.unzip_password}
              </Text>
              <CopyButton text={link.unzip_password} />
            </Group>
          )}
        </Group>
      )}
    </Stack>
  );
}
