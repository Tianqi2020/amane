import { Box, Center, Group, Loader, Paper, Stack, Table, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  getConnectionsQueryKey,
  recheckConnectionMutation,
  startForumLoginMutation,
  startLoginWindowMutation,
} from "@/client/@tanstack/react-query.gen";
import type { ConnectionItem, ConnectionsResponse } from "@/client/types.gen";
import { useConnections } from "@/hooks/use-connections";
import { QueryError } from "@/components/common/query-error";
import { extractErrorCode, extractErrorMessage } from "@/lib/api-error";
import { notificationColor } from "@/lib/ui-colors";
import { levelColor, type ConnectionLevel } from "./connection-format";
import { type ConnectionActions, ConnectionRow, type ConnectionColumns } from "./connection-row";

const LEVELS: readonly ConnectionLevel[] = ["ok", "warn", "error", "off"];

function CountCard({ level, count }: { level: ConnectionLevel; count: number }) {
  const { t } = useTranslation("connections");
  return (
    <Paper withBorder radius="md" p="md" data-testid={`connection-count-${level}`}>
      <Group gap="md" wrap="nowrap">
        <Box
          w={14}
          h={14}
          style={{
            borderRadius: "50%",
            flexShrink: 0,
            background: `var(--mantine-color-${levelColor(level)}-6)`,
          }}
        />
        <Stack gap={0}>
          <Text fz={26} fw={700} lh={1.1}>
            {count}
          </Text>
          <Text size="sm" c="dimmed">
            {t(`counts.${level}`)}
          </Text>
        </Stack>
      </Group>
    </Paper>
  );
}

function Legend() {
  const { t } = useTranslation("connections");
  return (
    <Paper withBorder radius="md" p="md">
      <Stack gap="xs">
        {(["ok", "warn", "error"] as const).map((level) => (
          <Group key={level} gap="xs" wrap="nowrap" align="flex-start">
            <Box
              w={10}
              h={10}
              mt={5}
              style={{
                borderRadius: "50%",
                flexShrink: 0,
                background: `var(--mantine-color-${levelColor(level)}-6)`,
              }}
            />
            <Text size="sm">
              <Text span fw={600}>
                {t(`legend.${level}.title`)}
              </Text>
              {t("legend.sep")}
              {t(`legend.${level}.body`)}
            </Text>
          </Group>
        ))}
      </Stack>
    </Paper>
  );
}

function Section({
  title,
  note,
  columns,
  items,
  actions,
}: {
  title: string;
  note?: string;
  columns: ConnectionColumns;
  items: ConnectionItem[];
  actions: ConnectionActions;
}) {
  const { t } = useTranslation("connections");
  if (items.length === 0) return null;
  const headers =
    columns === "login"
      ? ["status", "site", "lastVerified", "cookieExpires", "requests", "note", "actions"]
      : columns === "key"
        ? ["status", "source", "lastVerified", "note", "actions"]
        : ["status", "service", "lastChecked", "note", "actions"];
  return (
    <Paper withBorder radius="md" p={0}>
      <Group justify="space-between" p="md" wrap="nowrap">
        <Text fw={600}>{title}</Text>
        {note && (
          <Text size="xs" c="dimmed">
            {note}
          </Text>
        )}
      </Group>
      <Table.ScrollContainer minWidth={columns === "login" ? 860 : 700}>
        <Table
          verticalSpacing="sm"
          highlightOnHover={false}
          data-testid={`connection-table-${columns}`}
        >
          <Table.Thead>
            <Table.Tr>
              <Table.Th w={36} />
              {headers.map((key) => (
                <Table.Th key={key} style={{ whiteSpace: "nowrap" }}>
                  {t(`columns.${key}` as never)}
                </Table.Th>
              ))}
            </Table.Tr>
          </Table.Thead>
          <Table.Tbody>
            {items.map((item) => (
              <ConnectionRow key={item.id} item={item} columns={columns} actions={actions} />
            ))}
          </Table.Tbody>
        </Table>
      </Table.ScrollContainer>
    </Paper>
  );
}

/**
 * 设置 › 账号与密钥 的状态表: 需要登录的站、需要密钥的来源、本机服务现在是否可用, 以及原因与处理入口. 判定全在后端, 这里只渲染.
 * 各行的账号 / 密钥表单由外面给 (`renderEditor`).
 */
