// (fork) 「转码 › 替换片库」里正在换的: 走到哪一步、为什么停下、接着做.
import { Button, Group, Paper, Stack, Text, Title } from "@mantine/core";
import { IconPlayerPlay } from "@tabler/icons-react";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { transcodeJobsOptions } from "@/client/@tanstack/react-query.gen";
import type { TranscodeItem, TranscodeStatusResponse } from "@/client/types.gen";
import { QueryError } from "@/components/common/query-error";
import { confirm } from "@/lib/confirm";
import { toneColor } from "@/lib/ui-colors";
import { FilmName } from "./format";
import { transcodePoll, useTranscodeActions } from "./use-transcode";

/** 接口一页最多给这么多. */
const LIMIT = 200;

export function TranscodeTurningList({ status }: { status: TranscodeStatusResponse }) {
  const { t } = useTranslation("transcode");
  const jobs = useQuery({
    ...transcodeJobsOptions({ query: { turning: true, limit: LIMIT } }),
    refetchInterval: transcodePoll(status),
  });
  if (jobs.error) return <QueryError error={jobs.error} onRetry={() => void jobs.refetch()} />;
  const items = jobs.data?.items ?? [];
  if (items.length === 0) return null;
  return (
    <Paper withBorder radius="md" p="sm" mah="35dvh" style={{ flexShrink: 0, overflow: "auto" }}>
      <Stack gap="sm">
        <Title order={5}>{`${t("replace.turning")} ${jobs.data?.total ?? items.length}`}</Title>
        {items.map((job) => (
          <Turning key={job.id} job={job} upload={status.upload_replaced} />
        ))}
      </Stack>
    </Paper>
  );
}

function Turning({ job, upload }: { job: TranscodeItem; upload: boolean }) {
  const { t } = useTranslation("transcode");
  const { replace, restore } = useTranscodeActions();
  const action = job.turn_back ? restore : replace;
  return (
    <Group gap="sm" align="flex-start" justify="space-between" wrap="wrap">
      <Stack gap={2} style={{ flex: "1 1 14rem", minWidth: 0 }}>
        <FilmName job={job} />
        <Text size="xs">{phrase()}</Text>
        {job.turn_problem !== "" && (
          <Text size="xs" c={toneColor("warning")} style={{ overflowWrap: "anywhere" }}>
            {job.turn_problem}
          </Text>
        )}
      </Stack>
      <Group gap="xs">
        {job.can_continue && (
          <Button
            size="xs"
            variant="light"
            leftSection={<IconPlayerPlay size={14} />}
            loading={action.isPending}
            onClick={() => action.mutate({ body: { ids: [job.id] } })}
          >
            {t("actions.continue")}
          </Button>
        )}
        {job.can_abandon && (
          <Button size="xs" variant="default" loading={restore.isPending} onClick={abandon}>
            {t("actions.abandon")}
          </Button>
        )}
      </Group>
    </Group>
  );

  function abandon() {
    const title = t("actions.abandon");
    void confirm({ title, message: t("confirm.abandon"), confirmLabel: title }).then((ok) => {
      if (ok) restore.mutate({ body: { ids: [job.id] } });
    });
  }

  function phrase(): string {
    if (job.turn_back) return t("turn.back");
    if (job.turn_stage == null) return "";
    if (!upload && job.turn_stage === "saved") return t("turn.savedLocal");
    if (!upload && job.turn_stage === "written") return t("turn.writtenLocal");
    return t(`turn.${job.turn_stage}`);
  }
}
