import { Badge, Box, Button, Collapse, Group, Progress, Stack, Table, Text } from "@mantine/core";
import { IconChevronDown, IconChevronRight } from "@tabler/icons-react";
import { Fragment, type ReactNode, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import type { ConnectionItem } from "@/client/types.gen";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { SiteCookiePanel } from "@/components/site-cookie/site-cookie-panel";
import { formatRelativeTime } from "@/lib/format-relative-time";
import { toneColor } from "@/lib/ui-colors";
import { CopyUpdateButton } from "./upstream-update";
import { daysLeft, formatDate, formatIsoDate, formatStamp, levelColor } from "./connection-format";
import { useScrollToTarget } from "@/hooks/use-scroll-to-target"; // (fork)

export type ConnectionColumns = "login" | "key" | "local";

export interface ConnectionActions {
  busyId: string | null;
  onRecheck: (item: ConnectionItem) => void;
  onLogin: (item: ConnectionItem) => void;
  /** 这一项的账号 / 密钥表单, 展开行时显示; 没有可填的返回 null. */
  renderEditor?: (item: ConnectionItem) => ReactNode;
  /** 从链接或搜索结果指到这一项时直接展开它的表单; `nonce` 变了表示又指了一次. */
  isTarget?: (item: ConnectionItem) => boolean;
  nonce?: string;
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
      <Text size="sm" fw={600} style={{ whiteSpace: "nowrap" }}>
        {t(`name.${item.name}` as never, { defaultValue: item.name })}
        {item.account != null && ` · ${item.account}`}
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
  const soon = days <= (item.expiring_days ?? 0);
  return (
    <Stack gap={0}>
      <Text size="sm" c={soon ? toneColor("warning") : undefined} fw={soon ? 600 : 400}>
        {formatDate(item.cookie_expires_at)}
      </Text>
      {soon && (
        <Text size="xs" c={toneColor("warning")}>
          {t("daysLeft", { count: days })}
        </Text>
      )}
    </Stack>
  );
}

function RequestsCell({ item }: { item: ConnectionItem }) {
  const { t } = useTranslation("connections");
  if (item.requests_day == null) return <Text size="sm">—</Text>;
  const limit = item.requests_day_limit ?? null;
  // (fork) 账号站本该有每天上限, 没有时写明「不限」
  const unlimited = limit == null && (item.name === "javdb" || item.name === "javlibrary");
  const ratio = limit ? Math.min(100, (item.requests_day / limit) * 100) : 0;
  return (
    <Group gap={8} wrap="nowrap">
      {limit != null && (
        <Progress
          value={ratio}
          w={40}
          size="sm"
          color={
            ratio >= (item.budget_warn_ratio ?? 1) * 100
              ? toneColor("warning")
              : toneColor("success")
          }
        />
      )}
      <Text size="sm" style={{ whiteSpace: "nowrap" }}>
        {limit != null
          ? `${item.requests_day} / ${limit}`
          : unlimited
            ? `${item.requests_day} / ${t("unlimited")}`
            : item.requests_day}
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
  editing,
  onToggleEdit,
}: {
  item: ConnectionItem;
  actions: ConnectionActions;
  expanded: boolean;
  onToggleImport: () => void;
  editing: boolean;
  /** 没有表单可填时不给. */
  onToggleEdit?: () => void;
}) {
  const { t } = useTranslation("connections");
  const busy = actions.busyId === item.id;
  const unfilled = item.actions?.includes("fill_key") ?? false;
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
          case "copy_update": {
            const { current, latest, url } = item.params ?? {};
            if (!current || !latest || !url) return null;
            return (
              <Fragment key={action}>
                <CopyUpdateButton update={{ current, latest, url }} />
                <Button
                  component="a"
                  href={url}
                  target="_blank"
                  rel="noreferrer"
                  size="compact-xs"
                  variant="default"
                >
                  {t("upstream.notes")}
                </Button>
              </Fragment>
            );
          }
          // 「去填写」「去设置」就是展开这一行的表单, 统一放在最后.
          default:
            return null;
        }
      })}
      {onToggleEdit && (
        <Button
          size="compact-xs"
          variant={editing ? "filled" : unfilled ? "light" : "default"}
          aria-expanded={editing}
          onClick={onToggleEdit}
        >
          {t(unfilled ? "action.fill_key" : "action.edit")}
        </Button>
      )}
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
  const [showEditor, setShowEditor] = useState(false);
  const editor = actions.renderEditor?.(item) ?? null;
  // 打开过就一直挂着, 填了一半的内容还在; 没打开的不挂载.
  const [editorMounted, setEditorMounted] = useState(false);
  const root = useRef<HTMLTableRowElement>(null);
  // 又指了一次 (`nonce` 变了) 时重新展开.
  const target = actions.isTarget?.(item) === true ? (actions.nonce ?? "") : null;
  const [seenTarget, setSeenTarget] = useState<string | null>(null);
  if (seenTarget !== target) {
    setSeenTarget(target);
    if (target !== null) {
      setOpen(true);
      setShowEditor(true);
      setEditorMounted(true);
    }
  }
  useScrollToTarget(root, target); // (fork)
  const span = columns === "login" ? 8 : columns === "key" ? 6 : 5;
  const hasCookiePanel = columns === "login" && item.id.startsWith("site:");
  return (
    <>
      <Table.Tr ref={root} data-testid={`connection-row-${item.id}`} data-level={item.level}>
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
            editing={open && showEditor}
            onToggleEdit={
              editor === null
                ? undefined
                : () => {
                    setShowEditor(!(open && showEditor));
                    setEditorMounted(true);
                    setOpen(true);
                  }
            }
          />
        </Table.Td>
      </Table.Tr>
      <Table.Tr style={{ display: open ? undefined : "none" }}>
        <Table.Td colSpan={span} p={0} style={{ borderTop: 0 }}>
          <Collapse expanded={open}>
            <Stack gap="sm" p="md" bg="var(--mantine-color-default-hover)">
              <ChecksPanel item={item} />
              {hasCookiePanel && showImport && (
                <SiteCookiePanel site={item.name} account={item.account} />
              )}
              {editor !== null && editorMounted && (
                <Box style={{ display: showEditor ? undefined : "none", maxWidth: 760 }}>
                  {editor}
                </Box>
              )}
            </Stack>
          </Collapse>
        </Table.Td>
      </Table.Tr>
    </>
  );
}
