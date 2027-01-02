import {
  Badge,
  Box,
  Button,
  Checkbox,
  Collapse,
  Group,
  Paper,
  Stack,
  Text,
  TextInput,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconChevronDown, IconChevronUp } from "@tabler/icons-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "@tanstack/react-router";
import type { ParseKeys } from "i18next";
import { useState } from "react";
import { useUrlEnum, useUrlPage } from "@/lib/url-state";
import { useTranslation } from "react-i18next";
import {
  countUnresolvedOptions,
  listUnresolvedOptions,
  listUnresolvedQueryKey,
  rejectActorFieldReviewMutation,
  releaseUnresolvedMutation,
  requeueOrganizeMutation,
  adoptActorFieldReviewMutation,
  resolveActorFieldReviewMutation,
  splitActorFieldReviewMutation,
  unreleaseUnresolvedMutation,
} from "@/client/@tanstack/react-query.gen";
import { revertWithdrawBatch } from "@/client/sdk.gen";
import type {
  UnresolvedFilm,
  UnresolvedItemResponse,
  UnresolvedKind,
  UnresolvedReleaseFilter,
} from "@/client/types.gen";
import { EnumToggle } from "@/components/common/enum-toggle";
import { FormModal } from "@/components/common/form-modal";
import { SelectionBar } from "@/components/common/selection-bar";
import { DiscardMoves } from "@/components/reviews/discard-moves";
import { OrganizeGates } from "@/components/reviews/organize-gates";
import { RejudgeButton } from "@/components/reviews/rejudge-button";
import { ReviewSuggestButtons } from "@/components/reviews/review-suggest-buttons";
import { ReviewTabLayout } from "@/components/reviews/review-tab-layout";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm as confirmDialog } from "@/lib/confirm";
import { exhaustiveRecord } from "@/lib/exhaustive";
import { notificationColor, toneColor } from "@/lib/ui-colors";
import { OriginLink } from "@/components/common/origin-link";

const PAGE_SIZE = 20;

const KIND_I18N_KEY = exhaustiveRecord<UnresolvedKind>()({
  nfo_field: "unresolved.kind.nfo_field",
  actor_field: "unresolved.kind.actor_field",
  actor_unverified: "unresolved.kind.actor_unverified",
  actor_unscraped: "unresolved.kind.actor_unscraped",
  facet_dedup: "unresolved.kind.facet_dedup",
  tag_dedup: "unresolved.kind.tag_dedup",
  actor_dup: "unresolved.kind.actor_dup",
  unmask: "unresolved.kind.unmask",
  costar: "unresolved.kind.costar",
  image: "unresolved.kind.image",
} as const satisfies Record<UnresolvedKind, ParseKeys<"nfoReviews">>);

/** 审核页上能跳转的标签 (后端 ``tab`` 字段的取值); ``unresolved`` 是本页自己的处理 (演员字段待审直接确认). */
const JUMP_TABS = ["nfo", "facetDedup", "costars", "unmask", "images"] as const;
type JumpTab = (typeof JUMP_TABS)[number];

function jumpTab(tab: string): JumpTab | null {
  return JUMP_TABS.find((x) => x === tab) ?? null;
}

/** 待处理的影片数 (标签页徽标用). */
export function useUnresolvedBlockedCount(): number {
  const { data } = useQuery(countUnresolvedOptions());
  return data?.blocked_films ?? 0;
}

