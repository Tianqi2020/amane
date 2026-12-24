// (fork) 「转码 › 替换片库」: 转好了、比片库现有的好的, 看过以后点替换; 换好了还没传到 115 的, 选传还是删.
import { Button, Center, Loader, Stack, Text } from "@mantine/core";
import { IconCloudUpload, IconReplace, IconTrash } from "@tabler/icons-react";
import { useTranslation } from "react-i18next";
import type { TranscodeItem, TranscodeStatusResponse } from "@/client/types.gen";
import { QueryError } from "@/components/cloud115/query-error";
import { EnumToggle } from "@/components/common/enum-toggle";
import { TabToolbar } from "@/components/common/tab-toolbar";
import { toneColor } from "@/lib/ui-colors";
import { useUrlEnum } from "@/lib/url-state";
import { FolderNeeded } from "./folder-modal";
import { JobList } from "./job-list";
import { useAskFirst } from "./job-table";
import { useTranscodeActions, useTranscodeStatus } from "./use-transcode";

export const TRANSCODE_REPLACE_VIEWS = ["ready", "unsent"] as const;

export function TranscodeReplaceTab() {
  const { t } = useTranslation("transcode");
  const status = useTranscodeStatus();
  const [view, setView] = useUrlEnum("view", TRANSCODE_REPLACE_VIEWS, "ready");
  if (status.error)
    return <QueryError error={status.error} onRetry={() => void status.refetch()} />;
  if (!status.data)
    return (
      <Center>
        <Loader size="sm" />
      </Center>
    );
  const { data } = status;
  const counts = { ready: data.replaceable, unsent: data.unsent };
  return (
    <Stack gap="md" style={{ flex: 1, minHeight: 0 }}>
      <TabToolbar
        start={
          <EnumToggle
            options={TRANSCODE_REPLACE_VIEWS}
            value={view}
            onChange={setView}
            getLabel={(option) => `${t(`replace.view.${option}`)} ${counts[option]}`}
            ariaLabel={t("replace.viewLabel")}
          />
        }
      />
      <Text size="sm" c="dimmed">
        {t(`replace.hint.${view}`)}
      </Text>
      {view === "ready" && data.replaced_folder === "" && <FolderNeeded which="replaced_folder" />}
      <JobList
        status={data}
        query={view === "ready" ? { replaceable: true } : { unsent: true }}
        empty={t(`replace.empty.${view}`)}
        actions={(picked) =>
          view === "ready" ? (
            <ReadyActions picked={picked} status={data} />
          ) : (
            <UnsentActions picked={picked} status={data} />
          )
        }
      />
    </Stack>
  );
}

function ReadyActions({
  picked,
  status,
}: {
  picked: TranscodeItem[];
  status: TranscodeStatusResponse;
}) {
  const { t } = useTranslation("transcode");
  const ask = useAskFirst(status);
  const ready = picked.filter((job) => job.can_replace);
  return (
    <Button
      size="xs"
      variant="light"
      leftSection={<IconReplace size={14} />}
      disabled={ready.length === 0 || status.replaced_folder === ""}
      onClick={() => ask.replace(ready)}
    >
      {t("actions.replace")}
    </Button>
  );
}

function UnsentActions({
  picked,
  status,
}: {
  picked: TranscodeItem[];
  status: TranscodeStatusResponse;
}) {
  const { t } = useTranslation("transcode");
  const { upload } = useTranscodeActions();
  const ask = useAskFirst(status);
  return (
    <>
      <Button
        size="xs"
        variant="light"
        leftSection={<IconCloudUpload size={14} />}
        loading={upload.isPending}
        disabled={picked.length === 0}
        onClick={() => upload.mutate({ body: { ids: picked.map((job) => job.id) } })}
      >
        {t("actions.upload")}
      </Button>
      <Button
        size="xs"
        variant="light"
        color={toneColor("neutral")}
        leftSection={<IconTrash size={14} />}
        disabled={picked.length === 0}
        onClick={() => ask.drop(picked)}
      >
        {t("actions.drop")}
      </Button>
    </>
  );
}
