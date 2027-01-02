import {
  Accordion,
  Anchor,
  Badge,
  Button,
  Center,
  Group,
  Loader,
  Paper,
  Progress,
  SimpleGrid,
  Stack,
  Switch,
  Text,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconExternalLink, IconRefresh } from "@tabler/icons-react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import {
  checkDependenciesMutation,
  listDependenciesOptions,
  listDependenciesQueryKey,
  listDependencyUpdatesQueryKey,
  listPackagesOptions,
  runDependencyActionMutation,
} from "@/client/@tanstack/react-query.gen";
import type {
  AutoUpdatable,
  DependencyAction,
  DependencyRow,
  DependencyState,
} from "@/client/types.gen";
import { QueryError } from "@/components/common/query-error";
import { TabToolbar } from "@/components/common/tab-toolbar";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { useConfig, useUpdateConfig } from "@/hooks/use-config";
import { confirm } from "@/lib/confirm";
import { notificationColor, type StatusTone, toneColor } from "@/lib/ui-colors";
import { formatFileSize } from "@/lib/utils";

const IDLE_MS = 30_000;
const BUSY_MS = 1_500;

const STATE_TONE: Record<DependencyState, StatusTone> = {
  ready: "success",
  running: "success",
  stopped: "warning",
  missing: "neutral",
  broken: "danger",
};

/** 停止与重启会打断翻译, 退回会影响以后的自动更新: 先确认. */
const CONFIRM = {
  stop: { title: "confirm.stopTitle", body: "confirm.stopBody" },
  restart: { title: "confirm.restartTitle", body: "confirm.restartBody" },
  rollback: { title: "confirm.rollbackTitle", body: "confirm.rollbackBody" },
  start: null,
  install: null,
  update: null,
} as const satisfies Record<DependencyAction, { title: string; body: string } | null>;

function isWorking(row: DependencyRow): boolean {
  return row.operation != null && row.operation.finished_at == null;
}

export function DependencyStatus({ onOpenLog }: { onOpenLog: (name: string) => void }) {
  const { t, i18n } = useTranslation("dependencies");
  const queryClient = useQueryClient();
  const { data, error, isLoading, refetch } = useQuery({
    ...listDependenciesOptions(),
    refetchInterval: (query) => (query.state.data?.rows.some(isWorking) ? BUSY_MS : IDLE_MS),
  });
  const check = useAppMutation({
    mutationOptions: checkDependenciesMutation(),
    invalidates: [listDependencyUpdatesQueryKey()],
    onSuccess: (overview) => {
      queryClient.setQueryData(listDependenciesQueryKey(), overview);
      const count = overview.rows.filter((row) => row.newer && row.wanted).length;
      notifications.show({
        color: notificationColor("success"),
        message: count > 0 ? t("checkDone", { count }) : t("checkNone"),
      });
    },
  });

  if (isLoading) {
    return (
      <Center>
        <Loader size="sm" />
      </Center>
    );
  }
  // 刷新失败时手头的旧数据照常列出, 错误摆在上面.
  const failure = (
    <QueryError title={t("loadError")} error={error} onRetry={() => void refetch()} />
  );
  if (!data) return failure;

  const time = (value: string) =>
    new Date(value).toLocaleString(i18n.language, { dateStyle: "medium", timeStyle: "short" });
  const last = data.checked_at ? t("checked", { time: time(data.checked_at) }) : t("neverChecked");
  const next = !data.next_check_at
    ? t("checkOff")
    : data.due
      ? t("nextSoon")
      : t("next", { time: time(data.next_check_at) });
  const used = data.rows.filter((row) => row.wanted);
  const unused = data.rows.filter((row) => !row.wanted);
  const cards = (rows: DependencyRow[]) =>
    rows.map((row) => (
      <DependencyCard key={row.name} row={row} time={time} onOpenLog={onOpenLog} />
    ));

  return (
    <Stack gap="md">
      {error && failure}
      <TabToolbar
        start={
          <Text size="sm" c="dimmed">
            {last} · {next}
          </Text>
        }
        end={
          <Button
            size="sm"
            variant="default"
            leftSection={<IconRefresh size={16} />}
            loading={check.isPending}
            onClick={() => check.mutate({})}
          >
            {t("check")}
          </Button>
        }
      />
      {cards(used)}
      <Accordion variant="separated" multiple>
        {unused.length > 0 && (
          <Accordion.Item value="unused">
            <Accordion.Control>
              <Text size="sm">{t("unused", { total: unused.length })}</Text>
            </Accordion.Control>
            <Accordion.Panel>
              <Stack gap="sm">{cards(unused)}</Stack>
            </Accordion.Panel>
          </Accordion.Item>
        )}
        <PackagesItem />
      </Accordion>
    </Stack>
  );
}

