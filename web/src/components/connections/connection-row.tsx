import { Badge, Box, Button, Collapse, Group, Progress, Stack, Table, Text } from "@mantine/core";
import { IconChevronDown, IconChevronRight } from "@tabler/icons-react";
import { useNavigate } from "@tanstack/react-router";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import type { ConnectionItem } from "@/client/types.gen";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { SiteCookiePanel } from "@/components/site-cookie/site-cookie-panel";
import { formatRelativeTime } from "@/lib/format-relative-time";
import { toneColor } from "@/lib/ui-colors";
import {
  daysLeft,
  formatDate,
  formatIsoDate,
  formatStamp,
  levelColor,
  settingsTarget,
} from "./connection-format";

export type ConnectionColumns = "login" | "key" | "local";

export interface ConnectionActions {
  busyId: string | null;
  onRecheck: (item: ConnectionItem) => void;
  onLogin: (item: ConnectionItem) => void;
}

/** 说明列用的参数: 把原因代码带的固定类别换成本地化文案, 时间戳换成本地时间. */
function useReasonParams(item: ConnectionItem): Record<string, string> {
  const { t } = useTranslation("connections");
  const params: Record<string, string> = { ...item.params };
  if (item.until != null) params.until = formatStamp(item.until);
  if (params.missing) params.missing = t(`missing.${params.missing}` as never);
  if (params.imported_at) params.imported_at = formatIsoDate(params.imported_at);
  return params;
}

function useAgo() {
  const { t, i18n } = useTranslation("connections");
  return (seconds: number | null | undefined): string =>
    seconds == null
      ? "—"
      : formatRelativeTime(new Date(seconds * 1000).toISOString(), i18n.language, t("justNow"));
}

function StatusCell({ item }: { item: ConnectionItem }) {
  const { t } = useTranslation("connections");
  return (
    <Group gap={8} wrap="nowrap">
      <Box
        w={10}
        h={10}
        style={{
          borderRadius: "50%",
          flexShrink: 0,
          background: `var(--mantine-color-${levelColor(item.level)}-6)`,
        }}
      />
      <Badge
        color={levelColor(item.level)}
        variant="light"
        size="sm"
        style={{ flexShrink: 0 }}
        styles={{ label: { overflow: "visible", textOverflow: "clip" } }}
      >
        {t(`badge.${item.code}` as never, { defaultValue: item.code })}
      </Badge>
    </Group>
  );
}

function NameCell({ item }: { item: ConnectionItem }) {
  const { t } = useTranslation("connections");
  const params = useReasonParams(item);
  const sub =
    item.group === "local"
      ? item.name === "llm" && !params.model
        ? t("sub.llmNone")
        : t(`sub.${item.name}` as never, { ...params, defaultValue: "" })
      : item.account_set
        ? t(item.cookie_set ? "sub.cookieSet" : "sub.accountSet")
        : t("sub.accountUnset");
  return (
    <Stack gap={0} style={{ minWidth: 0 }}>
      <Text size="sm" fw={600}>
        {t(`name.${item.name}` as never, { defaultValue: item.name })}
      </Text>
      <Text size="xs" c="dimmed">
        {sub}
      </Text>
    </Stack>
  );
}

function CookieExpiryCell({ item }: { item: ConnectionItem }) {
  const { t } = useTranslation("connections");
  if (item.cookie_expires_at == null) return <Text size="sm">—</Text>;
  const days = daysLeft(item.cookie_expires_at);
  return (
    <Stack gap={0}>
      <Text size="sm" c={days <= 7 ? toneColor("warning") : undefined} fw={days <= 7 ? 600 : 400}>
        {formatDate(item.cookie_expires_at)}
      </Text>
      {days <= 7 && (
        <Text size="xs" c={toneColor("warning")}>
          {t("daysLeft", { count: days })}
        </Text>
      )}
    </Stack>
  );
}

function RequestsCell({ item }: { item: ConnectionItem }) {
  if (item.requests_day == null) return <Text size="sm">—</Text>;
  const limit = item.requests_day_limit ?? null;
  const ratio = limit ? Math.min(100, (item.requests_day / limit) * 100) : 0;
  return (
    <Group gap={8} wrap="nowrap">
      {limit != null && (
        <Progress
          value={ratio}
          w={40}
          size="sm"
          color={ratio >= 90 ? toneColor("warning") : toneColor("success")}
        />
      )}
      <Text size="sm" style={{ whiteSpace: "nowrap" }}>
        {limit != null ? `${item.requests_day} / ${limit}` : item.requests_day}
      </Text>
    </Group>
  );
}

function ReasonCell({ item }: { item: ConnectionItem }) {
  const { t } = useTranslation("connections");
  const params = useReasonParams(item);
  const text = t(`reason.${item.code}` as never, { ...params, defaultValue: "" });
  if (!text) return <Text size="sm">—</Text>;
  const color =
    item.level === "error" ? toneColor("danger") : item.level === "warn" ? "yellow.9" : undefined;
  return (
    <Text size="sm" c={color} style={{ minWidth: 150 }}>
      {text}
    </Text>
  );
}

