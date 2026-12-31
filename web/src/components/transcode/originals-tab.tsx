// (fork) 「转码 › 挑原档」: 列出取回影片的文件夹 (或指定的位置) 里的视频, 勾选后排队转码.
import {
  Badge,
  Button,
  Center,
  Checkbox,
  Loader,
  Stack,
  Table,
  Text,
  TextInput,
} from "@mantine/core";
import {
  IconArrowBackUp,
  IconFolderSearch,
  IconFolderShare,
  IconPlaylistAdd,
} from "@tabler/icons-react";
import { useQuery } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import { transcodeOriginals } from "@/client/sdk.gen";
import type { TranscodeOriginal, TranscodeStatus } from "@/client/types.gen";
import { QueryError } from "@/components/common/query-error";
import { EmptyState } from "@/components/common/empty-state";
import { EnumToggle } from "@/components/common/enum-toggle";
import { FormModal } from "@/components/common/form-modal";
import { ListToolbar } from "@/components/common/list-toolbar";
import { SelectionBar } from "@/components/common/selection-bar";
import { SortableTh } from "@/components/common/sortable-th";
import { TabToolbar } from "@/components/common/tab-toolbar";
import { PathPicker } from "@/components/path-picker";
import { confirm } from "@/lib/confirm";
import { type SortAccessors, useSortedRows } from "@/lib/table-sort";
import { toneColor } from "@/lib/ui-colors";
import {
  useRawSearchValue,
  useSearchUpdater,
  useUrlEnum,
  useUrlPage,
  useUrlSort,
} from "@/lib/url-state";
import { formatFileSize } from "@/lib/utils";
import { FolderNeeded, TranscodeFolderModal } from "./folder-modal";
import { isUnder, splitPath } from "./format";
import { useTranscodeActions, useTranscodeStatus } from "./use-transcode";

const PAGE_SIZE = 50;
const NOTHING: ReadonlySet<string> = new Set();
export const TRANSCODE_ORIGINAL_SHOWS = ["fresh", "all"] as const;

const LIVE: ReadonlySet<string> = new Set(["pending", "working", "waiting", "problem"]);

/** 还能排队的: 不是转码过的, 也不在队列里. */
const canAdd = (item: TranscodeOriginal) =>
  !item.transcoded && !(item.status != null && LIVE.has(item.status));
const isFresh = (item: TranscodeOriginal) => !item.transcoded && item.status == null;

type SortField = "name" | "number" | "size" | "library_size" | "status";
const SORT_FIELDS = ["name", "number", "size", "library_size", "status"] as const;
/** 状态按后端枚举定义的先后; 「转码过的」排在各状态之后, 什么都没有的当空值. */
const STATUS_ORDER: Record<TranscodeStatus, number> = {
  pending: 0,
  working: 1,
  waiting: 2,
  problem: 3,
  done: 4,
  canceled: 5,
};
const SORT_BY: SortAccessors<TranscodeOriginal, SortField> = {
  name: (item) => splitPath(item.path).name,
  number: (item) => item.number,
  size: (item) => item.size,
  library_size: (item) => item.library_size,
  status: (item) => {
    if (item.transcoded) return Object.keys(STATUS_ORDER).length;
    return item.status == null ? null : STATUS_ORDER[item.status];
  },
};

function useOriginals(place: string) {
  const paths = place === "" ? undefined : [place];
  return useQuery({
    queryKey: [{ _id: "transcodeOriginals", paths }],
    queryFn: async ({ signal }) => {
      const { data } = await transcodeOriginals({ body: { paths }, signal, throwOnError: true });
      return data;
    },
  });
}