function ItemRow({ item, film }: { item: UnresolvedItemResponse; film: number }) {
  const { t } = useTranslation(["nfoReviews", "common"]);
  const navigate = useNavigate();
  const options = {
    onSuccess: () => {
      notifications.show({ message: t("unresolved.actorResolved"), color: "teal" });
    },
    onError: (err: unknown) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  };
  const resolveActor = useMutation({ ...resolveActorFieldReviewMutation(), ...options });
  const adoptActor = useMutation({ ...adoptActorFieldReviewMutation(), ...options });
  const queryClient = useQueryClient();
  // (fork) 撤销入口只在这条提示里 (不进「修改记录」), 所以不自动消失
  const undoBatch = async (
    batch: string,
    texts: { done: string; partial: string; failed: string },
  ) => {
    notifications.hide(batch);
    try {
      const { data } = await revertWithdrawBatch({
        path: { batch_id: batch },
        throwOnError: true,
      });
      const partial = (data.skipped?.length ?? 0) > 0;
      if (data.reverted === 0) {
        notifications.show({ message: texts.failed, color: "red" });
      } else {
        notifications.show({
          message: partial ? texts.partial : texts.done,
          color: partial ? "yellow" : "teal",
        });
      }
    } catch (error) {
      onError(error);
    }
    void queryClient.invalidateQueries();
  };
  const onError = options.onError;
  const splitActor = useMutation({
    ...splitActorFieldReviewMutation(),
    onError,
    onSuccess: ({ batch_id: batch }) => {
      void queryClient.invalidateQueries({ queryKey: listUnresolvedQueryKey() });
      notifications.show({
        id: batch ?? undefined,
        color: "teal",
        autoClose: batch ? false : undefined,
        message: (
          <Group justify="space-between" wrap="nowrap">
            <Text size="sm">{t("unresolved.splitDone")}</Text>
            {batch && (
              <Button
                size="compact-sm"
                variant="light"
                style={{ flexShrink: 0 }}
                onClick={() =>
                  void undoBatch(batch, {
                    done: t("unresolved.splitUndone"),
                    partial: t("unresolved.splitUndoPartial"),
                    failed: t("unresolved.splitUndoFailed"),
                  })
                }
              >
                {t("unresolved.splitUndo")}
              </Button>
            )}
          </Group>
        ),
      });
    },
  }); // (fork)
  // (fork) 按别名认的片: 「不是她的」把待审里的片挪给叫这个名字的那一位, 撤销同样只在提示里
  const rejectAlias = useMutation({
    ...rejectActorFieldReviewMutation(),
    onError,
    onSuccess: ({ batch_id: batch }) => {
      void queryClient.invalidateQueries({ queryKey: listUnresolvedQueryKey() });
      notifications.show({
        id: batch ?? undefined,
        color: "teal",
        autoClose: batch ? false : undefined,
        message: (
          <Group justify="space-between" wrap="nowrap">
            <Text size="sm">{t("unresolved.notHersDone")}</Text>
            {batch && (
              <Button
                size="compact-sm"
                variant="light"
                style={{ flexShrink: 0 }}
                onClick={() =>
                  void undoBatch(batch, {
                    done: t("unresolved.notHersUndone"),
                    partial: t("unresolved.notHersUndoPartial"),
                    failed: t("unresolved.notHersUndoFailed"),
                  })
                }
              >
                {t("unresolved.splitUndo")}
              </Button>
            )}
          </Group>
        ),
      });
    },
  });
  const notHers = async (reviewId: number) => {
    const ok = await confirmDialog({
      title: t("unresolved.notHersConfirmTitle"),
      message: t("unresolved.notHersConfirm"),
      confirmLabel: t("unresolved.notHers"),
      danger: false,
      confirmColor: toneColor("warning"),
    });
    if (ok) rejectAlias.mutate({ path: { review_id: reviewId } });
  };
  const split = async (reviewId: number) => {
    const ok = await confirmDialog({
      title: t("unresolved.splitConfirmTitle"),
      message: t("unresolved.splitConfirm"),
      confirmLabel: t("unresolved.splitActor"),
      danger: false,
      confirmColor: toneColor("warning"),
    });
    if (ok) splitActor.mutate({ path: { review_id: reviewId } });
  };
  const target = jumpTab(item.tab);
  return (
    <Group gap="sm" wrap="nowrap" align="flex-start">
      <Badge variant="light" size="sm" style={{ flexShrink: 0 }}>
        {t(KIND_I18N_KEY[item.kind])}
      </Badge>
      <Text size="sm" style={{ flex: 1, minWidth: 0 }}>
        {item.detail}
      </Text>
      {item.after_release && (
        <Badge color={toneColor("danger")} variant="light" size="sm" style={{ flexShrink: 0 }}>
          {t("unresolved.afterRelease")}
        </Badge>
      )}
      {target != null ? (
        <Button
          size="compact-xs"
          variant="light"
          onClick={() =>
            void navigate({
              to: "/nfo-reviews",
              search: {
                tab: target,
                ...(item.ref_id != null ? { focus: item.ref_id } : {}),
                // (fork) 分类重名不能按影片筛, 不带 film.
                ...(target === "facetDedup" ? {} : { film }),
              },
            })
          }
        >
          {t("unresolved.go")}
        </Button>
      ) : item.ref_id != null && item.kind !== "actor_unscraped" ? (
        <Group gap={6} wrap="nowrap" style={{ flexShrink: 0 }}>
          {item.split && ( // (fork) 可能混了两个人
            <Button
              size="compact-xs"
              variant="light"
              loading={splitActor.isPending}
              onClick={() => void split(item.ref_id as number)}
            >
              {t("unresolved.splitActor")}
            </Button>
          )}
          {item.alias_review && ( // (fork) 按别名认的片
            <Button
              size="compact-xs"
              variant="light"
              loading={rejectAlias.isPending}
              onClick={() => void notHers(item.ref_id as number)}
            >
              {t("unresolved.notHers")}
            </Button>
          )}
          {item.kind === "actor_unverified" && !item.split && (
            <Button
              size="compact-xs"
              variant="light"
              loading={adoptActor.isPending}
              onClick={() => adoptActor.mutate({ path: { review_id: item.ref_id as number } })}
            >
              {t("unresolved.confirmSame")}
            </Button>
          )}
          <Button
            size="compact-xs"
            variant="light"
            loading={resolveActor.isPending}
            onClick={() => resolveActor.mutate({ path: { review_id: item.ref_id as number } })}
          >
            {t(item.split ? "unresolved.confirmSame" : "unresolved.confirmKeep")}
          </Button>
        </Group>
      ) : null}
    </Group>
  );
}

