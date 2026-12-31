import { Badge, Button, Group, Stack, Text, Tooltip } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import {
  adoptActorFieldReviewMutation,
  getActorIdentityOptions,
  getActorQueryKey,
  getActorIdentityQueryKey,
  listTrustedSitesOptions,
  listTrustedSitesQueryKey,
  trustSiteMutation,
  untrustSiteMutation,
} from "@/client/@tanstack/react-query.gen";
import { QueryError } from "@/components/common/query-error";
import { SourcePageBadge } from "@/components/media/source-page-badge";
import { RejudgeNote } from "@/components/reviews/rejudge-note";
import { extractErrorMessage } from "@/lib/api-error";

/** 整个站点待核对 (不是某个字段) 的待审行, ``field`` 的前缀, 后面是站名. */
const SOURCE_FIELD = "source:";
const NAME_OVERLAP_FIELD = "name:overlap";
/** (fork) 自动合并依据不成立但没有自动撤回的待审行, ``field`` 的前缀, 后面是被并的名字. */
const UNMERGE_FIELD = "identity:unmerge:";

/**
 * 演员各站点结果的身份核对判定与待审字段. 没被采用的站可点「采信该站」(认定它对这位演员可信:
 * 以后不再撤它的内容, 并还原此前被撤的); 已采信的站可取消采信. 站名可点开该站页面核对. 没有需要关注的记录时不显示.
 */
