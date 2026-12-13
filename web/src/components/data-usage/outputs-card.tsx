import { Badge, Button, Group, Paper, Stack, Text, Title } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import {
  checkOutputsMutation,
  outputsSummaryOptions,
  outputsSummaryQueryKey,
} from "@/client/@tanstack/react-query.gen";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { extractErrorMessage } from "@/lib/api-error";

/** 成果清单 (第三层): 总条数、没记进清单的次数、最近一次核对结果, 以及发起只读核对. */
export function OutputsCard() {
  const { t } = useTranslation("dataUsage");
  const { data, error } = useQuery(outputsSummaryOptions());
  const check = useAppMutation({
    mutationOptions: checkOutputsMutation(),
    invalidates: [outputsSummaryQueryKey()],
    successToast: t("outputs.checkStarted"),
  });

  const last = data?.last_check?.result;
  const problems = last ? (last.missing ?? 0) + (last.modified ?? 0) + (last.replaced ?? 0) : 0;
  const unrecorded = data?.unrecorded ?? 0;

  return (
    <Paper withBorder p="md" data-testid="outputs-card">
      <Stack gap="xs">
        <Group justify="space-between">
          <Title order={4}>{t("outputs.title")}</Title>
          <Badge variant="light" color="gray">
            {t("outputs.current", { value: data?.current ?? 0 })}
          </Badge>
        </Group>
        <Text size="sm" c="dimmed">
          {t("outputs.hint")}
        </Text>
        {error ? (
          <Text c="red" size="sm">
            {extractErrorMessage(error, t("outputs.loadError"))}
          </Text>
        ) : null}
        {data && !data.enabled ? (
          <Text size="sm" c="yellow">
            {t("outputs.disabled")}
          </Text>
        ) : null}
        {unrecorded > 0 ? (
          <Text size="sm" c="red" data-testid="outputs-unrecorded">
            {t("outputs.unrecorded", { value: unrecorded })}
          </Text>
        ) : null}
        {last ? (
          <Group gap="xs">
            <Badge variant="light" color="teal">
              {t("outputs.ok", { value: last.ok ?? 0 })}
            </Badge>
            <Badge variant="light" color={problems > 0 ? "red" : "gray"}>
              {t("outputs.problems", { value: problems })}
            </Badge>
            {(last.unreadable ?? 0) > 0 ? (
              <Badge variant="light" color="yellow">
                {t("outputs.unreadable", { value: last.unreadable ?? 0 })}
              </Badge>
            ) : null}
            <Text size="xs" c="dimmed">
              {t("outputs.lastCheck", {
                value: last.scanned ?? 0,
                at: data?.last_check?.finished_at
                  ? new Date(data.last_check.finished_at).toLocaleString()
                  : "—",
              })}
            </Text>
            <Text size="xs" component={Link} to="/tasks">
              {t("outputs.viewTasks")}
            </Text>
          </Group>
        ) : (
          <Text size="xs" c="dimmed">
            {t("outputs.neverChecked")}
          </Text>
        )}
        <Group>
          <Button
            size="xs"
            variant="light"
            loading={check.isPending}
            disabled={!data?.enabled || (data?.current ?? 0) === 0}
            onClick={() => check.mutate({ body: {} })}
          >
            {t("outputs.check")}
          </Button>
        </Group>
      </Stack>
    </Paper>
  );
}