export function ConnectionsPage({
  renderEditor,
  isTarget,
  nonce,
}: Pick<ConnectionActions, "renderEditor" | "isTarget" | "nonce">) {
  const { t } = useTranslation("connections");
  const queryClient = useQueryClient();
  const { data, isLoading, error, refetch } = useConnections();
  const [busyId, setBusyId] = useState<string | null>(null);

  const refresh = () => void queryClient.invalidateQueries({ queryKey: getConnectionsQueryKey() });

  const recheck = useMutation({
    ...recheckConnectionMutation(),
    onSuccess: (item) => {
      // 只替换这一行, 其余不动
      queryClient.setQueryData<ConnectionsResponse>(getConnectionsQueryKey(), (old) =>
        old ? { ...old, items: old.items.map((x) => (x.id === item.id ? item : x)) } : old,
      );
      refresh();
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("toast.checkFailed")),
        color: notificationColor("error"),
      }),
    onSettled: () => setBusyId(null),
  });

  const loginErrorMessage = (err: unknown): string => {
    const message = extractErrorMessage(err, t("toast.loginFailed"));
    if (message.includes("missing_credentials")) return t("toast.missingCredentials");
    // (fork) 账号停用的错误体只有 code.
    if (extractErrorCode(err) === "account_suspended" || message.includes("account_suspended"))
      return t("toast.suspended");
    if (message.includes("browser_busy")) return t("toast.browserBusy");
    if (message.includes("unknown_exit")) return t("toast.unknownExit"); // (fork)
    return message;
  };
  const onLoginDone = () => {
    notifications.show({ message: t("toast.loginOpened"), color: notificationColor("submitted") });
    refresh();
  };
  const siteLogin = useMutation({
    ...startLoginWindowMutation(),
    onSuccess: onLoginDone,
    onError: (err) =>
      notifications.show({ message: loginErrorMessage(err), color: notificationColor("error") }),
    onSettled: () => setBusyId(null),
  });
  const forumLogin = useMutation({
    ...startForumLoginMutation(),
    onSuccess: onLoginDone,
    onError: (err) =>
      notifications.show({ message: loginErrorMessage(err), color: notificationColor("error") }),
    onSettled: () => setBusyId(null),
  });

  const actions: ConnectionActions = {
    busyId,
    renderEditor,
    isTarget,
    nonce,
    onRecheck: (item: ConnectionItem) => {
      setBusyId(item.id);
      recheck.mutate({ path: { item_id: item.id } });
    },
    onLogin: (item: ConnectionItem) => {
      setBusyId(item.id);
      if (item.id.startsWith("forum:")) forumLogin.mutate({});
      else if (item.account == null) siteLogin.mutate({ path: { site: item.name } });
      else siteLogin.mutate({ path: { site: item.name }, query: { account: item.account } }); // (fork) 其他账号
    },
  };

  if (isLoading) {
    return (
      <Center py="xl">
        <Loader size="sm" />
      </Center>
    );
  }
  // 刷新失败时手头的旧数据照常列出, 错误摆在上面.
  const failure = (
    <QueryError title={t("loadError")} error={error} onRetry={() => void refetch()} />
  );
  if (!data) return failure;
  const group = (name: ConnectionItem["group"]) => data.items.filter((item) => item.group === name);
  return (
    <Stack gap="md" data-testid="connections-page">
      {error && failure}
      <Text size="sm" c="dimmed">
        {t("description")}
      </Text>
      <Box
        style={{
          display: "grid",
          gridTemplateColumns: "repeat(auto-fit, minmax(170px, 1fr))",
          gap: "var(--mantine-spacing-md)",
        }}
      >
        {LEVELS.map((level) => (
          <CountCard key={level} level={level} count={data.counts[level] ?? 0} />
        ))}
      </Box>
      <Legend />
      <Section
        title={t("sections.login.title")}
        note={t("sections.login.note")}
        columns="login"
        items={group("login")}
        actions={actions}
      />
      <Section
        title={t("sections.key.title")}
        note={t("sections.key.note")}
        columns="key"
        items={group("key")}
        actions={actions}
      />
      <Section
        title={t("sections.local.title")}
        columns="local"
        items={group("local")}
        actions={actions}
      />
    </Stack>
  );
}
