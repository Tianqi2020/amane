import {
  Badge,
  Button,
  Center,
  Group,
  Loader,
  Select,
  Stack,
  Table,
  Text,
  TextInput,
} from "@mantine/core";
import { useDebouncedValue } from "@mantine/hooks";
import {
  IconCategory,
  IconEdit,
  IconExternalLink,
  IconFilter,
  IconHash,
  IconLock,
  IconLockOpen,
  IconSearch,
} from "@tabler/icons-react";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  cloud115AnnotateMutation,
  cloud115FilesOptions,
  cloud115SourcesOptions,
} from "@/client/@tanstack/react-query.gen";
import type { Cloud115FileItem, Cloud115FileSortField } from "@/client/types.gen";
import { BrowseFilterPanel, BrowseFilterSection } from "@/components/common/browse-filter-panel";
import { EmptyState } from "@/components/common/empty-state";
import { EnumToggle } from "@/components/common/enum-toggle";
import { FormModal } from "@/components/common/form-modal";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { ListToolbar } from "@/components/common/list-toolbar";
import { OriginLink } from "@/components/common/origin-link";
import { SortableTh } from "@/components/common/sortable-th";
import { TabToolbar } from "@/components/common/tab-toolbar";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { CLOUD115_CATEGORIES } from "@/lib/exhaustive-maps";
import { toneColor } from "@/lib/ui-colors";
import {
  useRawSearchValue,
  useSearchUpdater,
  useUrlEnum,
  useUrlPage,
  useUrlSort,
} from "@/lib/url-state";
import { formatFileSize } from "@/lib/utils";
import { TRUST_TONE, useVideoInfo } from "./format";
import { QueryError } from "@/components/common/query-error";
import { useRefreshCloud115 } from "./use-cloud115";

const PAGE_SIZE = 50;
const SORT_FIELDS = ["name", "number", "size"] as const satisfies readonly Cloud115FileSortField[];

/** 「番号」筛选: 全部 / 没认出番号的视频 / 标了「不整理」的. */
export const CLOUD115_FILE_STATES = ["all", "unrecognized", "held"] as const;

export function Cloud115FilesTab() {
  const { t } = useTranslation("cloud115");
  const patch = useSearchUpdater();
  const [page, setPage] = useUrlPage();
  const [state, setState] = useUrlEnum("state", CLOUD115_FILE_STATES, "all");
  const rawText = useRawSearchValue("q");
  const text = typeof rawText === "string" ? rawText : "";
  const rawCategory = useRawSearchValue("category");
  const category = CLOUD115_CATEGORIES.find((item) => item === rawCategory);
  const [search] = useDebouncedValue(text.trim(), 300);
  const [claiming, setClaiming] = useState<Cloud115FileItem | null>(null);
  const sort = useUrlSort(SORT_FIELDS);

  const query = useQuery({
    ...cloud115FilesOptions({
      query: {
        category,
        text: search || undefined,
        unrecognized: state === "unrecognized",
        held: state === "held" ? true : undefined,
        sort: sort.sortBy,
        order: sort.order,
        limit: PAGE_SIZE,
        offset: (page - 1) * PAGE_SIZE,
      },
    }),
    placeholderData: keepPreviousData,
  });
  const data = query.data;
  const filtered = category !== undefined || text !== "" || state !== "all";
  const [filterOpen, setFilterOpen] = useState(filtered); // 带着上次的筛选进来时直接展开, 看得见才清得掉
  const clear = () =>
    patch({ category: undefined, q: undefined, state: undefined, page: undefined });

  return (
    <Stack gap="md" style={{ flex: 1, minHeight: 0 }}>
      <TabToolbar
        start={
          <>
            <HintedActionIcon
              size={36}
              variant={filtered ? "filled" : "default"}
              label={t("files.filter")}
              onClick={() => setFilterOpen((open) => !open)}
            >
              <IconFilter size={16} />
            </HintedActionIcon>
            {data && (
              <Text size="sm" c="dimmed">
                {t("files.total", { count: data.total })}
              </Text>
            )}
          </>
        }
      />
      <BrowseFilterPanel opened={filterOpen}>
        <BrowseFilterSection label={t("files.search")} icon={<IconSearch size={16} />}>
          <TextInput
            size="sm"
            aria-label={t("files.search")}
            value={text}
            onChange={(event) =>
              patch({ q: event.currentTarget.value || undefined, page: undefined })
            }
          />
        </BrowseFilterSection>
        <BrowseFilterSection label={t("files.category")} icon={<IconCategory size={16} />}>
          <Select
            size="sm"
            w="max-content"
            aria-label={t("files.category")}
            placeholder={t("files.allCategories")}
            clearable
            data={CLOUD115_CATEGORIES.map((item) => ({
              value: item,
              label: t(`category.${item}`),
            }))}
            value={category ?? null}
            onChange={(next) => patch({ category: next ?? undefined, page: undefined })}
          />
        </BrowseFilterSection>
        <BrowseFilterSection label={t("files.state")} icon={<IconHash size={16} />}>
          <EnumToggle
            options={CLOUD115_FILE_STATES}
            value={state}
            onChange={setState}
            getLabel={(option) => t(`files.states.${option}`)}
            ariaLabel={t("files.state")}
          />
        </BrowseFilterSection>
      </BrowseFilterPanel>
      {query.isLoading && (
        <Center>
          <Loader size="sm" />
        </Center>
      )}
      {query.error && <QueryError error={query.error} onRetry={() => void query.refetch()} />}
      {data && data.total === 0 && (
        <EmptyState
          variant={filtered ? "filtered" : "empty"}
          message={filtered ? undefined : t("files.empty")}
          onClearFilters={clear}
        />
      )}
      {data && data.total > 0 && (
        <ListToolbar
          totalPages={Math.max(1, Math.ceil(data.total / PAGE_SIZE))}
          page={page}
          onChange={setPage}
        >
          <Table.ScrollContainer minWidth={640}>
            <Table verticalSpacing="xs">
              <Table.Thead>
                <Table.Tr>
                  <SortableTh field="name" label={t("files.name")} {...sort} />
                  <SortableTh field="number" label={t("files.number")} {...sort} />
                  <SortableTh field="size" label={t("files.size")} {...sort} ta="right" />
                  <Table.Th />
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {data.items.map((file) => (
                  <FileRow key={file.id} file={file} onClaim={() => setClaiming(file)} />
                ))}
              </Table.Tbody>
            </Table>
          </Table.ScrollContainer>
        </ListToolbar>
      )}
      {claiming !== null && (
        <ClaimModal key={claiming.id} file={claiming} onClose={() => setClaiming(null)} />
      )}
    </Stack>
  );
}

