/**
 * (fork) 设置 › 账号与密钥: 所有账号、密码、密钥和它们现在能不能用都在这一页.
 * 上半部分是连接状态表 (connections-page.tsx), 展开一行就能改它的账号或密钥; 没有状态检查的放在下面「其他账号与密码」.
 * 表单取自登记表 `accounts` 页的块 (锚点见 ROW_BLOCKS / EXTRA_ROWS) 与各站的 site-credentials-form.tsx.
 */
import {
  Box,
  Button,
  Collapse,
  Divider,
  Group,
  Paper,
  Stack,
  Text,
  UnstyledButton,
} from "@mantine/core";
import { IconChevronDown, IconChevronRight } from "@tabler/icons-react";
import { useNavigate } from "@tanstack/react-router";
import { type ReactNode, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import type { ConnectionItem } from "@/client/types.gen";
import { LoginCard } from "@/components/cloud115/login-card";
import { useCloud115Status } from "@/components/cloud115/use-cloud115";
import { ConnectionsPage } from "@/components/connections/connections-page";
import { DiscardKeysCard } from "@/components/metadata/discard-keys-card";
import { focusWithin } from "./settings-focus";
import { SITE_CONFIG_PATH } from "./site-credential-keys";

/** 状态表里的行 (按后端给的名字) → 表单所在的块. 不在这里的是各站自己的账号 / 密钥. */
const ROW_BLOCKS: Readonly<Record<string, string>> = {
  x999x: "forumAccount",
  dmm_affiliate: "dmmAccount",
  llm: "llmAccount",
  r18dev: "r18Account",
  media_server: "mediaAccount",
};

/** 没有状态检查的账号与密码, 每个一行; 键是块锚点. */
const EXTRA_ROWS = [
  "cloud115Account",
  "agentAccount",
  "rulingAccount",
  "discardPasswords",
] as const;
type ExtraRow = (typeof EXTRA_ROWS)[number];

export interface AccountsPageProps {
  /** 按锚点渲染登记表里的块; 当前 schema 里没有该块时为 null. */
  renderBlock: (anchor: string) => ReactNode;
  /** 一个站的账号 / 密钥表单 (`account` 不为 null 时是那个其他账号的); 该站没有凭据字段时为 null. */
  renderSite: (site: string, account: string | null) => ReactNode;
  /** 地址指定的块锚点与设置路径. */
  anchor: string | null;
  focus: string | null;
  nonce: string;
}

function targetSite(focus: string | null): string | null {
  const rest = focusWithin(focus, SITE_CONFIG_PATH);
  return rest ? (rest.split(".")[0] ?? null) : null;
}

/** 搜索结果或链接指到某个其他账号时的账号名. */
function targetAccount(focus: string | null): string | null {
  const parts = focusWithin(focus, SITE_CONFIG_PATH)?.split(".") ?? [];
  return parts[1] === "accounts" ? (parts[2] ?? null) : null;
}

export function AccountsPage({ renderBlock, renderSite, anchor, focus, nonce }: AccountsPageProps) {
  const { t } = useTranslation("settings");
  const navigate = useNavigate();
  const site = targetSite(focus);
  const editorOf = (item: ConnectionItem): ReactNode => {
    const block = ROW_BLOCKS[item.name];
    if (block !== undefined) return renderBlock(block);
    if (item.group === "local") return null;
    const account = item.account ?? null;
    const form = renderSite(item.name, account);
    if (form === null || account !== null) return form;
    return (
      <Stack gap="xs" align="stretch">
        {form}
        <Group>
          <Button
            size="compact-xs"
            variant="subtle"
            onClick={() =>
              void navigate({
                to: "/settings",
                search: { section: "sites", field: `${SITE_CONFIG_PATH}.${item.name}` },
              })
            }
          >
            {t("accounts.siteSettings")}
          </Button>
        </Group>
      </Stack>
    );
  };
  const isTarget = (item: ConnectionItem): boolean => {
    const block = ROW_BLOCKS[item.name];
    if (block !== undefined) return block === anchor;
    return item.name === site && (item.account ?? null) === targetAccount(focus);
  };
  return (
    <Stack gap="md">
      <ConnectionsPage renderEditor={editorOf} isTarget={isTarget} nonce={nonce} />
      <Paper withBorder radius="md" p={0}>
        <Text fw={600} p="md">
          {t("accounts.others")}
        </Text>
        {EXTRA_ROWS.map((key) => {
          const editor = renderBlock(key);
          if (editor === null) return null;
          return (
            <ExtraAccountRow
              key={key}
              title={t(`layout.blocks.${key}`)}
              note={t(`accounts.notes.${key}`)}
              targeted={key === anchor}
              nonce={nonce}
              testId={`account-row-${key}`}
            >
              <ExtraCard row={key} />
              {editor}
            </ExtraAccountRow>
          );
        })}
        <Divider />
        <Group justify="space-between" p="md" wrap="nowrap">
          <Stack gap={0} style={{ minWidth: 0 }}>
            <Text size="sm" fw={600}>
              Surfshark
            </Text>
            <Text size="xs" c="dimmed">
              {t("accounts.notes.surfshark")}
            </Text>
          </Stack>
          <Button
            size="compact-xs"
            variant="default"
            style={{ flexShrink: 0 }}
            onClick={() =>
              void navigate({
                to: "/settings",
                search: { section: "network", block: "surfshark" },
              })
            }
          >
            {t("accounts.open")}
          </Button>
        </Group>
      </Paper>
    </Stack>
  );
}

/** 块表单之外, 这一行还要的状态与操作. */
function ExtraCard({ row }: { row: ExtraRow }) {
  if (row === "discardPasswords") return <DiscardKeysCard />;
  if (row === "cloud115Account") return <Cloud115Login />;
  return null;
}

/** 115 的登录状态与扫码、密码登录、退出, 和「115 网盘 › 概况」同一张卡片. */
function Cloud115Login() {
  const { data } = useCloud115Status();
  if (!data) return null;
  return (
    <LoginCard
      login={data.login ?? null}
      loginApp={data.login_app}
      passwordSaved={data.password_saved}
    />
  );
}

function ExtraAccountRow({
  title,
  note,
  targeted,
  nonce,
  testId,
  children,
}: {
  title: string;
  note: string;
  targeted: boolean;
  nonce: string;
  testId: string;
  children: ReactNode;
}) {
  const { t } = useTranslation("settings");
  const [open, setOpen] = useState(targeted);
  // 打开过就一直挂着: 收起不丢没保存的内容, 没打开的不请求接口.
  const [mounted, setMounted] = useState(targeted);
  const root = useRef<HTMLDivElement>(null);
  const toggle = () => {
    setMounted(true);
    setOpen((value) => !value);
  };
  // 又指了一次 (`nonce` 变了) 时重新展开.
  const target = targeted ? nonce : null;
  const [seenTarget, setSeenTarget] = useState(target);
  if (seenTarget !== target) {
    setSeenTarget(target);
    if (target !== null) {
      setMounted(true);
      setOpen(true);
    }
  }
  useEffect(() => {
    if (target !== null) root.current?.scrollIntoView({ block: "center" });
  }, [target]);
  return (
    <Box ref={root} data-testid={testId}>
      <Divider />
      <Group justify="space-between" p="md" wrap="nowrap">
        <UnstyledButton onClick={toggle} style={{ minWidth: 0, flex: 1 }}>
          <Group gap="xs" wrap="nowrap">
            {open ? <IconChevronDown size={16} /> : <IconChevronRight size={16} />}
            <Stack gap={0} style={{ minWidth: 0 }}>
              <Text size="sm" fw={600}>
                {title}
              </Text>
              <Text size="xs" c="dimmed">
                {note}
              </Text>
            </Stack>
          </Group>
        </UnstyledButton>
        <Button
          size="compact-xs"
          variant={open ? "filled" : "default"}
          aria-expanded={open}
          style={{ flexShrink: 0 }}
          onClick={toggle}
        >
          {t("accounts.edit")}
        </Button>
      </Group>
      {mounted && (
        <Collapse expanded={open}>
          <Stack gap="md" p="md" bg="var(--mantine-color-default-hover)">
            {children}
          </Stack>
        </Collapse>
      )}
    </Box>
  );
}