export function TranscodeOriginalsTab() {
  const { t } = useTranslation("transcode");
  const patch = useSearchUpdater();
  const status = useTranscodeStatus();
  const { add, move } = useTranscodeActions();
  const [choosingSource, setChoosingSource] = useState(false);
  const [page, setPage] = useUrlPage();
  const [show, setShow] = useUrlEnum("show", TRANSCODE_ORIGINAL_SHOWS, "fresh");
  const rawPlace = useRawSearchValue("folder");
  const place = typeof rawPlace === "string" ? rawPlace : "";
  const originals = useOriginals(place);
  const [looking, setLooking] = useState(false);
  const sort = useUrlSort(SORT_FIELDS);
  // 换筛选、换文件夹或改排序后勾选作废, 免得看不见的文件也一起排上; 翻页不清
  const shown = JSON.stringify([show, place, sort.sortBy, sort.order]);
  const [selection, setSelection] = useState({ shown, paths: NOTHING });
  const chosen = selection.shown === shown ? selection.paths : NOTHING;
  const setChosen = (paths: ReadonlySet<string>) => setSelection({ shown, paths });
  if (selection.shown !== shown) setSelection({ shown, paths: NOTHING });
  const [numbers, setNumbers] = useState<Readonly<Record<string, string>>>({});

  const all = originals.data?.items ?? [];
  // 过滤结果记住引用, 否则每敲一个字都重排整张表
  const found = originals.data?.items;
  const kept = useMemo(
    () => (show === "all" ? (found ?? []) : (found ?? []).filter(isFresh)),
    [found, show],
  );
  const listed = useSortedRows(kept, SORT_BY, sort.sortBy, sort.order);
  const pages = Math.max(1, Math.ceil(listed.length / PAGE_SIZE));
  const at = Math.min(page, pages);
  const items = listed.slice((at - 1) * PAGE_SIZE, at * PAGE_SIZE);
  const usable = items.filter(canAdd);
  const picked = all.filter((item) => chosen.has(item.path) && canAdd(item));
  const pickedHere = usable.filter((item) => chosen.has(item.path)).length;
  const noOutput = status.data?.output_folder === "";
  const sourceFolder = status.data?.source_folder ?? "";
  const movable = picked.filter(
    (item) => item.fetched && (sourceFolder === "" || !isUnder(item.path, sourceFolder)),
  );
  const counts = { fresh: all.filter(isFresh).length, all: all.length };

  function toggle(paths: string[], on: boolean) {
    const next = new Set(chosen);
    for (const path of paths) {
      if (on) next.add(path);
      else next.delete(path);
    }
    setChosen(next);
  }

  function queue() {
    const files = picked.map((item) => ({
      path: item.path,
      number: numbers[item.path]?.trim() || undefined,
    }));
    add.mutate({ body: { files } }, { onSuccess: () => setChosen(new Set()) });
  }

  function relocate() {
    if (sourceFolder === "") {
      setChoosingSource(true);
      return;
    }
    const paths = movable.map((item) => item.path);
    void confirm({
      title: t("originals.move"),
      message: t("originals.moveConfirm", { count: paths.length, folder: sourceFolder }),
      confirmLabel: t("originals.move"),
      danger: false,
    }).then((ok) => {
      if (ok) move.mutate({ body: { paths } }, { onSuccess: () => setChosen(new Set()) });
    });
  }

  return (
    <Stack gap="md" style={{ flex: 1, minHeight: 0 }}>
      {noOutput && <FolderNeeded which="output_folder" />}
      <TabToolbar
        start={
          <EnumToggle
            options={TRANSCODE_ORIGINAL_SHOWS}
            value={show}
            onChange={setShow}
            getLabel={(option) => `${t(`originals.show.${option}`)} ${counts[option]}`}
            ariaLabel={t("originals.showLabel")}
          />
        }
        end={
          <>
            {place !== "" && (
              <Button
                size="sm"
                variant="default"
                leftSection={<IconArrowBackUp size={16} />}
                onClick={() => patch({ folder: undefined, page: undefined })}
              >
                {t("originals.back")}
              </Button>
            )}
            <Button
              size="sm"
              variant="default"
              leftSection={<IconFolderSearch size={16} />}
              onClick={() => setLooking(true)}
            >
              {t("originals.elsewhere")}
            </Button>
          </>
        }
      />
      {originals.data != null && originals.data.folders.length > 0 && (
        <Text size="sm" c="dimmed" style={{ overflowWrap: "anywhere" }}>
          {t("originals.in", { folder: originals.data.folders.join(", ") })}
        </Text>
      )}
      {originals.isLoading && (
        <Center>
          <Loader size="sm" />
        </Center>
      )}
      {originals.error && (
        <QueryError error={originals.error} onRetry={() => void originals.refetch()} />
      )}
      {originals.data != null && listed.length === 0 && (
        <EmptyState
          variant={all.length > 0 ? "filtered" : "empty"}
          message={t(
            originals.data.folders.length === 0
              ? "originals.noFolder"
              : all.length > 0
                ? "originals.noFresh"
                : "originals.empty",
          )}
          onClearFilters={() => setShow("all")}
        />
      )}
      {items.length > 0 && (
        <ListToolbar
          totalPages={pages}
          page={at}
          onChange={setPage}
          header={
            <SelectionBar count={picked.length}>
              <Button
                size="xs"
                variant="light"
                leftSection={<IconPlaylistAdd size={14} />}
                loading={add.isPending}
                disabled={picked.length === 0 || noOutput}
                onClick={queue}
              >
                {t("originals.add")}
              </Button>
              <Button
                size="xs"
                variant="light"
                leftSection={<IconFolderShare size={14} />}
                loading={move.isPending}
                disabled={movable.length === 0}
                onClick={relocate}
              >
                {t("originals.move")}
              </Button>
            </SelectionBar>
          }
        >
          <Table.ScrollContainer minWidth={860}>
            <Table verticalSpacing="xs">
              <Table.Thead>
                <Table.Tr>
                  <Table.Th w={36}>
                    <Checkbox
                      size="xs"
                      aria-label={t("table.selectPage")}
                      disabled={usable.length === 0}
                      checked={usable.length > 0 && pickedHere === usable.length}
                      indeterminate={pickedHere > 0 && pickedHere < usable.length}
                      onChange={(event) =>
                        toggle(
                          usable.map((item) => item.path),
                          event.currentTarget.checked,
                        )
                      }
                    />
                  </Table.Th>
                  <SortableTh field="name" label={t("originals.file")} {...sort} />
                  <SortableTh field="number" label={t("originals.number")} {...sort} />
                  <SortableTh field="size" label={t("originals.size")} {...sort} ta="right" />
                  <SortableTh
                    field="library_size"
                    label={t("originals.librarySize")}
                    {...sort}
                    ta="right"
                  />
                  <SortableTh field="status" label={t("table.status")} {...sort} miw={130} />
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {items.map((item) => (
                  <OriginalRow
                    key={item.path}
                    item={item}
                    chosen={chosen.has(item.path)}
                    onChoose={(on) => toggle([item.path], on)}
                    number={numbers[item.path] ?? item.number ?? ""}
                    onNumber={(value) => setNumbers({ ...numbers, [item.path]: value })}
                  />
                ))}
              </Table.Tbody>
            </Table>
          </Table.ScrollContainer>
        </ListToolbar>
      )}
      {choosingSource && (
        <TranscodeFolderModal
          which="source_folder"
          folder=""
          onClose={() => setChoosingSource(false)}
        />
      )}
      {looking && (
        <LookElsewhere
          place={place}
          onChoose={(next) => {
            patch({ folder: next, page: undefined });
            setLooking(false);
          }}
          onClose={() => setLooking(false)}
        />
      )}
    </Stack>
  );
}

