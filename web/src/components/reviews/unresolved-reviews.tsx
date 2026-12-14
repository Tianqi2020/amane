import { Badge, Box, Button, Collapse, Group, Paper, Stack, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate } from "@tanstack/react-router";
import type { ParseKeys } from "i18next";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  listUnresolvedOptions,
  listUnresolvedQueryKey,
  resolveActorFieldReviewMutation,
} from "@/client/@tanstack/react-query.gen";
import type { UnresolvedItemResponse, UnresolvedKind } from "@/client/types.gen";
import { ListPagination } from "@/components/common/list-pagination";
import { extractErrorMessage } from "@/lib/api-error";
import { exhaustiveRecord } from "@/lib/exhaustive";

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
  const { data } = useQuery(listUnresolvedOptions({ query: { offset: 0, limit: 1 } }));
  return data?.summary.blocked_films ?? 0;
}

function ItemRow({ item, film }: { item: UnresolvedItemResponse; film: number }) {
  const { t } = useTranslation(["nfoReviews", "common"]);
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const options = {
    onSuccess: () => {
      notifications.show({ message: t("unresolved.actorResolved"), color: "teal" });
      void queryClient.invalidateQueries({ queryKey: listUnresolvedQueryKey() });
    },
    onError: (err: unknown) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  };
  const resolveActor = useMutation({ ...resolveActorFieldReviewMutation(), ...options });
  const target = jumpTab(item.tab);
  return (
    <Group gap="sm" wrap="nowrap" align="flex-start">
      <Badge variant="light" size="sm" tt="none" style={{ flexShrink: 0 }}>
        {t(KIND_I18N_KEY[item.kind])}
      </Badge>
      <Text size="sm" style={{ flex: 1, minWidth: 0 }}>
        {item.detail}
      </Text>
      {target != null ? (
        <Button
          size="compact-xs"
          variant="light"
          onClick={() =>
            void navigate({
              to: "/nfo-reviews",
              search:
                item.ref_id != null
                  ? { tab: target, focus: item.ref_id, film }
                  : { tab: target, film },
            })
          }
        >
          {t("unresolved.go")}
        </Button>
      ) : item.ref_id != null && item.kind !== "actor_unscraped" ? (
        <Button
          size="compact-xs"
          variant="light"
          loading={resolveActor.isPending}
          onClick={() => resolveActor.mutate({ path: { review_id: item.ref_id as number } })}
        >
          {t("unresolved.confirmKeep")}
        </Button>
      ) : null}
    </Group>
  );
}

function FilmCard({
  film,
}: {
  film: {
    metadata_id: number;
    number: string;
    title: string | null;
    items: UnresolvedItemResponse[];
  };
}) {
  const { t } = useTranslation("nfoReviews");
  const [open, setOpen] = useState(false);
  return (
    <Paper withBorder p="sm" radius="md">
      <Group justify="space-between" wrap="nowrap">
        <Box style={{ minWidth: 0 }}>
          <Link
            to="/meta/$metadataId"
            params={{ metadataId: String(film.metadata_id) }}
            style={{
              color: "var(--mantine-color-anchor)",
              fontWeight: 600,
              fontSize: "var(--mantine-font-size-sm)",
            }}
          >
            {film.number}
          </Link>
          {film.title != null && (
            <Text size="xs" c="dimmed" lineClamp={1}>
              {film.title}
            </Text>
          )}
        </Box>
        <Group gap="xs" wrap="nowrap">
          <Badge color="orange" variant="light">
            {t("unresolved.itemCount", { count: film.items.length })}
          </Badge>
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

/** 落盘前确认: 整理时会被搁置的影片及其全部未决项; 每项可跳到对应标签处理. */
export function UnresolvedReviews() {
  const { t } = useTranslation("nfoReviews");
  const [page, setPage] = useState(1);
  const { data, isLoading } = useQuery(
    listUnresolvedOptions({ query: { offset: (page - 1) * PAGE_SIZE, limit: PAGE_SIZE } }),
  );
  const summary = data?.summary;
  const films = data?.films ?? [];
  const totalPages = Math.max(1, Math.ceil((data?.total ?? 0) / PAGE_SIZE));
  return (
    <Stack gap="md">
      <Text size="sm" c="dimmed">
        {t("unresolved.hint")}
      </Text>
      {summary != null && (
        <Group gap="md">
          <Badge size="lg" color="teal" variant="light">
            {t("unresolved.ready", { count: summary.ready_films })}
          </Badge>
          <Badge size="lg" color="orange" variant="light">
            {t("unresolved.blocked", { count: summary.blocked_films })}
          </Badge>
          {summary.gate_kinds.map((kind) => (
            <Badge key={kind} variant="outline" tt="none">
              {t(KIND_I18N_KEY[kind])}: {summary.by_kind[kind] ?? 0}
            </Badge>
          ))}
        </Group>
      )}
      {films.length === 0 && !isLoading ? (
        <Text c="dimmed" ta="center" py="xl">
          {t("unresolved.empty")}
        </Text>
      ) : (
        <Stack gap="xs">
          {films.map((film) => (
            <FilmCard key={film.metadata_id} film={film} />
          ))}
        </Stack>
      )}
      <ListPagination totalPages={totalPages} page={page} onChange={setPage} />
    </Stack>
  );
}
