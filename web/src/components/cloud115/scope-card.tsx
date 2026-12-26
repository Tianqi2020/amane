// (fork) 选 115 上要整理的文件夹, 并标出内容核实过的. 存在设置 cloud115.include_paths / trusted_paths.
import { Badge, Button, Checkbox, Group, Loader, Paper, Stack, Text, Title } from "@mantine/core";
import {
  IconChevronDown,
  IconChevronRight,
  IconFolder,
  IconFolderCog,
  IconRefresh,
} from "@tabler/icons-react";
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  cloud115FoldersOptions,
  getConfigQueryKey,
  updateConfigMutation,
} from "@/client/@tanstack/react-query.gen";
import type { Cloud115Folder, Cloud115Status } from "@/client/types.gen";
import { FormModal } from "@/components/common/form-modal";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { extractErrorMessage } from "@/lib/api-error";
import { toneColor } from "@/lib/ui-colors";
import { TRUST_TONE } from "./format";
import { QueryError } from "@/components/common/query-error";
import {
  hasInside,
  isCovered,
  isIncluded,
  isInherited,
  sameSelection,
  type ScopeSelection,
  setIncluded,
  setTrusted,
} from "./scope-selection";
import { useCloud115Tasks, useRefreshCloud115 } from "./use-cloud115";

/** 文件夹列表现列自 115, 短时间内重复展开不再问. */
const FOLDERS_STALE_MS = 5 * 60_000;

export function ScopeCard({ status }: { status: Cloud115Status }) {
  const { t } = useTranslation("cloud115");
  const [picking, setPicking] = useState(false);
  const saved: ScopeSelection = {
    include: status.include_paths,
    exclude: status.exclude_paths,
    trusted: status.trusted_paths,
  };
  const busy = status.scanning || status.applying;
  const { scan } = useCloud115Tasks();
  // 只重新列一个文件夹: 其余沿用上次的结果, 所以要先有一次做完的盘点
  const canRescan =
    status.login != null && status.scan?.finished_at != null && !busy && !scan.isPending;
  return (
    <Paper withBorder radius="md" p="md">
      <Stack gap="sm">
        <Group justify="space-between" align="flex-start" gap="sm" wrap="wrap">
          <Stack gap={2} style={{ flex: "1 1 18rem", minWidth: 0 }}>
            <Title order={4}>{t("scope.title")}</Title>
            <Text size="sm" c="dimmed">
              {t("scope.hint", { root: status.archive_root })}
            </Text>
          </Stack>
          <Button
            size="sm"
            variant={saved.include.length === 0 ? "filled" : "default"}
            leftSection={<IconFolderCog size={16} />}
            disabled={status.login == null || busy}
            onClick={() => setPicking(true)}
          >
            {t("scope.choose")}
          </Button>
        </Group>
        {saved.include.length === 0 ? (
          <Text size="sm" data-testid="cloud115-scope-empty">
            {t("scope.empty")}
          </Text>
        ) : (
          <Stack gap={6} data-testid="cloud115-scope">
            {saved.include.map((path) => (
              <ScopeRow
                key={path}
                path={path}
                saved={saved}
                unlisted={status.unlisted_paths}
                canRescan={canRescan}
                onRescan={() => scan.mutate({ body: { path } })}
              />
            ))}
          </Stack>
        )}
        {busy && (
          <Text size="xs" c="dimmed">
            {t("scope.busy")}
          </Text>
        )}
      </Stack>
      {picking && <ScopeModal saved={saved} onClose={() => setPicking(false)} />}
    </Paper>
  );
}

function ScopeRow({
  path,
  saved,
  unlisted,
  canRescan,
  onRescan,
}: {
  path: string;
  saved: ScopeSelection;
  unlisted: readonly string[];
  canRescan: boolean;
  onRescan: () => void;
}) {
  const { t } = useTranslation("cloud115");
  const trusted = isCovered(saved.trusted, path);
  const inside = saved.trusted.filter((folder) => isInherited([path], folder));
  const skipped = saved.exclude.filter((folder) => isCovered([path], folder));
  return (
    <Group gap="xs" wrap="wrap">
      <Text size="sm" style={{ overflowWrap: "anywhere" }}>
        {path}
      </Text>
      <Badge
        size="sm"
        variant="light"
        color={toneColor(TRUST_TONE[trusted ? "trusted" : "untrusted"])}
      >
        {t(trusted ? "scope.trusted" : "scope.untrusted")}
      </Badge>
      {!trusted && inside.length > 0 && (
        <Text size="xs" c="dimmed" style={{ overflowWrap: "anywhere" }}>
          {t("scope.trustedInside", { paths: inside.join(t("listSeparator")) })}
        </Text>
      )}
      {skipped.length > 0 && (
        <Text size="xs" c="dimmed" style={{ overflowWrap: "anywhere" }}>
          {t("scope.skippedInside", { paths: skipped.join(t("listSeparator")) })}
        </Text>
      )}
      {unlisted.includes(path) && (
        <Badge size="sm" variant="light" color={toneColor("warning")}>
          {t("scope.unlisted")}
        </Badge>
      )}
      <HintedActionIcon
        size="sm"
        variant="subtle"
        label={t("scope.rescan", { name: path })}
        disabled={!canRescan}
        onClick={onRescan}
      >
        <IconRefresh size={14} />
      </HintedActionIcon>
    </Group>
  );
}

