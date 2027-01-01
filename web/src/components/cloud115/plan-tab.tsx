import {
  Alert,
  Button,
  Center,
  Checkbox,
  Group,
  Loader,
  Paper,
  Stack,
  Table,
  Text,
} from "@mantine/core";
import { IconPlayerPlay } from "@tabler/icons-react";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { cloud115PlanOptions } from "@/client/@tanstack/react-query.gen";
import type { Cloud115PlanItem, Cloud115PlanKind, Cloud115PlanSortField } from "@/client/types.gen";
import { EmptyState } from "@/components/common/empty-state";
import { EnumToggle } from "@/components/common/enum-toggle";
import { ListToolbar } from "@/components/common/list-toolbar";
import { SortableTh } from "@/components/common/sortable-th";
import { TabToolbar } from "@/components/common/tab-toolbar";
import { useConfig } from "@/hooks/use-config";
import { confirm } from "@/lib/confirm";
import { CLOUD115_PLAN_KINDS, CLOUD115_PLAN_VIEWS } from "@/lib/exhaustive-maps";
import { toneColor } from "@/lib/ui-colors";
import { useSearchUpdater, useUrlEnum, useUrlPage, useUrlSort } from "@/lib/url-state";
import { formatFileSize } from "@/lib/utils";
import { useStoppedLabel } from "./format";
import { QueryError } from "@/components/common/query-error";
import { useCloud115Status, useCloud115Tasks, useRefreshCloud115 } from "./use-cloud115";

const PAGE_SIZE = 50;
const SORT_FIELDS = ["file", "result", "size"] as const satisfies readonly Cloud115PlanSortField[];

export function Cloud115PlanTab() {
  const { t } = useTranslation("cloud115");
  const { data: config } = useConfig();
  const patchSearch = useSearchUpdater();
  const [view, setView] = useUrlEnum("view", CLOUD115_PLAN_VIEWS, "junk");
  const [page, setPage] = useUrlPage();
  const sort = useUrlSort(SORT_FIELDS);
  const status = useCloud115Status();
  const query = useQuery({
    ...cloud115PlanOptions({
      query: {
        view,
        sort: sort.sortBy,
        order: sort.order,
        limit: PAGE_SIZE,
        offset: (page - 1) * PAGE_SIZE,
      },
    }),
    placeholderData: keepPreviousData,
  });
  const data = query.data;

  if (query.error) return <QueryError error={query.error} onRetry={() => void query.refetch()} />;
  if (!data)
    return (
      <Center>
        <Loader size="sm" />
      </Center>
    );
  if (!data.ready)
    return (
      <EmptyState
        message={t("plan.notReady")}
        action={
          <Button
            size="xs"
            variant="default"
            onClick={() =>
              patchSearch({
                tab: undefined,
                view: undefined,
                page: undefined,
                sort: undefined,
                order: undefined,
              })
            }
          >
            {t("plan.goScan")}
          </Button>
        }
      />
    );

  const archiveRoot = status.data?.archive_root ?? "";
  // 切换种类时旧数据还在 (keepPreviousData): 表格按数据自己的种类说明, 不按刚点的
  const shown = data.view;
  return (
    <Stack gap="md" style={{ flex: 1, minHeight: 0 }}>
      <ExecutePanel
        counts={data.counts}
        sizes={data.sizes}
        digests={data.digests ?? {}}
        loggedIn={status.data?.login != null}
        busy={status.data?.scanning === true || status.data?.applying === true}
        applying={status.data?.applying === true && status.data?.apply_held !== true}
        held={status.data?.apply_held === true}
      />
      <TabToolbar
        start={
          <>
            <EnumToggle
              options={CLOUD115_PLAN_VIEWS}
              value={view}
              onChange={setView}
              getLabel={(option) => `${t(`plan.view.${option}`)} ${data.counts[option] ?? 0}`}
            />
            <Text size="sm" c="dimmed">
              {t("plan.inPlace", { count: data.counts.in_place ?? 0 })}
            </Text>
            {(data.counts.copied ?? 0) > 0 && (
              <Text size="sm" c="dimmed">
                {t("plan.copied", { count: data.counts.copied ?? 0 })}
              </Text>
            )}
            {(data.counts.key_held ?? 0) > 0 && (
              <Text size="sm" c="orange">
                {t("plan.keyHeld", { count: data.counts.key_held ?? 0 })}
              </Text>
            )}
            {(data.counts.unreturned ?? 0) > 0 && (
              <Text size="sm" c="dimmed">
                {t("plan.unreturned", { count: data.counts.unreturned ?? 0 })}
              </Text>
            )}
            {(data.counts.restore_held ?? 0) > 0 && (
              <Text size="sm" c="dimmed">
                {t("plan.restoreHeld", { count: data.counts.restore_held ?? 0 })}
              </Text>
            )}
          </>
        }
        end={
          <>
            {view === "review" && (
              <Button
                size="sm"
                variant="default"
                onClick={() =>
                  patchSearch({
                    tab: "sources",
                    show: "undecided",
                    view: undefined,
                    page: undefined,
                    sort: undefined,
                    order: undefined,
                  })
                }
              >
                {t("plan.setSources")}
              </Button>
            )}
          </>
        }
      />
      <Text size="sm" c="dimmed" style={{ flexShrink: 0 }}>
        {t(
          config?.cloud115?.archive_mode !== "move" && hasCopyHint(shown)
            ? `plan.viewHint.${shown}_copy`
            : `plan.viewHint.${shown}`,
          { root: archiveRoot },
        )}
      </Text>
      {data.items.length === 0 ? (
        <EmptyState message={t("plan.empty")} />
      ) : (
        <ListToolbar
          totalPages={Math.max(1, Math.ceil(data.total / PAGE_SIZE))}
          page={page}
          onChange={setPage}
        >
          <Table.ScrollContainer minWidth={640}>
            <Table verticalSpacing="xs">
              <Table.Thead>
                <Table.Tr>
                  <SortableTh field="file" label={t("plan.file")} {...sort} />
                  <SortableTh field="result" label={t("plan.result")} {...sort} />
                  <SortableTh field="size" label={t("plan.size")} {...sort} ta="right" />
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {data.items.map((item) => (
                  <PlanRow key={item.file.id} item={item} />
                ))}
              </Table.Tbody>
            </Table>
          </Table.ScrollContainer>
        </ListToolbar>
      )}
    </Stack>
  );
}

