import { Alert, Badge, Group, ScrollArea, Stack, Text } from "@mantine/core";
import { IconAlertTriangle } from "@tabler/icons-react";
import { useTranslation } from "react-i18next";
import type { DiscardMovieNfoResult } from "@/client/types.gen";

/** 补写 movie.nfo 的结果: 写入 / 已最新 / 跳过 / 失败数, 逐个文件夹的原因, Emby 自建 NFO 的提示. */
export function DiscardMovieNfoResultView({ result }: { result: DiscardMovieNfoResult }) {
  const { t } = useTranslation("tasks");
  const items = result.items ?? [];
  const busy = result.skipped_busy ?? 0;
  const embyFolders = result.emby_nfo_folders ?? 0;
  return (
    <Stack gap="sm">
      <Group gap="xs">
        <Badge variant="light" color="teal">
          {t("result.discardMovieNfo.written", { value: result.written ?? 0 })}
        </Badge>
        <Badge variant="light" color="gray">
          {t("result.discardMovieNfo.unchanged", { value: result.unchanged ?? 0 })}
        </Badge>
        <Badge variant="light" color="yellow">
          {t("result.discardMovieNfo.skipped", { value: result.skipped ?? 0 })}
        </Badge>
        {busy > 0 && (
          <Badge variant="light" color="orange">
            {t("result.discardMovieNfo.skippedBusy", { value: busy })}
          </Badge>
        )}
        {(result.failed ?? 0) > 0 && (
          <Badge variant="light" color="red">
            {t("result.discardMovieNfo.failed", { value: result.failed ?? 0 })}
          </Badge>
        )}
      </Group>
      {(result.foreign_folders ?? 0) > 0 && (
        <Alert color="orange" variant="light" icon={<IconAlertTriangle size={18} />}>
          {t("result.discardMovieNfo.foreignNfo", { value: result.foreign_folders ?? 0 })}
        </Alert>
      )}
      {embyFolders > 0 && (
        <Alert color="yellow" variant="light" icon={<IconAlertTriangle size={18} />}>
          {t("result.discardMovieNfo.embyNfo", { value: embyFolders })}
        </Alert>
      )}
      {items.length > 0 && (
        <ScrollArea.Autosize mah={320}>
          <Stack gap={6}>
            {items.map((item) => (
              <div key={`${item.metadata_id}:${item.folder}`}>
                <Group gap="xs" wrap="nowrap">
                  <Badge variant="outline" size="sm">
                    {item.number}
                  </Badge>
                  <Text size="sm">{t(`result.discardMovieNfo.outcome.${item.outcome}`)}</Text>
                </Group>
                {item.folder ? (
                  <Text size="xs" c="dimmed" style={{ wordBreak: "break-all" }}>
                    {item.folder}
                  </Text>
                ) : null}
                {item.reason ? <Text size="xs">{item.reason}</Text> : null}
                {(item.notes ?? []).map((note) => (
                  <Text key={note} size="xs" c="yellow.8">
                    {note}
                  </Text>
                ))}
              </div>
            ))}
          </Stack>
        </ScrollArea.Autosize>
      )}
      {result.truncated ? (
        <Text size="xs" c="dimmed">
          {t("result.discardMovieNfo.truncated")}
        </Text>
      ) : null}
    </Stack>
  );
}

/** 弃置 / 撤销弃置结果里 movie.nfo 一项: 结果取值与需要用户注意的提示 (Emby 自建 NFO、没写 / 没删的原因). */
export function DiscardMovieNfoNote({
  movieNfo,
  notes,
}: {
  movieNfo: string | undefined;
  notes: string[] | undefined;
}) {
  const { t } = useTranslation("tasks");
  const lines = notes ?? [];
  if (!movieNfo && lines.length === 0) return null;
  return (
    <Stack gap={4}>
      {movieNfo ? (
        <Group gap="xs">
          <Text size="sm">{t("result.discardMovieNfo.label")}</Text>
          <Badge variant="light" color={movieNfo === "failed" ? "red" : "gray"}>
            {t(`result.discardMovieNfo.outcome.${movieNfo}` as never, { defaultValue: movieNfo })}
          </Badge>
        </Group>
      ) : null}
      {lines.map((note) => (
        <Text key={note} size="xs" c="yellow.8" style={{ wordBreak: "break-all" }}>
          {note}
        </Text>
      ))}
    </Stack>
  );
}