export function ActorIdentityPanel({ actorId }: { actorId: number }) {
  const { t } = useTranslation(["metadata", "common"]);
  const queryClient = useQueryClient();
  const identityQuery = useQuery(getActorIdentityOptions({ path: { actor_id: actorId } }));
  const { data } = identityQuery;
  const trustedQuery = useQuery(listTrustedSitesOptions({ path: { actor_id: actorId } }));
  const trusted = trustedQuery.data?.sites ?? [];

  const refresh = () => {
    void queryClient.invalidateQueries({
      queryKey: listTrustedSitesQueryKey({ path: { actor_id: actorId } }),
    });
    void queryClient.invalidateQueries({
      queryKey: getActorIdentityQueryKey({ path: { actor_id: actorId } }),
    });
    void queryClient.invalidateQueries({
      queryKey: getActorQueryKey({ path: { actor_id: actorId } }),
    });
  };
  const trust = useMutation({
    ...trustSiteMutation(),
    onSuccess: (res) => {
      notifications.show({
        color: "teal",
        message: t("actors.identity.trusted", { count: res.reverted }),
      });
      refresh();
    },
    onError: (err) => {
      notifications.show({
        color: "red",
        message: extractErrorMessage(err, t("actors.identity.trustFailed")),
      });
    },
  });
  const untrust = useMutation({
    ...untrustSiteMutation(),
    onSuccess: () => {
      notifications.show({ color: "teal", message: t("actors.identity.untrusted") });
      refresh();
    },
    onError: (err) => {
      notifications.show({
        color: "red",
        message: extractErrorMessage(err, t("actors.identity.trustFailed")),
      });
    },
  });

  // (fork) 没采用的站认得出是她: 采用 (待审的与程序按规则结掉的都可以)
  const adopt = useMutation({
    ...adoptActorFieldReviewMutation(),
    onSuccess: () => {
      notifications.show({ color: "teal", message: t("actors.identity.adopted") });
      refresh();
    },
    onError: (err) => {
      notifications.show({
        color: "red",
        message: extractErrorMessage(err, t("actors.identity.trustFailed")),
      });
    },
  });

  // (fork) 读取失败要说出来, 不能整块消失.
  if (identityQuery.isError && !data) {
    return (
      <QueryError
        error={identityQuery.error}
        title={`${t("actors.identity.title")}: ${t("common:status.error")}`}
        onRetry={() => void identityQuery.refetch()}
      />
    );
  }
  if (!data) return null;
  const sourceReviews = new Map(
    data.reviews
      .filter((r) => r.status === "pending" || r.resolution?.startsWith("auto_"))
      .map((r) => [r.field, r]),
  );
  const flagged = data.records.filter((record) => record.status !== "accepted");
  const pending = data.reviews.filter((review) => review.status === "pending");
  const nothing = flagged.length === 0 && pending.length === 0 && trusted.length === 0;
  if (nothing && !trustedQuery.isError) return null;
  const pageUrls = new Map(data.records.map((record) => [record.site, record.source_url]));

  return (
    <Stack gap="xs">
      <Text fw={600} size="sm">
        {t("actors.identity.title")}
      </Text>
      {trustedQuery.isError && (
        <QueryError error={trustedQuery.error} onRetry={() => void trustedQuery.refetch()} />
      )}
      {pending.map((review) => (
        <Group key={review.field} gap="xs" wrap="wrap">
          <Badge color="yellow" variant="light">
            {review.kind === "suspect"
              ? t("actors.identity.suspect")
              : review.kind === "unverified"
                ? t("actors.identity.unverified")
                : t("actors.identity.conflict")}
          </Badge>
          {review.field === NAME_OVERLAP_FIELD || review.field.startsWith(UNMERGE_FIELD) ? (
            <Text size="sm">{review.reason}</Text>
          ) : review.field.startsWith(SOURCE_FIELD) ? (
            <SourcePageBadge
              site={review.field.slice(SOURCE_FIELD.length)}
              url={pageUrls.get(review.field.slice(SOURCE_FIELD.length))}
              color="yellow"
            />
          ) : (
            <Text size="sm">{review.field.replace(/^(alias:.*)#\d+$/, "$1")}:</Text>
          )}
          {Object.entries(review.field === NAME_OVERLAP_FIELD ? {} : review.candidates).map(
            ([value, sites]) => (
              <Group key={value} gap={4} wrap="wrap">
                <Text size="sm">{value}</Text>
                {sites.map((site) => (
                  <SourcePageBadge key={site} site={site} url={pageUrls.get(site)} color="yellow" />
                ))}
              </Group>
            ),
          )}
        </Group>
      ))}
      {flagged.map((record) => {
        const review = sourceReviews.get(`${SOURCE_FIELD}${record.site}`);
        return (
          <Group key={record.site} gap="xs" wrap="wrap">
            <SourcePageBadge site={record.site} url={record.source_url} color="red" />
            <Text size="sm" c="dimmed">
              {t(`actors.identity.status.${record.status}`, { defaultValue: record.status })}
              {record.reason ? ` · ${record.reason}` : ""}
            </Text>
            {review == null || record.status === "foreign" ? null : (
              <Tooltip label={t("common:actorIdentity.isHerHint")}>
                <Button
                  size="compact-xs"
                  variant="light"
                  loading={adopt.isPending && adopt.variables?.path.review_id === review.id}
                  onClick={() => {
                    adopt.mutate({ path: { review_id: review.id } });
                  }}
                >
                  {t("common:actorIdentity.isHer")}
                </Button>
              </Tooltip>
            )}
            {review?.status === "resolved" && <RejudgeNote kind="actor_field" rowId={review.id} />}
            {/* (fork) 采信名单没读到时不知道哪些站已采信, 不给「采信该站」. */}
            {trustedQuery.data === undefined || trusted.includes(record.site) ? null : (
              <Tooltip label={t("common:actorIdentity.trustHint")}>
                <Button
                  size="compact-xs"
                  variant="light"
                  loading={trust.isPending && trust.variables?.body?.site === record.site}
                  onClick={() => {
                    trust.mutate({ path: { actor_id: actorId }, body: { site: record.site } });
                  }}
                >
                  {t("actors.identity.trust")}
                </Button>
              </Tooltip>
            )}
          </Group>
        );
      })}
      {trusted.map((site) => (
        <Group key={`trusted-${site}`} gap="xs" wrap="wrap">
          <SourcePageBadge site={site} url={pageUrls.get(site)} color="teal" />
          <Text size="sm" c="dimmed">
            {t("actors.identity.trustedSite")}
          </Text>
          <Button
            size="compact-xs"
            variant="light"
            loading={untrust.isPending && untrust.variables?.path.site === site}
            onClick={() => {
              untrust.mutate({ path: { actor_id: actorId, site } });
            }}
          >
            {t("actors.identity.untrust")}
          </Button>
        </Group>
      ))}
    </Stack>
  );
}
