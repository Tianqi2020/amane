// (fork) 一份原档的详情 (新旧文件与包里的内容), 以及手动填番号.
import { Center, Loader, Stack, Table, Text, TextInput } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  cloud115RepackNumberMutation,
  cloud115RepackOriginalOptions,
} from "@/client/@tanstack/react-query.gen";
import type { Cloud115OriginalItem } from "@/client/types.gen";
import { FormModal } from "@/components/common/form-modal";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { formatFileSize, partLabel } from "@/lib/utils";
import { formatLength, formatTime } from "./format";
import { QueryError } from "./query-error";
import { useRefreshCloud115 } from "./use-cloud115";

export function OriginalDetails({
  item,
  onClose,
}: {
  item: Cloud115OriginalItem;
  onClose: () => void;
}) {
  const { t } = useTranslation("cloud115");
  const query = useQuery(cloud115RepackOriginalOptions({ path: { original_id: item.id } }));
  const data = query.data;
  const facts: [string, string | null | undefined][] = data
    ? [
        [t("repack.folder"), data.folder],
        [t("repack.path"), data.path],
        [
          t("repack.oldFile"),
          [
            formatFileSize(data.size),
            data.volumes > 1 ? t("repack.volumes", { count: data.volumes }) : "",
            data.old_sha1 != null ? `SHA-1 ${data.old_sha1}` : "",
          ]
            .filter((part) => part !== "")
            .join(" · "),
        ],
        [
          t("repack.newFile"),
          data.pack_name != null
            ? [
                data.pack_name,
                data.pack_size != null ? formatFileSize(data.pack_size) : "",
                data.pack_sha1 != null ? `SHA-1 ${data.pack_sha1}` : "",
              ]
                .filter((part) => part !== "")
                .join(" · ")
            : null,
        ],
        [t("repack.key"), data.key_id],
        [t("repack.uploadedAt"), formatTime(data.uploaded_at)],
      ]
    : [];
  return (
    <FormModal
      opened
      onClose={onClose}
      title={[item.number ?? t("repack.noNumber"), partLabel(item.cd), item.version]
        .filter(Boolean)
        .join(" · ")}
      cancelLabel={t("batches.close")}
    >
      {query.error && <QueryError error={query.error} onRetry={() => void query.refetch()} />}
      {query.isLoading && (
        <Center>
          <Loader size="sm" />
        </Center>
      )}
      {data && (
        <Stack gap="md">
          <Table variant="vertical" layout="fixed">
            <Table.Tbody>
              {facts
                .filter(([, value]) => value != null && value !== "")
                .map(([label, value]) => (
                  <Table.Tr key={label}>
                    <Table.Th w={110}>{label}</Table.Th>
                    <Table.Td style={{ overflowWrap: "anywhere" }}>{value}</Table.Td>
                  </Table.Tr>
                ))}
            </Table.Tbody>
          </Table>
          {data.contents.length === 0 ? (
            <Text size="sm" c="dimmed">
              {t("repack.notOpened")}
            </Text>
          ) : (
            <Table.ScrollContainer minWidth={720}>
              <Table verticalSpacing={4}>
                <Table.Thead>
                  <Table.Tr>
                    <Table.Th>{t("repack.content")}</Table.Th>
                    <Table.Th ta="right">{t("files.size")}</Table.Th>
                    <Table.Th>{t("repack.video")}</Table.Th>
                    <Table.Th>{t("repack.checksums")}</Table.Th>
                  </Table.Tr>
                </Table.Thead>
                <Table.Tbody>
                  {data.contents.map((file) => (
                    <Table.Tr key={`${file.folder ?? ""}/${file.name}`}>
                      <Table.Td style={{ overflowWrap: "anywhere" }}>
                        {file.folder ? `${file.folder}/${file.name}` : file.name}
                      </Table.Td>
                      <Table.Td ta="right" style={{ whiteSpace: "nowrap" }}>
                        {formatFileSize(file.size)}
                      </Table.Td>
                      <Table.Td style={{ whiteSpace: "nowrap" }}>{videoFacts(file)}</Table.Td>
                      <Table.Td>
                        <Text size="xs" ff="monospace" style={{ overflowWrap: "anywhere" }}>
                          SHA-1 {file.sha1}
                        </Text>
                        <Text size="xs" ff="monospace" style={{ overflowWrap: "anywhere" }}>
                          MD5 {file.md5}
                        </Text>
                      </Table.Td>
                    </Table.Tr>
                  ))}
                </Table.Tbody>
              </Table>
            </Table.ScrollContainer>
          )}
        </Stack>
      )}
    </FormModal>
  );
}

/** 时长没有核对的原因. */
export function notCompared(item: Pick<Cloud115OriginalItem, "duration_s" | "cd">) {
  if (item.duration_s == null) return "unreadable";
  return item.cd == null || item.cd < 0 ? "noLength" : "parts";
}

/** 「2:01:33 · 1920x1080 · 60fps · h264」; 没有的部分略去. */
export function videoFacts(file: {
  duration_s?: number | null;
  width?: number | null;
  height?: number | null;
  frame_rate?: number | null;
  codec?: string | null;
}): string {
  return [
    file.duration_s != null ? formatLength(file.duration_s) : "",
    file.width != null && file.height != null ? `${file.width}x${file.height}` : "",
    file.frame_rate != null ? `${Math.round(file.frame_rate)}fps` : "",
    file.codec ?? "",
  ]
    .filter((part) => part !== "")
    .join(" · ");
}

export function OriginalNumberModal({
  item,
  onClose,
}: {
  item: Cloud115OriginalItem;
  onClose: () => void;
}) {
  const { t } = useTranslation("cloud115");
  const refresh = useRefreshCloud115();
  const [number, setNumber] = useState(item.number ?? "");
  const save = useAppMutation({
    mutationOptions: cloud115RepackNumberMutation(),
    successToast: t("files.saved"),
    onSuccess: () => {
      refresh();
      onClose();
    },
  });
  return (
    <FormModal
      opened
      onClose={onClose}
      size="simple"
      title={t("repack.setNumber")}
      submitting={save.isPending}
      submitDisabled={number.trim() === ""}
      onSubmit={() =>
        save.mutate({ path: { original_id: item.id }, body: { number: number.trim() } })
      }
    >
      <Stack gap="sm">
        <Text size="sm" style={{ overflowWrap: "anywhere" }}>
          {item.path}
        </Text>
        {item.detail != null && (
          <Text size="sm" c="dimmed">
            {item.detail}
          </Text>
        )}
        <TextInput
          label={t("files.claimLabel")}
          description={t("repack.setNumberHint")}
          maxLength={64}
          value={number}
          onChange={(event) => setNumber(event.currentTarget.value)}
          data-autofocus
        />
      </Stack>
    </FormModal>
  );
}
