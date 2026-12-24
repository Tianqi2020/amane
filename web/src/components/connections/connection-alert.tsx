import { Alert, Badge, Button, Group, Indicator, Text } from "@mantine/core";
import { IconPlugConnectedX } from "@tabler/icons-react";
import { useNavigate } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { useConnectionErrorCount, useConnections } from "@/hooks/use-connections";
import { toneColor } from "@/lib/ui-colors";

/** 顶栏提示: 有红色项时显示, 点击跳到 设置 › 账号与密钥; 窄屏只留图标. */
export function ConnectionAlertBadge() {
  const { t } = useTranslation("connections");
  const navigate = useNavigate();
  const count = useConnectionErrorCount();
  if (count === 0) return null;
  const open = () => void navigate({ to: "/settings", search: { section: "accounts" } });
  const label = t("alert.topbar", { count });
  return (
    <>
      <Badge
        component="button"
        type="button"
        color={toneColor("danger")}
        variant="light"
        size="lg"
        visibleFrom="md"
        style={{ cursor: "pointer", flexShrink: 0 }}
        leftSection={<IconPlugConnectedX size={14} />}
        onClick={open}
        data-testid="connection-alert-badge"
      >
        <Text span size="xs" fw={600}>
          {label}
        </Text>
      </Badge>
      <HintedActionIcon
        label={label}
        variant="light"
        color={toneColor("danger")}
        size="lg"
        hiddenFrom="md"
        onClick={open}
      >
        <IconPlugConnectedX size={18} />
      </HintedActionIcon>
    </>
  );
}

/** 侧栏「设置」与设置页「账号与密钥」右侧的红点: 有红色项时亮. */
export function ConnectionNavDot() {
  const count = useConnectionErrorCount();
  if (count === 0) return null;
  return (
    <Indicator
      color={toneColor("danger")}
      size={9}
      processing={false}
      position="middle-end"
      inline
      data-testid="connection-nav-dot"
    >
      <span style={{ display: "inline-block", width: 9, height: 9 }} />
    </Indicator>
  );
}

/** 任务页顶部的提示: 有站点 / 服务因登录或连接问题暂停时, 说明相关任务会停在队列里, 并指向 设置 › 账号与密钥. */
export function ConnectionTasksHint() {
  const { t } = useTranslation("connections");
  const navigate = useNavigate();
  const { data } = useConnections();
  const paused = (data?.items ?? []).filter((item) => item.level === "error" && item.paused);
  if (paused.length === 0) return null;
  const names = paused
    .map((item) => t(`name.${item.name}` as never, { defaultValue: item.name }))
    .join(t("alert.separator"));
  return (
    <Alert
      color={toneColor("danger")}
      variant="light"
      icon={<IconPlugConnectedX size={18} />}
      style={{ flexShrink: 0 }}
      data-testid="connection-tasks-hint"
    >
      <Group justify="space-between" gap="sm" wrap="wrap">
        <Text size="sm">{t("alert.tasksHint", { names })}</Text>
        <Button
          size="compact-xs"
          variant="light"
          color={toneColor("danger")}
          onClick={() => void navigate({ to: "/settings", search: { section: "accounts" } })}
        >
          {t("alert.tasksHintOpen")}
        </Button>
      </Group>
    </Alert>
  );
}