function DependencyCard({
  row,
  time,
  onOpenLog,
}: {
  row: DependencyRow;
  time: (value: string) => string;
  onOpenLog: (name: string) => void;
}) {
  const { t } = useTranslation("dependencies");
  const run = useAppMutation({
    mutationOptions: runDependencyActionMutation(),
    invalidates: [listDependenciesQueryKey(), listDependencyUpdatesQueryKey()],
  });
  // 登记的程序由后端给出, 名称与说明按 id 取, 是动态键.
  const name = t(`items.${row.name}.name` as never, { defaultValue: row.name });
  const note = t(`items.${row.name}.note` as never, { defaultValue: "" });
  const { probe, check, operation } = row;
  const latest = row.newer ? (check?.latest ?? null) : null;
  const working = isWorking(row);
  const missing = probe.state === "missing" && row.kind === "managed";

  const start = async (action: DependencyAction) => {
    const question = CONFIRM[action];
    if (question) {
      const ok = await confirm({
        title: t(question.title, { name, version: probe.previous }),
        message: t(question.body),
        confirmLabel: t(`actionName.${action}`),
        danger: action !== "rollback",
      });
      if (!ok) return;
    }
    run.mutate({ path: { name: row.name, action } });
  };

  return (
    <Paper withBorder radius="md" p="md" data-dependency={row.name}>
      <Group justify="space-between" align="flex-start" gap="md" wrap="wrap">
        <Stack gap={4} style={{ flex: "1 1 320px", minWidth: 0 }}>
          <Group gap="xs">
            <Text fw={600}>{name}</Text>
            <Badge size="sm" variant="light" color={toneColor(STATE_TONE[probe.state])}>
              {missing ? t("missingManaged") : t(`state.${probe.state}`)}
            </Badge>
            {latest && (
              <Badge size="sm" variant="light" color={toneColor("progress")}>
                {t("newVersion", { version: latest })}
              </Badge>
            )}
          </Group>
          {note && (
            <Text size="sm" c="dimmed">
              {note}
            </Text>
          )}
          <Text size="xs" c="dimmed" style={{ wordBreak: "break-all" }}>
            {[
              probe.version && t("version", { value: probe.version }),
              probe.size != null && t("size", { value: formatFileSize(probe.size) }),
              probe.path,
            ]
              .filter(Boolean)
              .join(" · ")}
          </Text>
          {probe.detail && (
            <Text size="xs" c={probe.state === "broken" ? toneColor("danger") : "dimmed"}>
              {probe.detail}
            </Text>
          )}
          {check?.problem && (
            <Text size="xs" c={toneColor("danger")}>
              {t("checkProblem", { problem: check.problem })}
            </Text>
          )}
        </Stack>
        <Stack gap="xs" align="flex-end" ml="auto" style={{ flexShrink: 0, maxWidth: "100%" }}>
          <Group gap="xs" justify="flex-end">
            {(probe.actions ?? []).map((action) => (
              <Button
                key={action}
                size="xs"
                variant="light"
                color={action === "stop" ? toneColor("danger") : undefined}
                loading={run.isPending}
                onClick={() => void start(action)}
              >
                {t(`action.${action}`, { version: action === "update" ? latest : probe.previous })}
              </Button>
            ))}
            {latest && row.auto_update == null && row.kind !== "managed" && check?.url && (
              <Button
                component="a"
                href={check.url}
                target="_blank"
                rel="noreferrer"
                size="xs"
                variant="light"
                leftSection={<IconExternalLink size={14} />}
              >
                {t("openPage")}
              </Button>
            )}
            <Button size="xs" variant="subtle" onClick={() => onOpenLog(row.name)}>
              {t("openLog")}
            </Button>
          </Group>
          <Group gap="sm" justify="flex-end">
            {latest && (row.auto_update != null || row.kind === "managed") && check?.url && (
              <Anchor href={check.url} target="_blank" rel="noreferrer" size="xs">
                {t("releaseNotes")}
              </Anchor>
            )}
            {row.auto_update != null ? (
              <AutoUpdateSwitch name={row.name} checked={row.auto_update} />
            ) : (
              <Text size="xs" c="dimmed">
                {row.kind === "bundled"
                  ? t("bundled")
                  : check && row.kind !== "managed"
                    ? t("remindOnly")
                    : ""}
              </Text>
            )}
          </Group>
        </Stack>
      </Group>
      {operation && (
        <Stack gap={4} mt="sm">
          {working ? (
            <>
              <Text size="sm">
                {t("running", { action: t(`actionName.${operation.action}`) })}
                {operation.message && ": "}
                {operation.total != null
                  ? t("progress", {
                      message: operation.message,
                      done: formatFileSize(operation.done ?? 0),
                      total: formatFileSize(operation.total),
                    })
                  : operation.message}
              </Text>
              <Progress
                value={operation.total ? ((operation.done ?? 0) / operation.total) * 100 : 100}
                animated
                size="sm"
              />
            </>
          ) : (
            <Text size="xs" c={operation.ok ? "dimmed" : toneColor("danger")}>
              {t(operation.ok ? "succeeded" : "failed", {
                action: t(`actionName.${operation.action}`),
                time: operation.finished_at ? time(operation.finished_at) : "",
                message: operation.message,
              })}
            </Text>
          )}
        </Stack>
      )}
    </Paper>
  );
}