function ScopeModal({ saved, onClose }: { saved: ScopeSelection; onClose: () => void }) {
  const { t } = useTranslation("cloud115");
  const { t: tc } = useTranslation("common");
  const refresh = useRefreshCloud115();
  const [draft, setDraft] = useState(saved);
  const save = useAppMutation({
    mutationOptions: updateConfigMutation(),
    invalidates: [getConfigQueryKey()],
    onSuccess: () => {
      refresh();
      onClose();
    },
    errorMessage: () => null,
  });
  return (
    <FormModal
      opened
      onClose={onClose}
      title={t("scope.choose")}
      submitting={save.isPending}
      submitDisabled={sameSelection(draft, saved)}
      onSubmit={() =>
        save.mutate({
          body: {
            cloud115: {
              include_paths: draft.include,
              exclude_paths: draft.exclude,
              trusted_paths: draft.trusted,
            },
          },
        })
      }
      error={
        save.error === null
          ? undefined
          : extractErrorMessage(save.error, tc("toast.operationFailed"))
      }
    >
      <Stack gap="sm">
        <Text size="sm" c="dimmed">
          {t("scope.modalHint")}
        </Text>
        <FolderLevel parentId="0" parentPath="/" depth={0} draft={draft} onChange={setDraft} />
      </Stack>
    </FormModal>
  );
}

interface LevelProps {
  parentId: string;
  parentPath: string;
  depth: number;
  draft: ScopeSelection;
  onChange: (next: ScopeSelection) => void;
}

function FolderLevel({ parentId, parentPath, depth, draft, onChange }: LevelProps) {
  const { t } = useTranslation("cloud115");
  const query = useQuery({
    ...cloud115FoldersOptions({ query: { parent_id: parentId, parent_path: parentPath } }),
    staleTime: FOLDERS_STALE_MS,
    retry: false,
  });
  if (query.error) return <QueryError error={query.error} onRetry={() => void query.refetch()} />;
  if (!query.data)
    return (
      <Group gap="xs" pl={depth * 24}>
        <Loader size="xs" />
      </Group>
    );
  if (query.data.length === 0)
    return (
      <Text size="xs" c="dimmed" pl={depth * 24 + 30}>
        {t("scope.noFolders")}
      </Text>
    );
  return (
    <Stack gap={4}>
      {query.data.map((folder) => (
        <FolderRow
          key={folder.id}
          folder={folder}
          depth={depth}
          draft={draft}
          onChange={onChange}
        />
      ))}
    </Stack>
  );
}

function FolderRow({
  folder,
  depth,
  draft,
  onChange,
}: Pick<LevelProps, "depth" | "draft" | "onChange"> & { folder: Cloud115Folder }) {
  const { t } = useTranslation("cloud115");
  const [open, setOpen] = useState(false);
  const { path, name } = folder;
  const included = isIncluded(draft, path);
  const partly = included ? hasInside(draft.exclude, path) : hasInside(draft.include, path);
  return (
    <>
      <Group gap="xs" wrap="nowrap" pl={depth * 24} align="center">
        <HintedActionIcon
          size="sm"
          variant="subtle"
          color="gray"
          aria-expanded={open}
          label={t(open ? "scope.collapse" : "scope.expand", { name })}
          onClick={() => setOpen((value) => !value)}
        >
          {open ? <IconChevronDown size={14} /> : <IconChevronRight size={14} />}
        </HintedActionIcon>
        <Checkbox
          size="sm"
          style={{ flex: 1, minWidth: 0 }}
          checked={included}
          indeterminate={partly}
          // 上级已跳过时只能去上级改; 部分选中时点一下 = 整个都要
          disabled={isInherited(draft.exclude, path)}
          onChange={() => onChange(setIncluded(draft, path, partly || !included))}
          label={
            <Group gap={6} wrap="nowrap" component="span">
              <IconFolder size={14} style={{ flexShrink: 0 }} />
              <Text size="sm" component="span" style={{ overflowWrap: "anywhere" }}>
                {name}
              </Text>
            </Group>
          }
        />
        {included && (
          <Checkbox
            size="xs"
            style={{ flexShrink: 0 }}
            label={t("scope.trusted")}
            aria-label={t("scope.trust", { name })}
            checked={isCovered(draft.trusted, path)}
            disabled={isInherited(draft.trusted, path)}
            onChange={(event) => onChange(setTrusted(draft, path, event.currentTarget.checked))}
          />
        )}
      </Group>
      {open && (
        <FolderLevel
          parentId={folder.id}
          parentPath={path}
          depth={depth + 1}
          draft={draft}
          onChange={onChange}
        />
      )}
    </>
  );
}
