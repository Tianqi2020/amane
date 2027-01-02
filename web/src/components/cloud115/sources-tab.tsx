// (fork) 「来源」: 按归档前的文件夹看里面的片认成了什么来源, 给认不出、认错的文件夹定来源.
// 存在设置 cloud115.folder_rules, 每改一处把整张表存一次; 已归档的随之换位置, 在整理清单里执行.
import {
  Anchor,
  Badge,
  Breadcrumbs,
  Button,
  Center,
  Checkbox,
  Group,
  Loader,
  Select,
  Stack,
  Table,
  Text,
} from "@mantine/core";
import { IconRefresh } from "@tabler/icons-react";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import {
  cloud115SourcesOptions,
  getConfigQueryKey,
  updateConfigMutation,
} from "@/client/@tanstack/react-query.gen";
import type {
  Cloud115FolderRule,
  Cloud115SourceFolder,
  Cloud115SourceSortField,
  Cloud115VersionChoice,
} from "@/client/types.gen";
import { EmptyState } from "@/components/common/empty-state";
import { EnumToggle } from "@/components/common/enum-toggle";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { ListToolbar } from "@/components/common/list-toolbar";
import { SortableTh } from "@/components/common/sortable-th";
import { TabToolbar } from "@/components/common/tab-toolbar";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { toneColor } from "@/lib/ui-colors";
import {
  useRawSearchValue,
  useSearchUpdater,
  useUrlEnum,
  useUrlPage,
  useUrlSort,
} from "@/lib/url-state";
import { crumbs, replaceRule } from "./folder-rules";
import { QueryError } from "@/components/common/query-error";
import { useCloud115Status, useCloud115Tasks, useRefreshCloud115 } from "./use-cloud115";

const PAGE_SIZE = 50;
const SORT_FIELDS = [
  "folder",
  "files",
  "recognized", // (fork)
  "source",
  "transcoded",
] as const satisfies readonly Cloud115SourceSortField[];

/** 「来源」页看全部文件夹, 还是只看里面有定不了来源的. */
export const CLOUD115_SOURCE_SHOWS = ["all", "undecided"] as const;