function FileRow({ file, onClaim }: { file: Cloud115FileItem; onClaim: () => void }) {
  const { t } = useTranslation("cloud115");
  const videoInfo = useVideoInfo();
  const refresh = useRefreshCloud115();
  const annotate = useAppMutation({
    mutationOptions: cloud115AnnotateMutation(),
    onSuccess: refresh,
  });
  const info = videoInfo(file);
  const metadataId = file.metadata_ids?.[0];
  const film = file.category === "video" || file.category === "archive";
  return (
    <Table.Tr>
      <Table.Td>
        <Text size="sm" style={{ overflowWrap: "anywhere" }}>
          {file.name}
        </Text>
        <Text size="xs" c="dimmed" style={{ overflowWrap: "anywhere" }}>
          {[file.path.slice(0, -file.name.length - 1) || "/", info].filter(Boolean).join(" · ")}
        </Text>
        {file.origin != null && (
          <Text size="xs" c="dimmed" style={{ overflowWrap: "anywhere" }}>
            {t("files.origin", { path: file.origin })}
          </Text>
        )}
      </Table.Td>
      <Table.Td>
        <Group gap={6} wrap="wrap">
          {file.number != null && metadataId !== undefined ? (
            <OriginLink kind="meta" id={metadataId}>
              <Text size="sm">{file.number}</Text>
            </OriginLink>
          ) : (
            file.number != null && <Text size="sm">{file.number}</Text>
          )}
          {file.not_film ? (
            <Badge size="sm" variant="light" color={toneColor("neutral")}>
              {t("files.notFilm")}
            </Badge>
          ) : (
            file.manual && (
              <Badge size="sm" variant="light" color={toneColor("progress")}>
                {t("files.manual")}
              </Badge>
            )
          )}
          {file.version != null && (
            <Badge size="sm" variant="light" color={toneColor("neutral")}>
              {file.version}
            </Badge>
          )}
          {metadataId !== undefined && (
            <Badge size="sm" variant="light" color={toneColor("success")}>
              {t("files.inLibrary")}
            </Badge>
          )}
          {file.checked === true && (
            <Badge size="sm" variant="light" color={toneColor(TRUST_TONE.checked)}>
              {t("movie.checked")}
            </Badge>
          )}
          {!file.verified && film && file.checked !== true && (
            <Badge size="sm" variant="light" color={toneColor(TRUST_TONE.untrusted)}>
              {t("scope.untrusted")}
            </Badge>
          )}
          {file.hold && (
            <Badge size="sm" variant="light" color={toneColor("neutral")}>
              {t("files.held")}
            </Badge>
          )}
        </Group>
      </Table.Td>
      <Table.Td ta="right" style={{ whiteSpace: "nowrap" }}>
        {file.is_dir ? "" : formatFileSize(file.size)}
      </Table.Td>
      <Table.Td>
        <Group gap={4} wrap="nowrap" justify="flex-end">
          {film && (
            <HintedActionIcon variant="subtle" label={t("files.claim")} onClick={onClaim}>
              <IconEdit size={16} />
            </HintedActionIcon>
          )}
          {!file.is_dir && (
            <HintedActionIcon
              variant="subtle"
              label={file.hold ? t("files.unhold") : t("files.hold")}
              loading={annotate.isPending}
              onClick={() =>
                annotate.mutate({ path: { file_id: file.id }, body: { hold: !file.hold } })
              }
            >
              {file.hold ? <IconLock size={16} /> : <IconLockOpen size={16} />}
            </HintedActionIcon>
          )}
          <HintedActionIcon
            component="a"
            href={file.folder_url}
            target="_blank"
            rel="noopener noreferrer"
            variant="subtle"
            label={t("files.openFolder")}
          >
            <IconExternalLink size={16} />
          </HintedActionIcon>
        </Group>
      </Table.Td>
    </Table.Tr>
  );
}