function FilmCard({
  film,
  selected,
  onSelect,
  note,
}: {
  film: UnresolvedFilm;
  selected: boolean;
  onSelect: (checked: boolean) => void;
  note: string;
}) {
  const { t } = useTranslation(["nfoReviews", "common"]);
  const queryClient = useQueryClient();
  const [open, setOpen] = useState(false);
  const refresh = () => void queryClient.invalidateQueries({ queryKey: listUnresolvedQueryKey() });
  const onError = (err: unknown) =>
    notifications.show({
      message: extractErrorMessage(err, t("common:toast.operationFailed")),
      color: "red",
    });
  const release = useMutation({ ...releaseUnresolvedMutation(), onSuccess: refresh, onError });
  const unrelease = useMutation({ ...unreleaseUnresolvedMutation(), onSuccess: refresh, onError });
  const released = film.release === "released";
  return (
    <Paper withBorder p="sm" radius="md">
      <Group justify="space-between" wrap="wrap" gap="xs">
        <Group gap="sm" wrap="nowrap" style={{ minWidth: 0, flex: "1 1 14rem" }}>
          <Checkbox
            checked={selected}
            onChange={(e) => onSelect(e.currentTarget.checked)}
            aria-label={film.number}
          />
          <Box style={{ minWidth: 0 }}>
            <OriginLink
              kind="meta"
              id={film.metadata_id}
              style={{
                color: "var(--mantine-color-anchor)",
                fontWeight: 600,
                fontSize: "var(--mantine-font-size-sm)",
              }}
            >
              {film.number}
            </OriginLink>
            {film.title != null && (
              <Text size="xs" c="dimmed" lineClamp={1}>
                {film.title}
              </Text>
            )}
            {film.release !== "none" && film.release_note !== "" && (
              <Text size="xs" c="teal" lineClamp={1}>
                {t("unresolved.releaseNote", { note: film.release_note })}
              </Text>
            )}
          </Box>
        </Group>
        <Group gap="xs" wrap="nowrap" style={{ flexShrink: 0 }}>
          {released && (
            <Badge size="sm" color={toneColor("success")} variant="light">
              {t("unresolved.releasedBadge")}
            </Badge>
          )}
          {film.release === "reopened" && (
            <Badge size="sm" color={toneColor("danger")} variant="light">
              {t("unresolved.reopenedBadge")}
            </Badge>
          )}
          <Badge size="sm" color={toneColor("warning")} variant="light">
            {t("unresolved.itemCount", { count: film.items.length })}
          </Badge>
          {film.release === "none" || film.release === "reopened" ? (
            <Button
              size="compact-xs"
              variant="light"
              loading={release.isPending}
              onClick={() => release.mutate({ body: { metadata_ids: [film.metadata_id], note } })}
            >
              {t("unresolved.release")}
            </Button>
          ) : null}
          {film.release !== "none" && (
            <Button
              size="compact-xs"
              variant="default"
              loading={unrelease.isPending}
              onClick={() => unrelease.mutate({ path: { metadata_id: film.metadata_id } })}
            >
              {t("unresolved.unrelease")}
            </Button>
          )}
          <Button size="compact-xs" variant="default" onClick={() => setOpen((v) => !v)}>
            {open ? t("unresolved.collapse") : t("unresolved.expand")}
          </Button>
        </Group>
      </Group>
      <Collapse expanded={open}>
        <Stack gap="xs" pt="sm">
          {film.items.map((item, index) => (
            <ItemRow
              key={`${item.kind}-${item.ref_id ?? "x"}-${index}`}
              item={item}
              film={film.metadata_id}
            />
          ))}
        </Stack>
      </Collapse>
    </Paper>
  );
}

