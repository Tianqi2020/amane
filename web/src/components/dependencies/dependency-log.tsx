import {
  Center,
  Code,
  Group,
  Loader,
  ScrollArea,
  Select,
  Stack,
  Switch,
  Text,
} from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { type ReactNode, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  getDependencyLogOptions,
  listDependenciesOptions,
} from "@/client/@tanstack/react-query.gen";
import type { Entry } from "@/client/types.gen";
import { EmptyState } from "@/components/common/empty-state";
import { QueryError } from "@/components/common/query-error";
import { TabToolbar } from "@/components/common/tab-toolbar";
import { type StatusTone, toneColor } from "@/lib/ui-colors";
import { formatFileSize } from "@/lib/utils";

const REFRESH_MS = 3_000;
const OUTPUT_LINES = 500;

const LEVEL_TONE: Record<Entry["level"], StatusTone | null> = {
  info: null,
  warning: "warning",
  error: "danger",
};

/** 一个程序的操作记录 (检查、更新、启停) 与它自己的输出. */
export function DependencyLog({
  name,
  onSelect,
}: {
  name: string | undefined;
  onSelect: (name: string) => void;
}) {
  const { t, i18n } = useTranslation("dependencies");
  const overviewQuery = useQuery(listDependenciesOptions());
  const overview = overviewQuery.data;
  const [refresh, setRefresh] = useState(true);
  const names = overview?.rows.map((row) => row.name) ?? [];
  const current = name ?? names[0];
  const log = useQuery({
    ...getDependencyLogOptions({ path: { name: current ?? "" }, query: { lines: OUTPUT_LINES } }),
    enabled: current != null,
    refetchInterval: refresh ? REFRESH_MS : false,
  });
  const { data } = log;
  // 清单读不到时日志查询不会发出, 也要显示出错, 不能一直转圈
  const failed = overviewQuery.error ? overviewQuery : log.error ? log : null;
  const output = data?.output;

  return (
    <Stack gap="md">
      <TabToolbar
        start={
          <Select
            aria-label={t("log.item")}
            size="sm"
            w={220}
            allowDeselect={false}
            value={current ?? null}
            onChange={(value) => value && onSelect(value)}
            data={names.map((value) => ({
              value,
              label: t(`items.${value}.name` as never, { defaultValue: value }),
            }))}
          />
        }
        end={
          <Switch
            size="sm"
            label={t("log.autoRefresh")}
            checked={refresh}
            onChange={(event) => setRefresh(event.currentTarget.checked)}
          />
        }
      />
      {failed && (
        <QueryError
          title={t("loadError")}
          error={failed.error}
          onRetry={() => void failed.refetch()}
        />
      )}
      {!data && !failed && (
        <Center>
          <Loader size="sm" />
        </Center>
      )}
      {data && (
        <>
          <Text fw={600} size="sm">
            {t("log.records")}
          </Text>
          {data.entries.length === 0 ? (
            <EmptyState message={t("log.empty")} />
          ) : (
            <Tail height={240} watch={data.entries.length}>
              <Stack gap={4}>
                {data.entries.map((entry, index) => {
                  const tone = LEVEL_TONE[entry.level];
                  return (
                    <Group key={`${entry.at}-${index}`} gap="sm" wrap="nowrap" align="baseline">
                      <Text size="xs" c="dimmed" ff="monospace" style={{ flexShrink: 0 }}>
                        {new Date(entry.at).toLocaleString(i18n.language, {
                          dateStyle: "short",
                          timeStyle: "medium",
                        })}
                      </Text>
                      <Text
                        size="sm"
                        c={tone ? toneColor(tone) : undefined}
                        style={{ wordBreak: "break-word" }}
                      >
                        {entry.text}
                      </Text>
                    </Group>
                  );
                })}
              </Stack>
            </Tail>
          )}
          <Text fw={600} size="sm">
            {t("log.output")}
          </Text>
          {!output ? (
            <Text size="sm" c="dimmed">
              {t("log.noOutput")}
            </Text>
          ) : (
            <>
              <Text size="xs" c="dimmed" style={{ wordBreak: "break-all" }}>
                {[
                  output.path,
                  output.exists ? formatFileSize(output.size) : t("log.outputMissing"),
                  output.truncated && t("log.truncated"),
                ]
                  .filter(Boolean)
                  .join(" · ")}
              </Text>
              {output.error && (
                <Text size="sm" c={toneColor("danger")}>
                  {output.error}
                </Text>
              )}
              {output.exists && (
                <Tail height={320} watch={output.size}>
                  <Code block style={{ whiteSpace: "pre-wrap", wordBreak: "break-all" }}>
                    {(output.lines ?? []).join("\n") || t("log.outputEmpty")}
                  </Code>
                </Tail>
              )}
            </>
          )}
        </>
      )}
    </Stack>
  );
}

/** 内容变多后滚到最新. */
function Tail({ height, watch, children }: { height: number; watch: number; children: ReactNode }) {
  const viewport = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const element = viewport.current;
    if (element && watch >= 0) element.scrollTo({ top: element.scrollHeight });
  }, [watch]);
  return (
    <ScrollArea.Autosize mah={height} viewportRef={viewport} type="auto">
      {children}
    </ScrollArea.Autosize>
  );
}