/** 手动认领番号与来源 / 标「不是影片」/ 撤销认领. */
function ClaimModal({ file, onClose }: { file: Cloud115FileItem; onClose: () => void }) {
  const { t } = useTranslation("cloud115");
  const refresh = useRefreshCloud115();
  const [number, setNumber] = useState(file.number ?? "");
  const [version, setVersion] = useState(file.picked_version ?? "");
  const sources = useQuery(cloud115SourcesOptions({ query: { limit: 1 } }));
  const save = useAppMutation({
    mutationOptions: cloud115AnnotateMutation(),
    successToast: t("files.saved"),
    onSuccess: () => {
      refresh();
      onClose();
    },
  });
  const path = { file_id: file.id };
  const numberChanged = number.trim() !== (file.number ?? "");
  const versionChanged = version !== (file.picked_version ?? "");
  return (
    <FormModal
      opened
      onClose={onClose}
      size="simple"
      title={t("files.claimTitle")}
      submitting={save.isPending}
      submitDisabled={number.trim() === "" && !versionChanged}
      onSubmit={() =>
        save.mutate({
          path,
          // 只改了来源时不提交番号: 手动填过番号算核实过, 不能顺带记上
          body: {
            manual_number:
              number.trim() !== "" && (numberChanged || !versionChanged)
                ? number.trim()
                : undefined,
            version: versionChanged ? version : undefined,
          },
        })
      }
      footerStart={
        <Group gap="xs">
          <Button
            variant="default"
            disabled={save.isPending || file.not_film}
            onClick={() => save.mutate({ path, body: { manual_number: "" } })}
          >
            {t("files.markNotFilm")}
          </Button>
          {file.manual && (
            <Button
              variant="default"
              disabled={save.isPending}
              onClick={() => save.mutate({ path, body: { clear_manual: true } })}
            >
              {t("files.clearClaim")}
            </Button>
          )}
        </Group>
      }
    >
      <Stack gap="sm">
        <Text size="sm" style={{ overflowWrap: "anywhere" }}>
          {file.path}
        </Text>
        <TextInput
          label={t("files.claimLabel")}
          description={
            file.recognized != null
              ? t("files.claimHint", { number: file.recognized })
              : t("files.claimHintNone")
          }
          maxLength={64}
          value={number}
          onChange={(event) => setNumber(event.currentTarget.value)}
          data-autofocus
        />
        <Select
          label={t("files.sourceLabel")}
          description={t("files.sourceHint")}
          placeholder={
            file.picked_version == null && file.version != null
              ? t("files.sourceAuto", { name: file.version })
              : t("sources.byName")
          }
          clearable
          searchable
          data={(sources.data?.choices ?? []).map((choice) => ({
            value: choice.name,
            label: choice.folder,
          }))}
          value={version || null}
          onChange={(next) => setVersion(next ?? "")}
        />
      </Stack>
    </FormModal>
  );
}
