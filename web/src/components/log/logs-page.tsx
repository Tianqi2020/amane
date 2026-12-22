import { Badge, Button, Group, Stack, Switch, Text, TextInput, Tooltip } from "@mantine/core";
import { IconAlertCircle, IconInfoCircle, IconSearch, IconTrash } from "@tabler/icons-react";
import type { ParseKeys } from "i18next";
import { useMemo, useRef, type RefObject } from "react";
import { useVisitText } from "@/lib/ui-prefs";
import { useTranslation } from "react-i18next";
import { Virtuoso, type VirtuosoHandle } from "react-virtuoso";
import { TabToolbar } from "@/components/common/tab-toolbar";
import { exhaustiveRecord } from "@/lib/exhaustive";
import { filterLogEntries } from "@/lib/log-filter"; // (fork)
import { useNarrowViewport } from "@/hooks/use-narrow-viewport";
import { LogKvPairs } from "@/components/log/log-kv";
import { LogRowBreak } from "@/components/log/log-row-break";
import { LogTimestamp } from "@/components/log/log-timestamp";
import {
  LOG_LEVELS,
  type LogEntry,
  type LogLevel,
  logLevelMantineColor,
  useLogStore,
} from "@/stores/logs";
import { useUIStore } from "@/stores/ui";

/** 进入页 / 打开自动滚动: 滚到 scroller 真正的底, 而不是把末项 align end (单行会裁掉下边距). */
function pinLogList(ref: RefObject<VirtuosoHandle | null>) {
  ref.current?.scrollTo({ top: Number.MAX_SAFE_INTEGER });
}

function LogListFooter() {
  return <div style={{ height: 8 }} />;
}

const LOG_VIRTUOSO_COMPONENTS = { Footer: LogListFooter };

const LEVEL_I18N_KEY = exhaustiveRecord<LogLevel>()({
  DEBUG: "logs:levels.debug",
  INFO: "logs:levels.info",
  WARNING: "logs:levels.warn",
  ERROR: "logs:levels.error",
  CRITICAL: "logs:levels.critical",
} as const satisfies Record<LogLevel, ParseKeys<["logs", "common"]>>);

function renderLogRow(_index: number, entry: LogEntry) {
  return <LogRow entry={entry} />;
}

/**
 * 判定「已滚到底」的余量.
 * 宽屏行高约 40px, 200px 相当于未滑过数行仍判定在底部;
 * 窄屏行高随消息换行涨到 100px 以上, 沿用该值会使上滑阅读被 `followOutput` 重新滚到底端.
 */
const AT_BOTTOM_THRESHOLD = 200;
const NARROW_AT_BOTTOM_THRESHOLD = 40;

function LogVirtuoso({
  data,
  autoScroll,
  virtuosoRef,
}: {
  data: LogEntry[];
  autoScroll: boolean;
  virtuosoRef: RefObject<VirtuosoHandle | null>;
}) {
  const narrow = useNarrowViewport();
  const didPinBottom = useRef(false);
  return (
    <Virtuoso
      ref={virtuosoRef}
      style={{ height: "100%" }}
      data={data}
      atBottomThreshold={narrow ? NARROW_AT_BOTTOM_THRESHOLD : AT_BOTTOM_THRESHOLD}
      initialTopMostItemIndex={data.length - 1}
      followOutput={autoScroll ? () => "auto" : false}
      components={LOG_VIRTUOSO_COMPONENTS}
      itemsRendered={() => {
        if (didPinBottom.current) return;
        didPinBottom.current = true;
        pinLogList(virtuosoRef);
      }}
      itemContent={renderLogRow}
    />
  );
}

function LogRow({ entry }: { entry: LogEntry }) {
  return (
    <Group
      gap="sm"
      wrap="nowrap"
      px="sm"
      py={6}
      align="flex-start"
      style={{ borderBottom: "1px solid var(--mantine-color-default-border)" }}
    >
      <LogTimestamp timestamp={entry.timestamp} />
      <Badge
        size="xs"
        color={logLevelMantineColor(entry.level)}
        variant="light"
        style={{ flexShrink: 0 }}
      >
        {entry.level}
      </Badge>
      <Text
        component="span"
        size="xs"
        c="dimmed"
        ff="monospace"
        style={{ flexShrink: 0, minWidth: 90 }}
        lineClamp={1}
        visibleFrom="sm"
      >
        {entry.source}
      </Text>
      <Text component="span" size="sm" style={{ flex: 1, minWidth: 0, wordBreak: "break-word" }}>
        <Text component="span" fw={700}>
          {entry.message}
        </Text>
        <LogKvPairs entry={entry} />
      </Text>
      <LogRowBreak />
    </Group>
  );
}