/** 复制方式下说法不同的几类. */
const COPY_HINTS = [
  "organize_library",
  "organize_other",
  "organize_unverified",
  "review",
  "approved",
] as const;

function hasCopyHint(view: string): view is (typeof COPY_HINTS)[number] {
  return (COPY_HINTS as readonly string[]).includes(view);
}

function PlanRow({ item }: { item: Cloud115PlanItem }) {
  const { t } = useTranslation("cloud115");
  return (
    <Table.Tr>
      <Table.Td>
        <Text size="sm" style={{ overflowWrap: "anywhere" }}>
          {item.file.path}
        </Text>
      </Table.Td>
      <Table.Td>
        <Text size="sm" style={{ overflowWrap: "anywhere" }}>
          {item.kept === true
            ? t("plan.reason.kept")
            : t(item.copy_only === true ? "plan.reason.copy" : `plan.reason.${item.reason}`, {
                value: item.rule_value ?? "",
                path: item.keeper_path ?? item.target_path ?? "",
              })}
        </Text>
        {item.kept === true && (
          <Text size="xs" c="dimmed">
            {t("plan.keptNote")}
          </Text>
        )}
      </Table.Td>
      <Table.Td ta="right" style={{ whiteSpace: "nowrap" }}>
        {formatFileSize(item.file.size)}
      </Table.Td>
    </Table.Tr>
  );
}