type ReleaseTab = "all" | UnresolvedReleaseFilter;
const RELEASE_TABS = ["all", "blocked", "released"] as const satisfies readonly ReleaseTab[];

/** 落盘前确认: 整理时会被搁置的影片及其全部未决项; 每项可跳到对应标签处理, 也可人工放行 (单部或多选) 与重新整理已放行的片. */
export function UnresolvedReviews() {
  const { t } = useTranslation(["nfoReviews", "common"]);
  const queryClient = useQueryClient();
  const [page, setPage] = useUrlPage();
  const [tab, setTab] = useUrlEnum("view", RELEASE_TABS, "all");
  const [selected, setSelected] = useState<ReadonlySet<number>>(new Set());
  const [note, setNote] = useState("");
  const [confirm, setConfirm] = useState<{
    films: number;
    held: boolean;
    /** 预演数到的文件: 真排只排这些. */
    ids: number[];
  } | null>(null);
  const [more, setMore] = useState(false);
  const { data, isPending, error, refetch } = useQuery(
    listUnresolvedOptions({
      query: {
        offset: (page - 1) * PAGE_SIZE,
        limit: PAGE_SIZE,
        ...(tab === "all" ? {} : { release: tab }),
      },
    }),
  );
  const refresh = () => void queryClient.invalidateQueries({ queryKey: listUnresolvedQueryKey() });
  const onError = (err: unknown) =>
    notifications.show({
      message: extractErrorMessage(err, t("common:toast.operationFailed")),
      color: "red",
    });
  const releaseMany = useMutation({
    ...releaseUnresolvedMutation(),
    onSuccess: (res) => {
      notifications.show({
        message: t("unresolved.releasedCount", { count: res.released.length }),
        color: "teal",
      });
      setSelected(new Set());
      refresh();
    },
    onError,
  });
  const preview = useMutation({
    ...requeueOrganizeMutation(),
    onSuccess: (res) => {
      if (res.queued_files === 0) {
        notifications.show({ message: t("unresolved.requeueNothing"), color: "gray" });
        return;
      }
      setConfirm({
        films: res.films ?? 0,
        held: res.organize_held,
        ids: res.media_file_ids ?? [],
      });
    },
    onError,
  });
  const requeue = useMutation({
    ...requeueOrganizeMutation(),
    onSuccess: (res) => {
      setConfirm(null);
      notifications.show({
        message: t("unresolved.requeued", { count: res.queued_files }),
        color: notificationColor("submitted"),
      });
      if (res.organize_held && res.queued_files > 0) {
        notifications.show({ message: t("unresolved.requeuedHeld"), color: "yellow" });
      }
      refresh();
    },
    onError,
  });
  const summary = data?.summary;
  const films = data?.films ?? [];
  const totalPages = Math.max(1, Math.ceil((data?.total ?? 0) / PAGE_SIZE));
  const toggle = (id: number, checked: boolean) =>
    setSelected((prev) => {
      const next = new Set(prev);
      if (checked) next.add(id);
      else next.delete(id);
      return next;
    });
  const pageIds = films.map((f) => f.metadata_id);
  const allOnPage = pageIds.length > 0 && pageIds.every((id) => selected.has(id));
  return (
    <>
      <ReviewTabLayout
        description={t("unresolved.hint")}
        summary={
          summary != null && (
            <Stack gap="xs">
              <Group gap="md">
                <Badge size="lg" color={toneColor("success")} variant="light">
                  {t("unresolved.ready", { count: summary.ready_films })}
                </Badge>
                <Badge size="lg" color={toneColor("warning")} variant="light">
                  {t("unresolved.blocked", { count: summary.blocked_films })}
                </Badge>
                <Badge size="lg" color={toneColor("neutral")} variant="light">
                  {t("unresolved.released", { count: summary.released_films })}
                </Badge>
                {summary.gate_kinds.map((kind) => (
                  <Badge key={kind} size="sm" variant="light">
                    {t(KIND_I18N_KEY[kind])}: {summary.by_kind[kind] ?? 0}
                  </Badge>
                ))}
              </Group>
              <OrganizeGates summary={summary} />
              {/* (fork) 待弃置的进出 */}
              <DiscardMoves discard={summary.discard} />
            </Stack>
          )
        }
        toggle={
          <EnumToggle
            options={RELEASE_TABS}
            value={tab}
            getLabel={(v) => t(`unresolved.filter.${v}`)}
            onChange={(next) => {
              setTab(next);
              setSelected(new Set());
            }}
          />
        }
        toolbar={
          <>
            <ReviewSuggestButtons kind="actor_source" part="confirm" onChanged={refresh} />
            <Button
              size="sm"
              variant="default"
              loading={preview.isPending}
              onClick={() => preview.mutate({ query: { dry_run: true } })}
            >
              {t("unresolved.requeueButton")}
            </Button>
            <Button
              size="sm"
              variant="default"
              aria-expanded={more}
              rightSection={more ? <IconChevronUp size={16} /> : <IconChevronDown size={16} />}
              onClick={() => setMore((v) => !v)}
            >
              {t("unresolved.more")}
            </Button>
          </>
        }
        belowToolbar={
          <Stack gap="xs">
            {/* 收起时只是藏起来: 重审的确认框与「撤销本次」状态在按钮组件里, 卸掉就丢了. */}
            <Group gap="xs" justify="flex-end" style={more ? undefined : { display: "none" }}>
              <RejudgeButton
                kind="unresolved"
                metadataIds={selected.size > 0 ? [...selected] : undefined}
                scope={selected.size > 0 ? "selected" : "all"}
              />
              <RejudgeButton kind="actor_field" label={t("rejudge.buttonActorField")} />
              <ReviewSuggestButtons kind="actor_source" part="ask" onChanged={refresh} />
            </Group>
            <SelectionBar count={selected.size} usableWhenEmpty>
              <Checkbox
                label={t("unresolved.selectPage")}
                checked={allOnPage}
                onChange={(e) => {
                  const checked = e.currentTarget.checked;
                  setSelected((prev) => {
                    const next = new Set(prev);
                    for (const id of pageIds) {
                      if (checked) next.add(id);
                      else next.delete(id);
                    }
                    return next;
                  });
                }}
              />
              <Button
                size="xs"
                variant="light"
                disabled={selected.size === 0}
                loading={releaseMany.isPending}
                onClick={() => releaseMany.mutate({ body: { metadata_ids: [...selected], note } })}
              >
                {t("unresolved.releaseSelected")}
              </Button>
            </SelectionBar>
            <TextInput
              size="sm"
              value={note}
              onChange={(e) => setNote(e.currentTarget.value)}
              placeholder={t("unresolved.notePlaceholder")}
              maxLength={200}
            />
          </Stack>
        }
        loading={isPending}
        error={error}
        onRetry={() => void refetch()}
        empty={films.length === 0}
        emptyMessage={t(tab === "released" ? "unresolved.emptyReleased" : "unresolved.empty")}
        page={page}
        totalPages={totalPages}
        onPageChange={setPage}
      >
        <Stack gap="xs">
          {films.map((film) => (
            <FilmCard
              key={film.metadata_id}
              film={film}
              selected={selected.has(film.metadata_id)}
              onSelect={(checked) => toggle(film.metadata_id, checked)}
              note={note}
            />
          ))}
        </Stack>
      </ReviewTabLayout>
      <FormModal
        opened={confirm != null}
        onClose={() => setConfirm(null)}
        title={t("unresolved.requeueButton")}
        size="simple"
        stickyFooter={false}
        submitting={requeue.isPending}
        submitLabel={t("unresolved.requeueDo")}
        onSubmit={() =>
          requeue.mutate({
            query: { dry_run: false, confirm: true },
            body: { media_file_ids: confirm?.ids ?? [] },
          })
        }
      >
        <Stack gap="sm">
          <Text size="sm">
            {t("unresolved.requeueConfirm", {
              films: confirm?.films ?? 0,
              files: confirm?.ids.length ?? 0,
            })}
          </Text>
          <Text size="sm" c={confirm?.held ? "yellow" : "red"}>
            {confirm?.held ? t("unresolved.requeueConfirmHeld") : t("unresolved.requeueConfirmNow")}
          </Text>
        </Stack>
      </FormModal>
    </>
  );
}