function AutoUpdateSwitch({ name, checked }: { name: string; checked: boolean }) {
  const { t } = useTranslation("dependencies");
  const queryClient = useQueryClient();
  const { data: config } = useConfig();
  const save = useUpdateConfig();
  const chosen: readonly string[] = config?.dependencies?.auto_update ?? [];
  return (
    <Switch
      size="xs"
      label={t("autoUpdate")}
      checked={checked}
      disabled={save.isPending || !config}
      onChange={(event) => {
        const next = chosen.filter((item) => item !== name);
        if (event.currentTarget.checked) next.push(name);
        save.mutate(
          { body: { dependencies: { auto_update: next as AutoUpdatable[] } } }, // 能自动更新的才显示开关, 后端仍会校验
          {
            onSuccess: () =>
              void queryClient.invalidateQueries({ queryKey: listDependenciesQueryKey() }),
          },
        );
      }}
    />
  );
}

function PackagesItem() {
  const { t } = useTranslation("dependencies");
  const { data } = useQuery({ ...listPackagesOptions(), staleTime: Number.POSITIVE_INFINITY });
  if (!data) return null;
  return (
    <Accordion.Item value="packages">
      <Accordion.Control>
        <Text size="sm">{t("packages", { total: data.packages.length })}</Text>
      </Accordion.Control>
      <Accordion.Panel>
        <Text size="sm" c="dimmed" mb="sm">
          {t("packagesNote", { app: data.app, python: data.python })}
        </Text>
        <SimpleGrid cols={{ base: 1, sm: 2, lg: 3 }} spacing="lg" verticalSpacing={4}>
          {data.packages.map((item) => (
            <Group key={item.name} justify="space-between" gap="xs" wrap="nowrap">
              <Text size="sm" truncate>
                {item.name}
              </Text>
              <Text size="sm" c="dimmed" style={{ flexShrink: 0 }}>
                {item.version ?? t("packageMissing")}
              </Text>
            </Group>
          ))}
        </SimpleGrid>
      </Accordion.Panel>
    </Accordion.Item>
  );
}