function ExecutePanel({
  counts,
  sizes,
  digests,
  loggedIn,
  busy,
  applying,
  held,
}: {
  counts: Record<string, number>;
  sizes: Record<string, number>;
  /** 这一份清单各类的摘要: 执行时带回, 后端按它核对用户看到的是不是现在的清单. */
  digests: Record<string, string>;
  loggedIn: boolean;
  busy: boolean;
  applying: boolean;
  /** (fork, Q620) 整理排着队但被挡住, 没有在跑. */
  held: boolean;
}) {
  const { t } = useTranslation("cloud115");
  const stoppedLabel = useStoppedLabel();
  const status = useCloud115Status();
  const { data: config } = useConfig();
  const { apply } = useCloud115Tasks();
  const refresh = useRefreshCloud115();
  const [picked, setPicked] = useState<Cloud115PlanKind[]>([]);
  const [untilDone, setUntilDone] = useState(false);
  const available = CLOUD115_PLAN_KINDS.filter((kind) => (counts[kind] ?? 0) > 0);
  // 执行完一类后它会从清单里消失: 只算还有内容的
  const kinds = available.filter((kind) => picked.includes(kind));
  const last = status.data?.last_apply;
  const run = () => {
    // 点按钮这一刻看到的摘要; 确认框开着时清单重取了也不换
    const seen = Object.fromEntries(kinds.map((kind) => [kind, digests[kind] ?? ""]));
    void confirm({
      title: t("plan.executeTitle"),
      message: (
        <Stack gap="xs">
          {kinds.map((kind) => (
            <Text key={kind} size="sm" fw={600}>
              {t("plan.executeLine", {
                name: t(`plan.view.${kind}`),
                count: counts[kind] ?? 0,
                size: formatFileSize(sizes[kind] ?? 0),
              })}
            </Text>
          ))}
          {config?.cloud115?.archive_mode !== "move" && (
            <Text size="sm">{t("plan.copyNote", { root: status.data?.archive_root ?? "" })}</Text>
          )}
          {kinds.includes("restore_originals") && <Text size="sm">{t("plan.restoreNote")}</Text>}
          <Text size="sm">
            {t(untilDone ? "plan.executeNoteUntilDone" : "plan.executeNote", {
              limit: config?.cloud115?.ops_per_run ?? "",
            })}
          </Text>
        </Stack>
      ),
      confirmLabel: t("plan.execute"),
      danger: kinds.some((kind) => kind === "junk" || kind === "identical"),
    }).then((ok) => {
      // 失败多半是清单变了 (409): 重取一遍给用户看
      if (ok) apply.mutate({ body: { kinds, until_done: untilDone, seen } }, { onError: refresh });
    });
  };
  return (
    <Paper withBorder radius="md" p="md" style={{ flexShrink: 0 }}>
      <Stack gap="sm">
        <Text size="sm" c="dimmed">
          {t("plan.stale")}
        </Text>
        <Group gap="sm" align="center" wrap="wrap">
          <Text size="sm" fw={600}>
            {t("plan.select")}
          </Text>
          <EnumToggle
            multiple
            options={available}
            value={kinds}
            onChange={setPicked}
            getLabel={(kind) => t(`plan.view.${kind}`)}
            ariaLabel={t("plan.select")}
          />
          <Checkbox
            size="sm"
            label={t("plan.untilDone")}
            checked={untilDone}
            onChange={(event) => setUntilDone(event.currentTarget.checked)}
          />
          <Button
            size="sm"
            leftSection={<IconPlayerPlay size={16} />}
            loading={apply.isPending || applying}
            disabled={!loggedIn || busy || kinds.length === 0}
            onClick={run}
            style={{ flexShrink: 0 }}
          >
            {t("plan.execute")}
          </Button>
          {held && (
            <Text size="xs" c={toneColor("warning")}>
              {t("plan.applyHeld")}
            </Text>
          )}
          {!loggedIn && (
            <Text size="xs" c="dimmed">
              {t("plan.needLogin")}
            </Text>
          )}
          {applying && (
            <Text size="sm" c={toneColor("progress")}>
              {t("plan.running")}
            </Text>
          )}
        </Group>
        {!applying &&
          last?.result?.stopped != null &&
          (last.result.stopped === "limit" ? (
            <Text size="sm" c={toneColor("progress")}>
              {t("plan.limitReached", { count: last.result.remaining ?? 0 })}
            </Text>
          ) : (
            <Alert color={toneColor("warning")} variant="light" p="xs">
              {stoppedLabel(last.result.stopped)}
            </Alert>
          ))}
        {!applying && (last?.result?.unseen ?? 0) > 0 && (
          <Alert color={toneColor("warning")} variant="light" p="xs">
            {t("plan.unseen", { count: last?.result?.unseen ?? 0 })}
            {last?.result?.unseen_paths?.map((path) => (
              <Text key={path} size="xs" style={{ overflowWrap: "anywhere" }}>
                {path}
              </Text>
            ))}
          </Alert>
        )}
      </Stack>
    </Paper>
  );
}