function OriginalRow({
  item,
  chosen,
  onChoose,
  number,
  onNumber,
}: {
  item: TranscodeOriginal;
  chosen: boolean;
  onChoose: (on: boolean) => void;
  number: string;
  onNumber: (value: string) => void;
}) {
  const { t } = useTranslation("transcode");
  const { name, folder } = splitPath(item.path);
  const usable = canAdd(item);
  return (
    <Table.Tr>
      <Table.Td>
        <Checkbox
          size="xs"
          aria-label={t("table.select", { name })}
          disabled={!usable}
          checked={chosen && usable}
          onChange={(event) => onChoose(event.currentTarget.checked)}
        />
      </Table.Td>
      <Table.Td maw={420}>
        <Text size="sm" style={{ overflowWrap: "anywhere" }}>
          {name}
        </Text>
        <Text size="xs" c="dimmed" style={{ overflowWrap: "anywhere" }}>
          {folder}
        </Text>
      </Table.Td>
      <Table.Td>
        <TextInput
          size="xs"
          w={160}
          aria-label={t("originals.numberOf", { name })}
          placeholder={t("originals.noNumber")}
          disabled={!usable}
          value={number}
          onChange={(event) => onNumber(event.currentTarget.value)}
        />
        {item.version != null && (
          <Text size="xs" c="dimmed">
            {item.version}
          </Text>
        )}
      </Table.Td>
      <Table.Td ta="right" style={{ whiteSpace: "nowrap" }}>
        {formatFileSize(item.size)}
      </Table.Td>
      <Table.Td ta="right" style={{ whiteSpace: "nowrap" }}>
        {item.library_size == null
          ? t("originals.notInLibrary")
          : formatFileSize(item.library_size)}
      </Table.Td>
      <Table.Td>
        {item.transcoded ? (
          <Text size="xs">{t("originals.alreadyTranscoded")}</Text>
        ) : (
          item.status != null && (
            <Badge size="sm" variant="light" color={toneColor("neutral")}>
              {t(`status.${item.status}`)}
            </Badge>
          )
        )}
      </Table.Td>
    </Table.Tr>
  );
}

function LookElsewhere({
  place,
  onChoose,
  onClose,
}: {
  place: string;
  onChoose: (place: string) => void;
  onClose: () => void;
}) {
  const { t } = useTranslation("transcode");
  const [path, setPath] = useState(place);
  return (
    <FormModal
      opened
      onClose={onClose}
      title={t("originals.elsewhere")}
      size="simple"
      submitLabel={t("originals.look")}
      submitDisabled={path.trim() === ""}
      onSubmit={() => onChoose(path.trim())}
    >
      <PathPicker
        label={t("originals.place")}
        description={t("originals.placeHint")}
        value={path}
        onChange={setPath}
        initialPath={place || undefined}
        pathType="mixed"
      />
    </FormModal>
  );
}
