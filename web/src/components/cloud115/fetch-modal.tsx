// (fork) 「取回本机」: 列出这部片在 115 上的几份, 挑一份下载回来.
import {
  Alert,
  Badge,
  Button,
  Center,
  Checkbox,
  Group,
  Loader,
  Radio,
  Stack,
  Text,
} from "@mantine/core";
import { IconCloudDownload } from "@tabler/icons-react";
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { cloud115JobsCopiesOptions } from "@/client/@tanstack/react-query.gen";
import type { Cloud115Copy } from "@/client/types.gen";
import { FormModal } from "@/components/common/form-modal";
import { useTranscodeStatus } from "@/components/transcode/use-transcode";
import { toneColor } from "@/lib/ui-colors";
import { formatFileSize } from "@/lib/utils";
import { FetchFolderModal } from "./fetch-folder-modal";
import { formatLength } from "./format";
import { QueryError } from "./query-error";
import { useTransferActions, useTransferStatus } from "./use-transfers";

const keyOf = (copy: Cloud115Copy) => copy.ids.join("\n");

export function FetchButton({
  number,
  zIndex,
  compact = false,
}: {
  number: string;
  zIndex?: number;
  /** 表格行内用的小号. */
  compact?: boolean;
}) {
  const { t } = useTranslation("cloud115");
  const [open, setOpen] = useState(false);
  return (
    <>
      <Button
        size={compact ? "compact-xs" : "xs"}
        variant="light"
        leftSection={<IconCloudDownload size={compact ? 12 : 14} />}
        onClick={() => setOpen(true)}
      >
        {t("fetch.action")}
      </Button>
      {open && <FetchModal number={number} zIndex={zIndex} onClose={() => setOpen(false)} />}
    </>
  );
}

/** ``zIndex``: 从确认框里打开时要盖住它. */
function FetchModal({
  number,
  zIndex,
  onClose,
}: {
  number: string;
  zIndex?: number;
  onClose: () => void;
}) {
  const { t } = useTranslation("cloud115");
  const copies = useQuery(cloud115JobsCopiesOptions({ query: { number } }));
  const status = useTransferStatus();
  const transcoding = useTranscodeStatus();
  const { fetch } = useTransferActions();
  const [picked, setPicked] = useState<string | null>(null);
  const [choosingFolder, setChoosingFolder] = useState(false);
  const [transcode, setTranscode] = useState(false);
  const options = copies.data?.options ?? [];
  const usable = options.filter((copy) => !copy.missing);
  const chosen = usable.find((copy) => keyOf(copy) === picked) ?? usable[0];
  const folder = status.data?.fetch_folder ?? "";
  const noOutput = transcoding.data?.output_folder === "";
  // 转码过的那一份不能当原档
  const canTranscode = chosen?.transcoded === false && transcoding.data !== undefined && !noOutput;
  const busy = copies.data?.held === true || copies.data?.fetching != null;
  return (
    <FormModal
      opened
      onClose={onClose}
      title={t("fetch.title", { number })}
      zIndex={zIndex}
      submitLabel={t("fetch.action")}
      submitting={fetch.isPending}
      submitDisabled={chosen === undefined || folder === "" || busy}
      onSubmit={() => {
        if (chosen === undefined) return;
        fetch.mutate(
          { body: { number, ids: chosen.ids, transcode: transcode && canTranscode } },
          { onSuccess: onClose },
        );
      }}
    >
      <Stack gap="md">
        {copies.isLoading && (
          <Center>
            <Loader size="sm" />
          </Center>
        )}
        {copies.error && <QueryError error={copies.error} onRetry={() => void copies.refetch()} />}
        {copies.data?.held && (
          <Alert color={toneColor("warning")} variant="light">
            {t("fetch.held")}
          </Alert>
        )}
        {copies.data?.fetching != null && (
          <Alert color={toneColor("progress")} variant="light">
            {t("fetch.already")}
          </Alert>
        )}
        {copies.data && options.length === 0 && <Text size="sm">{t("movie.none")}</Text>}
        {options.length > 0 && (
          <Radio.Group
            label={t("fetch.pick")}
            value={chosen === undefined ? null : keyOf(chosen)}
            onChange={setPicked}
          >
            <Stack gap="xs" mt="xs">
              {options.map((copy) => (
                <Radio
                  key={keyOf(copy)}
                  value={keyOf(copy)}
                  disabled={copy.missing}
                  label={<CopyLabel copy={copy} />}
                  description={copy.folder}
                  styles={{ description: { overflowWrap: "anywhere" } }}
                />
              ))}
            </Stack>
          </Radio.Group>
        )}
        {status.data && (
          <Group gap="xs" justify="space-between">
            <Text size="sm" style={{ flex: "1 1 16rem", overflowWrap: "anywhere" }}>
              {folder === "" ? t("fetchFolder.unset") : t("fetchFolder.now", { folder })}
            </Text>
            <Button size="xs" variant="default" onClick={() => setChoosingFolder(true)}>
              {t(folder === "" ? "fetchFolder.choose" : "fetchFolder.change")}
            </Button>
          </Group>
        )}
        <Checkbox
          label={t("fetch.transcode")}
          description={t(noOutput ? "fetch.transcodeOff" : "fetch.transcodeHint")}
          disabled={!canTranscode}
          checked={transcode && canTranscode}
          onChange={(event) => setTranscode(event.currentTarget.checked)}
        />
      </Stack>
      {choosingFolder && (
        <FetchFolderModal
          folder={folder}
          zIndex={zIndex === undefined ? undefined : zIndex + 1}
          onClose={() => setChoosingFolder(false)}
        />
      )}
    </FormModal>
  );
}

function CopyLabel({ copy }: { copy: Cloud115Copy }) {
  const { t } = useTranslation("cloud115");
  const facts = [
    t(`fetch.packing.${copy.packing}`),
    formatFileSize(copy.size),
    copy.cds.length > 1 ? t("fetch.discs", { count: copy.cds.length }) : "",
    copy.duration_s != null && copy.duration_s > 0 ? formatLength(copy.duration_s) : "",
    copy.height != null
      ? `${copy.width}x${copy.height}`
      : copy.definition != null
        ? t(`definition.${copy.definition}` as never, { defaultValue: "" })
        : "",
    copy.frame_rate != null ? `${Math.round(copy.frame_rate)}fps` : "",
  ];
  const trust = copy.checked ? "checked" : copy.verified ? "trusted" : "untrusted";
  return (
    <Group gap={6} wrap="wrap">
      <Text size="sm" fw={500}>
        {copy.version ?? t("fetch.noVersion")}
      </Text>
      <Badge
        size="sm"
        variant="light"
        color={toneColor(
          trust === "checked" ? "success" : trust === "trusted" ? "progress" : "warning",
        )}
      >
        {t(`fetch.trust.${trust}`)}
      </Badge>
      {copy.grade != null && !copy.transcoded && (
        <Badge size="sm" variant="light" color={toneColor("neutral")}>
          {t(`fetch.grade.${copy.grade}`)}
        </Badge>
      )}
      {copy.transcoded && (
        <Badge size="sm" variant="light" color={toneColor("neutral")}>
          {t("sources.transcoded")}
        </Badge>
      )}
      {copy.missing && (
        <Badge size="sm" variant="light" color={toneColor("danger")}>
          {t("repack.problem.missing_volume")}
        </Badge>
      )}
      <Text size="xs" c="dimmed">
        {facts.filter((fact) => fact !== "").join(" · ")}
      </Text>
    </Group>
  );
}