export function Cloud115SourcesTab() {
  const { t } = useTranslation("cloud115");
  const patch = useSearchUpdater();
  const [page, setPage] = useUrlPage();
  const [show, setShow] = useUrlEnum("show", CLOUD115_SOURCE_SHOWS, "all");
  const rawFolder = useRawSearchValue("folder");
  const folder = typeof rawFolder === "string" ? rawFolder : undefined;
  const sort = useUrlSort(SORT_FIELDS);
  const status = useCloud115Status();
  const refresh = useRefreshCloud115();
  const { scan } = useCloud115Tasks();
  const query = useQuery({
    ...cloud115SourcesOptions({
      query: {
        parent: folder,
        undecided_only: show === "undecided",
        sort: sort.sortBy,
        order: sort.order,
        limit: PAGE_SIZE,
        offset: (page - 1) * PAGE_SIZE,
      },
    }),
    placeholderData: keepPreviousData,
  });
  const save = useAppMutation({
    mutationOptions: updateConfigMutation(),
    invalidates: [getConfigQueryKey()],
    onSuccess: refresh,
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
        message={t("sources.notReady")}
        action={
          <Button
            size="xs"
            variant="default"
            onClick={() =>
              patch({
                tab: undefined,
                show: undefined,
                folder: undefined,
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

  const enter = (path: string | undefined) => patch({ folder: path, page: undefined });
  const setRule = (rule: Cloud115FolderRule) =>
    save.mutate({ body: { cloud115: { folder_rules: replaceRule(data.rules, rule) } } });
  const busy = status.data?.scanning === true || status.data?.applying === true;
  const canScan = status.data?.login != null && status.data.scan?.finished_at != null && !busy;
  return (
    <Stack gap="md" style={{ flex: 1, minHeight: 0 }}>
      <TabToolbar
        start={
          <>
            <EnumToggle
              options={CLOUD115_SOURCE_SHOWS}
              value={show}
              onChange={setShow}
              getLabel={(option) => t(`sources.show.${option}`)}
              ariaLabel={t("sources.showLabel")}
            />
            <Text size="sm" c="dimmed" data-testid="cloud115-undecided">
              {t("sources.undecidedTotal", { count: data.undecided })}
            </Text>
          </>
        }
      />
      <Text size="sm" c="dimmed" style={{ flexShrink: 0 }}>
        {t("sources.hint")}
      </Text>
      {folder !== undefined && (
        <Breadcrumbs style={{ flexShrink: 0, flexWrap: "wrap" }}>
          <Anchor component="button" type="button" size="sm" onClick={() => enter(undefined)}>
            {t("sources.top")}
          </Anchor>
          {crumbs(folder, status.data?.include_paths ?? []).map((crumb) =>
            crumb.path === folder ? (
              <Text key={crumb.path} size="sm">
                {crumb.name}
              </Text>
            ) : (
              <Anchor
                key={crumb.path}
                component="button"
                type="button"
                size="sm"
                onClick={() => enter(crumb.path)}
              >
                {crumb.name}
              </Anchor>
            ),
          )}
        </Breadcrumbs>
      )}
      {data.folders.length === 0 ? (
        <EmptyState
          variant={show === "undecided" ? "filtered" : "empty"}
          message={t(show === "undecided" ? "sources.allDecided" : "sources.empty")}
          onClearFilters={show === "undecided" ? () => setShow("all") : undefined}
        />
      ) : (
        <ListToolbar
          totalPages={Math.max(1, Math.ceil(data.total / PAGE_SIZE))}
          page={page}
          onChange={setPage}
        >
          <Table.ScrollContainer minWidth={900}>
            <Table verticalSpacing="xs">
              <Table.Thead>
                <Table.Tr>
                  <SortableTh field="folder" label={t("sources.folder")} {...sort} />
                  <SortableTh field="files" label={t("sources.files")} {...sort} ta="right" />
                  <SortableTh field="recognized" label={t("sources.recognized")} {...sort} />
                  <SortableTh field="source" label={t("sources.source")} {...sort} />
                  <SortableTh field="transcoded" label={t("sources.transcoded")} {...sort} />
                  <Table.Th />
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {data.folders.map((row) => (
                  <SourceRow
                    key={row.path}
                    row={row}
                    own={row.path === folder}
                    choices={data.choices}
                    // (fork) 整张规则表一起存: 重取回来之前再改会盖掉上一笔.
                    saving={save.isPending || query.isFetching}
                    canScan={canScan && !scan.isPending}
                    onEnter={() => enter(row.path)}
                    onRule={setRule}
                    onScan={() => scan.mutate({ body: { path: row.path } })}
                  />
                ))}
              </Table.Tbody>
            </Table>
          </Table.ScrollContainer>
        </ListToolbar>
      )}
    </Stack>
  );
}

function SourceRow({
  row,
  own,
  choices,
  saving,
  canScan,
  onEnter,
  onRule,
  onScan,
}: {
  row: Cloud115SourceFolder;
  /** 直接放在当前文件夹里的文件: 来源在上一级里定. */
  own: boolean;
  choices: Cloud115VersionChoice[];
  saving: boolean;
  canScan: boolean;
  onEnter: () => void;
  onRule: (rule: Cloud115FolderRule) => void;
  onScan: () => void;
}) {
  const { t } = useTranslation("cloud115");
  const rule = { path: row.path, version: "", transcoded: false, ...row.rule };
  const name = own ? t("sources.direct") : row.name;
  return (
    <Table.Tr>
      <Table.Td>
        {row.expandable && !own ? (
          <Anchor
            component="button"
            type="button"
            size="sm"
            ta="left"
            miw={180}
            style={{ overflowWrap: "anywhere" }}
            onClick={onEnter}
          >
            {name}
          </Anchor>
        ) : (
          <Text
            size="sm"
            c={own ? "dimmed" : undefined}
            miw={180}
            style={{ overflowWrap: "anywhere" }}
          >
            {name}
          </Text>
        )}
      </Table.Td>
      <Table.Td ta="right">{row.files}</Table.Td>
      <Table.Td>
        <Group gap={6} wrap="wrap">
          {Object.entries(row.versions).map(([version, count]) => (
            <Badge key={version} size="sm" variant="light" color={toneColor("neutral")}>
              {t("sources.versionCount", { name: version, files: count })}
            </Badge>
          ))}
          {row.undecided > 0 && (
            <Badge size="sm" variant="light" color={toneColor("warning")}>
              {t("sources.versionCount", { name: t("sources.undecided"), files: row.undecided })}
            </Badge>
          )}
        </Group>
      </Table.Td>
      <Table.Td>
        {own ? (
          <Text size="xs" c="dimmed">
            {t("sources.setAbove")}
          </Text>
        ) : (
          <Select
            size="xs"
            w={190}
            aria-label={t("sources.sourceOf", { name })}
            placeholder={t("sources.byName")}
            clearable
            searchable
            disabled={saving}
            data={choices.map((choice) => ({ value: choice.name, label: choice.folder }))}
            value={rule.version || null}
            onChange={(next) => onRule({ ...rule, version: next ?? "" })}
          />
        )}
      </Table.Td>
      <Table.Td>
        {!own && (
          <Checkbox
            size="xs"
            aria-label={t("sources.transcodedOf", { name })}
            disabled={saving}
            checked={rule.transcoded}
            onChange={(event) => onRule({ ...rule, transcoded: event.currentTarget.checked })}
          />
        )}
      </Table.Td>
      <Table.Td ta="right">
        {!own && (
          <HintedActionIcon
            variant="subtle"
            label={t("sources.rescan")}
            disabled={!canScan}
            onClick={onScan}
          >
            <IconRefresh size={16} />
          </HintedActionIcon>
        )}
      </Table.Td>
    </Table.Tr>
  );
}
