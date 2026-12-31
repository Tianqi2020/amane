// (fork) 「转码 › 替换片库」: 转好了、可以换进片库的, 看过以后点替换; 换好了还没传到 115 的, 选传还是删; 换过的可以换回旧文件.
import { Button, Center, Loader, Stack, Text } from "@mantine/core";
import { IconCloudUpload, IconReplace, IconRestore, IconTrash } from "@tabler/icons-react";
import { useTranslation } from "react-i18next";
import type { TranscodeItem, TranscodeStatusResponse } from "@/client/types.gen";
import { QueryError } from "@/components/common/query-error";
import { EnumToggle } from "@/components/common/enum-toggle";
import { TabToolbar } from "@/components/common/tab-toolbar";
import { toneColor } from "@/lib/ui-colors";
import { useUrlEnum } from "@/lib/url-state";
import { FolderNeeded } from "./folder-modal";
import { JobList } from "./job-list";
import { askUpload, idsOf, useAskFirst } from "./job-table";
import { TranscodeTurningList } from "./turning-list";
import { useTranscodeActions, useTranscodeStatus } from "./use-transcode";

export const TRANSCODE_REPLACE_VIEWS = ["ready", "unsent", "replaced"] as const;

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
  const counts = { ready: data.replaceable, unsent: data.unsent, replaced: data.restorable };
  const query = {
    ready: { replaceable: true },
    unsent: { unsent: true },
    replaced: { restorable: true },
  }[view];
  return (
    <Stack gap="md" style={{ flex: 1, minHeight: 0 }}>
      {data.turning > 0 && <TranscodeTurningList status={data} />}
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
      {view !== "unsent" && data.replaced_folder === "" && <FolderNeeded which="replaced_folder" />}
      <JobList
        status={data}
        query={query}
        empty={t(`replace.empty.${view}`)}
        renderActions={(picked) => {
          if (view === "ready") return <ReadyActions picked={picked} status={data} />;
          if (view === "unsent") return <UnsentActions picked={picked} status={data} />;
          return <ReplacedActions picked={picked} status={data} />;
        }}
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

function ReplacedActions({
  picked,
  status,
}: {
  picked: TranscodeItem[];
  status: TranscodeStatusResponse;
}) {
  const { t } = useTranslation("transcode");
  const ask = useAskFirst(status);
  const ready = picked.filter((job) => job.can_restore);
  return (
    <Button
      size="xs"
      variant="light"
      leftSection={<IconRestore size={14} />}
      disabled={ready.length === 0 || status.replaced_folder === ""}
      onClick={() => ask.restore(ready)}
    >
      {t("actions.restore")}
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
        onClick={() => {
          const ids = idsOf(picked);
          askUpload(t, ids.length, () => upload.mutate({ body: { ids } }));
        }}
      >
        {t("actions.upload")}
      </Button>
      <Button
        size="xs"
        variant="light"
        color={toneColor("danger")}
        leftSection={<IconTrash size={14} />}
        disabled={picked.length === 0}
        onClick={() => ask.drop(picked)}
      >
        {t("actions.drop")}
      </Button>
    </>
  );
}