/** (fork) 日志. 系统页的「日志」分页; 页头与分页切换由系统页统一渲染, 这里只有工具栏行与日志表. */
export function LogsPage() {
  const { t } = useTranslation(["logs", "common"]);
  const entries = useLogStore((s) => s.entries);
  const clear = useLogStore((s) => s.clear);
  const autoScroll = useUIStore((s) => s.autoScroll);
  const setAutoScroll = useUIStore((s) => s.setAutoScroll);
  const levelFilter = useUIStore((s) => s.logLevelFilter);
  const setLevelFilter = useUIStore((s) => s.setLogLevelFilter);

  const [query, setQuery] = useVisitText("log.query"); // (fork) 搜索词刷新后还在, 离开后清空
  const virtuosoRef = useRef<VirtuosoHandle>(null);

  function toggleLevel(level: LogLevel) {
    setLevelFilter(
      levelFilter.includes(level)
        ? levelFilter.filter((l) => l !== level)
        : [...levelFilter, level],
    );
  }

  // (fork) 等级按钮选的是「显示哪些等级」, 一个都不选就什么都不显示 (`lib/log-filter.ts`).
  const { items: filtered, queryError } = useMemo(
    () => filterLogEntries(entries, levelFilter, query, t("common:status.error")),
    [entries, levelFilter, query, t],
  );

  function handleAutoScrollChange(checked: boolean) {
    setAutoScroll(checked);
    if (checked) pinLogList(virtuosoRef);
  }

  return (
    <Stack gap="md" style={{ flex: 1, minHeight: 0 }}>
      <TabToolbar
        start={
          entries.length > 0 ? (
            <Text size="sm" c="dimmed">
              {t("shownCount", { shown: filtered.length, total: entries.length })}
            </Text>
          ) : null
        }
        end={
          <>
            <Switch
              label={t("actions.autoScroll")}
              checked={autoScroll}
              onChange={(e) => handleAutoScrollChange(e.currentTarget.checked)}
            />
            <Button
              size="sm"
              variant="light"
              color="red"
              leftSection={<IconTrash size={16} />}
              onClick={clear}
            >
              {t("actions.clear")}
            </Button>
          </>
        }
      />

      <Group gap="xs" style={{ flexShrink: 0 }}>
        <TextInput
          flex={1}
          leftSection={<IconSearch size={16} />}
          placeholder={t("searchPlaceholder")}
          value={query}
          onChange={(e) => setQuery(e.currentTarget.value)}
          error={queryError}
          rightSection={
            <Tooltip label={t("queryHelp.fallback")} multiline w={240}>
              <IconInfoCircle size={16} style={{ opacity: 0.6 }} />
            </Tooltip>
          }
        />
      </Group>

      <Group gap="xs" style={{ flexShrink: 0 }}>
        {LOG_LEVELS.map((level) => (
          <Button
            key={level}
            size="xs"
            variant={levelFilter.includes(level) ? "filled" : "light"}
            color={logLevelMantineColor(level)}
            onClick={() => toggleLevel(level)}
          >
            {t(LEVEL_I18N_KEY[level])}
          </Button>
        ))}
      </Group>

      <div
        style={{
          flex: 1,
          minHeight: 0,
          border: "1px solid var(--mantine-color-default-border)",
          borderRadius: "var(--mantine-radius-md)",
        }}
      >
        {filtered.length === 0 ? (
          <Group justify="center" py="xl">
            <IconAlertCircle size={16} style={{ opacity: 0.5 }} />
            <Text c="dimmed" size="sm">
              {entries.length === 0
                ? t("empty")
                : levelFilter.length === 0
                  ? t("noLevel")
                  : t("noMatch")}
            </Text>
          </Group>
        ) : (
          <LogVirtuoso data={filtered} autoScroll={autoScroll} virtuosoRef={virtuosoRef} />
        )}
      </div>
    </Stack>
  );
}