function ChecksPanel({ item }: { item: ConnectionItem }) {
  const { t } = useTranslation("connections");
  const checks = item.checks ?? [];
  return (
    <Stack gap={4}>
      <Text size="xs" fw={600} c="dimmed">
        {t("checks.title", { count: checks.length })}
      </Text>
      {checks.length === 0 && (
        <Text size="xs" c="dimmed">
          {t("checks.empty")}
        </Text>
      )}
      {checks.map((check, index) => (
        <Text size="xs" key={`${check.at}-${index}`}>
          {formatStamp(check.at)} · {t(`trigger.${check.trigger}` as never, { defaultValue: "" })}
          {" → "}
          {t(`state.${check.state}` as never, { defaultValue: check.state })}
          {check.detail ? (
            <Text span size="xs" c="dimmed">
              {` (${check.detail})`}
            </Text>
          ) : null}
        </Text>
      ))}
    </Stack>
  );
}

function ActionsCell({
  item,
  actions,
  expanded,
  onToggleImport,
}: {
  item: ConnectionItem;
  actions: ConnectionActions;
  expanded: boolean;
  onToggleImport: () => void;
}) {
  const { t } = useTranslation("connections");
  const navigate = useNavigate();
  const busy = actions.busyId === item.id;
  const goSettings = () => {
    const target = settingsTarget(item);
    void navigate({ to: "/settings", search: target });
  };
  return (
    <Group gap={6} wrap="wrap" style={{ minWidth: 110, maxWidth: 150 }}>
      {item.actions?.map((action) => {
        switch (action) {
          case "login":
          case "open_verify":
            return (
              <Button
                key={action}
                size="compact-xs"
                variant="light"
                color={item.level === "error" ? toneColor("danger") : undefined}
                loading={busy}
                onClick={() => actions.onLogin(item)}
              >
                {t(`action.${action}`)}
              </Button>
            );
          case "import_cookie":
            return (
              <Button
                key={action}
                size="compact-xs"
                variant={expanded ? "filled" : "default"}
                onClick={onToggleImport}
              >
                {t("action.import_cookie")}
              </Button>
            );
          case "test":
          case "recheck":
            return (
              <Button
                key={action}
                size="compact-xs"
                variant="default"
                loading={busy}
                onClick={() => actions.onRecheck(item)}
              >
                {t(`action.${action}`)}
              </Button>
            );
          case "fill_key":
          case "settings":
            return (
              <Button
                key={action}
                size="compact-xs"
                variant={action === "fill_key" ? "light" : "default"}
                onClick={goSettings}
              >
                {t(`action.${action}`)}
              </Button>
            );
          default:
            return null;
        }
      })}
    </Group>
  );
}

/** 一行: 状态点 + 徽标、名称、上次验证、(登录类) Cookie 到期与今日请求、说明、处理按钮; 可展开看最近几次检查. */
export function ConnectionRow({
  item,
  columns,
  actions,
}: {
  item: ConnectionItem;
  columns: ConnectionColumns;
  actions: ConnectionActions;
}) {
  const { t } = useTranslation("connections");
  const ago = useAgo();
  const [open, setOpen] = useState(false);
  const [showImport, setShowImport] = useState(false);
  const span = columns === "login" ? 8 : columns === "key" ? 6 : 5;
  const hasCookiePanel = columns === "login" && item.id.startsWith("site:");
  return (
    <>
      <Table.Tr data-testid={`connection-row-${item.id}`} data-level={item.level}>
        <Table.Td w={36} px={4}>
          <HintedActionIcon
            label={open ? t("collapse") : t("expand")}
            variant="subtle"
            color="gray"
            size="sm"
            onClick={() => setOpen((value) => !value)}
          >
            {open ? <IconChevronDown size={16} /> : <IconChevronRight size={16} />}
          </HintedActionIcon>
        </Table.Td>
        <Table.Td>
          <StatusCell item={item} />
        </Table.Td>
        <Table.Td>
          <NameCell item={item} />
        </Table.Td>
        <Table.Td>
          <Text size="sm">{ago(item.last_verified_at)}</Text>
        </Table.Td>
        {columns === "login" && (
          <>
            <Table.Td>
              <CookieExpiryCell item={item} />
            </Table.Td>
            <Table.Td>
              <RequestsCell item={item} />
            </Table.Td>
          </>
        )}
        <Table.Td>
          <ReasonCell item={item} />
        </Table.Td>
        <Table.Td>
          <ActionsCell
            item={item}
            actions={actions}
            expanded={showImport}
            onToggleImport={() => {
              setShowImport((value) => !value);
              setOpen(true);
            }}
          />
        </Table.Td>
      </Table.Tr>
      <Table.Tr style={{ display: open ? undefined : "none" }}>
        <Table.Td colSpan={span} p={0} style={{ borderTop: 0 }}>
          <Collapse expanded={open}>
            <Stack gap="sm" p="md" bg="var(--mantine-color-default-hover)">
              <ChecksPanel item={item} />
              {hasCookiePanel && showImport && <SiteCookiePanel site={item.name} />}
            </Stack>
          </Collapse>
        </Table.Td>
      </Table.Tr>
    </>
  );
}
