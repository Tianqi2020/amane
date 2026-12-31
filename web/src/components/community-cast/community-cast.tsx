// (fork) FC2 作品的「社区记载」出演者 (FC2CMADB / 素人系総合 wiki): 影片详情与演员页各一块, 接口见 api/routes/community_cast.py.
// 站内出演者没有依据字段, 主名常是卖家起的噱头名: 一律标「未经核实」; 只有对上演员库的写法才链到演员.
import { Anchor, Badge, Button, Group, Loader, Stack, Text, Tooltip } from "@mantine/core";
import { IconExternalLink, IconRefresh } from "@tabler/icons-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { useEffect, useRef, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import {
  discoverActorActressMutation,
  getActorCommunityWorksOptions,
  getActorCommunityWorksQueryKey,
  getFilmCommunityCastOptions,
  getFilmCommunityCastQueryKey,
  refreshActressWorksPageMutation,
  refreshFilmCommunityCastMutation,
} from "@/client/@tanstack/react-query.gen";
import type {
  ActorFc2CmadbActress,
  ActorFc2Work,
  CommunityActressItem,
  Fc2CmadbWork,
  FilmCastRecordModel,
  FilmCommunityCast as FilmCommunityCastData,
} from "@/client/types.gen";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { SettingsLink } from "@/components/common/settings-link";
import { FacetBadge } from "@/components/media/facet-badge";
import { useConfig } from "@/hooks/use-config";
import { notifications } from "@mantine/notifications";
import { extractErrorMessage } from "@/lib/api-error";
import { notificationColor } from "@/lib/ui-colors";

/** 与后端 `fc2_article_id` 同一口径的粗判: 只为不给非 FC2 片发请求, 准不准以接口的 `applicable` 为准. */
const FC2_NUMBER = /^fc2[\s_-]*(ppv[\s_-]*)?\d{5,}$/i;
/** 登录在「设置 › 账号与密钥」的 fc2ppvdb 那一行. */
const LOGIN_FIELD = "scraping.site_config.fc2ppvdb";
const FC2_ID = /(\d{5,})$/;

/** 库内写法 `FC2-<商品号>` → FC2 官方商品页. */
function fc2ProductUrl(number: string): string | null {
  const id = FC2_ID.exec(number)?.[1];
  return id ? `https://adult.contents.fc2.com/article/${id}/` : null;
}

/** 设置 `community_cast.open_fc2_page` (默认开): 片库里没有的 FC2 作品点编号是否打开 FC2 商品页. */
function useOpenFc2Page(): boolean {
  const { data } = useConfig();
  return data?.community_cast?.open_fc2_page ?? true;
}

/** 片库里没有的作品: 设置开着时链到 FC2 商品页 (新标签页), 否则只显示. */
function OutsideBadge({ number, label, color }: { number: string; label: string; color: string }) {
  const open = useOpenFc2Page();
  const url = open ? fc2ProductUrl(number) : null;
  return url ? (
    <Badge
      component="a"
      href={url}
      target="_blank"
      rel="noreferrer"
      variant="outline"
      color={color}
      size="sm"
      rightSection={<IconExternalLink size={10} />}
      style={{ cursor: "pointer", textDecoration: "none" }}
    >
      {label}
    </Badge>
  ) : (
    <Badge variant="outline" color={color} size="sm">
      {label}
    </Badge>
  );
}

function localTime(iso: string | null | undefined): string {
  if (!iso) return "";
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? iso : date.toLocaleString();
}

function Block({ label, children }: { label: string; children: ReactNode }) {
  const { t } = useTranslation("metadata");
  return (
    <div data-community-cast>
      <Group gap={6} wrap="nowrap" align="center" mb={4}>
        <Text size="xs" c="dimmed">
          {label}
        </Text>
        <Tooltip label={t("communityCast.unverifiedHint")} multiline w={280} withArrow>
          <Badge size="xs" variant="outline" color="gray">
            {t("communityCast.unverified")}
          </Badge>
        </Tooltip>
      </Group>
      {children}
    </div>
  );
}

function SourceLine({
  name,
  url,
  fetchedAt,
}: {
  name: string;
  url: string | null | undefined;
  fetchedAt?: string | null;
}) {
  const { t } = useTranslation("metadata");
  return (
    <Text size="xs" c="dimmed">
      {url ? (
        <Anchor href={url} target="_blank" rel="noreferrer" size="xs">
          {name} <IconExternalLink size={10} />
        </Anchor>
      ) : (
        name
      )}
      {fetchedAt ? ` · ${t("communityCast.fetchedAt", { time: localTime(fetchedAt) })}` : null}
    </Text>
  );
}

function ActressBadge({ item }: { item: CommunityActressItem }) {
  const { t } = useTranslation("metadata");
  const aliases = item.aliases.length > 0 ? item.aliases.join("、") : t("communityCast.noAliases");
  if (item.matches.length > 0) {
    return (
      <>
        {item.matches.map((match) => (
          <Tooltip
            key={match.actor_id}
            label={t("communityCast.film.matched", {
              written: match.written,
              name: item.name,
              aliases,
            })}
            multiline
            w={300}
            withArrow
          >
            <span>
              <FacetBadge kind="actor" id={match.actor_id} name={match.actor_name} />
            </span>
          </Tooltip>
        ))}
      </>
    );
  }
  const hint =
    item.ambiguous.length > 0
      ? t("communityCast.film.ambiguous", { names: item.ambiguous.join("、"), aliases })
      : t("communityCast.film.unmatched", { aliases });
  return (
    <Tooltip label={hint} multiline w={300} withArrow>
      <Badge
        component="a"
        href={item.url}
        target="_blank"
        rel="noreferrer"
        variant="outline"
        color="gray"
        size="sm"
        rightSection={<IconExternalLink size={10} />}
        style={{ cursor: "pointer", textDecoration: "none" }}
      >
        {item.name}
      </Badge>
    </Tooltip>
  );
}

function RecordBody({ record }: { record: FilmCastRecordModel }) {
  const { t } = useTranslation("metadata");
  if (record.state === "not_found")
    return <Text size="sm">{t("communityCast.film.notFound")}</Text>;
  if (record.state === "no_cast_field")
    return <Text size="sm">{t("communityCast.film.noCastField")}</Text>;
  if (record.actresses.length === 0) return <Text size="sm">{t("communityCast.film.empty")}</Text>;
  return (
    <Group gap={6}>
      {record.actresses.map((item) => (
        <ActressBadge key={item.actress_id} item={item} />
      ))}
    </Group>
  );
}

function LoginHint({ text }: { text: string }) {
  const { t } = useTranslation("metadata");
  return (
    <Group gap={6} wrap="nowrap">
      <Text size="sm" c="dimmed">
        {text}
      </Text>
      <SettingsLink
        section="accounts"
        field={LOGIN_FIELD}
        variant="text"
        label={t("communityCast.goLogin")}
      />
    </Group>
  );
}

/** 影片详情: FC2 番号才显示; 有登录 cookie 且没有记录 / 记录满 30 天时, 打开详情自动查一次. */
export function FilmCommunityCast({ number }: { number: string }) {
  const { t } = useTranslation(["metadata", "common"]);
  const queryClient = useQueryClient();
  const fc2 = FC2_NUMBER.test(number.trim());
  const options = { path: { number } };
  const query = useQuery({ ...getFilmCommunityCastOptions(options), enabled: fc2 });
  const refresh = useMutation({
    ...refreshFilmCommunityCastMutation(),
    onSuccess: (data: FilmCommunityCastData) => {
      queryClient.setQueryData(getFilmCommunityCastQueryKey(options), data);
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: notificationColor("error"),
      }),
  });
  const autoTried = useRef<string | null>(null);
  const data = query.data;
  const latest = refresh.data ?? data;

  const { mutate } = refresh;
  useEffect(() => {
    if (!data || !data.applicable || !data.cookie_configured || !data.due) return;
    if (autoTried.current === number) return; // 每部片只自动查一次, 失败了由用户点刷新
    autoTried.current = number;
    mutate({ path: { number } });
  }, [data, number, mutate]);

  if (!fc2 || !data || !data.applicable) return null;
  const record = latest?.record ?? null;
  const attempt = refresh.data?.attempt ?? null;
  const error = refresh.data?.error ?? null;

  return (
    <Block label={t("communityCast.film.label")}>
      <Stack gap={4}>
        {record ? (
          <RecordBody record={record} />
        ) : refresh.isPending ? (
          <Loader size="xs" />
        ) : !data.cookie_configured ? (
          <LoginHint text={t("communityCast.film.needLogin")} />
        ) : (
          <Text size="sm" c="dimmed">
            {t("communityCast.film.none")}
          </Text>
        )}
        {attempt === "login_expired" && <LoginHint text={t("communityCast.film.loginExpired")} />}
        {error && (
          <Text size="xs" c="red">
            {t("communityCast.film.failed", { reason: error })}
          </Text>
        )}
        <Group gap={4} wrap="nowrap">
          {record && (
            <SourceLine name="FC2CMADB" url={record.source_url} fetchedAt={record.fetched_at} />
          )}
          {data.cookie_configured && (
            <HintedActionIcon
              label={t("communityCast.film.refresh")}
              size="xs"
              variant="subtle"
              color="gray"
              loading={refresh.isPending}
              onClick={() => refresh.mutate(options)}
            >
              <IconRefresh size={12} />
            </HintedActionIcon>
          )}
        </Group>
      </Stack>
    </Block>
  );
}

function WorkBadge({ work, hint }: { work: ActorFc2Work; hint?: string }) {
  const badge =
    work.metadata_id != null ? (
      <Link
        to="/meta/$metadataId"
        params={{ metadataId: String(work.metadata_id) }}
        style={{ textDecoration: "none" }}
      >
        <Badge variant="light" size="sm" style={{ cursor: "pointer" }}>
          {work.number}
        </Badge>
      </Link>
    ) : (
      <OutsideBadge number={work.number} label={work.number} color="gray" />
    );
  return hint ? (
    <Tooltip label={hint} multiline w={280} withArrow>
      <span>{badge}</span>
    </Tooltip>
  ) : (
    badge
  );
}

function SiteWorkBadge({ work }: { work: Fc2CmadbWork }) {
  const { t } = useTranslation("metadata");
  const unknown = t("communityCast.actor.unknown");
  const hint = t("communityCast.actor.workHint", {
    title: work.title,
    date: work.release_date ?? unknown,
    seller: work.seller ?? unknown,
    runtime: work.runtime != null ? t("communityCast.actor.minutes", { n: work.runtime }) : unknown,
  });
  const label = work.removed ? `${work.number} · ${t("communityCast.actor.removed")}` : work.number;
  const badge =
    work.metadata_id != null ? (
      <Link
        to="/meta/$metadataId"
        params={{ metadataId: String(work.metadata_id) }}
        style={{ textDecoration: "none" }}
      >
        <Badge variant="light" size="sm" style={{ cursor: "pointer" }}>
          {label}
        </Badge>
      </Link>
    ) : (
      <OutsideBadge number={work.number} label={label} color={work.removed ? "red" : "gray"} />
    );
  return (
    <Tooltip label={hint} multiline w={320} withArrow>
      <span>{badge}</span>
    </Tooltip>
  );
}

/** 站内一位演员的作品列表: 从没取过且已登录时自动取第一页 (2 个请求), 其后由用户点「再取」一页一页取. */
function SiteActressWorks({
  actorId,
  actress,
  cookieConfigured,
}: {
  actorId: number;
  actress: ActorFc2CmadbActress;
  cookieConfigured: boolean;
}) {
  const { t } = useTranslation(["metadata", "common"]);
  const queryClient = useQueryClient();
  const refresh = useMutation({
    ...refreshActressWorksPageMutation(),
    onSuccess: () =>
      queryClient.invalidateQueries({
        queryKey: getActorCommunityWorksQueryKey({ path: { actor_id: actorId } }),
      }),
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: notificationColor("error"),
      }),
  });
  const { mutate } = refresh;
  const autoTried = useRef<number | null>(null);
  useEffect(() => {
    if (!cookieConfigured || actress.pages.length > 0) return;
    if (autoTried.current === actress.actress_id) return; // 每位只自动取一次, 失败了由用户点
    autoTried.current = actress.actress_id;
    mutate({ path: { actress_id: actress.actress_id } });
  }, [cookieConfigured, actress.actress_id, actress.pages.length, mutate]);

  const nextPage =
    actress.last_page != null
      ? Array.from({ length: actress.last_page }, (_, i) => i + 1).find(
          (page) => !actress.pages.includes(page),
        )
      : undefined;
  const attempt = refresh.data?.attempt ?? null;
  const error = refresh.data?.error ?? null;
  const aliases =
    actress.aliases.length > 0 ? actress.aliases.join("、") : t("communityCast.noAliases");
  const heading =
    actress.total != null
      ? t("communityCast.actor.siteActress", {
          name: actress.name,
          total: actress.total,
          shown: actress.works.length,
        })
      : t("communityCast.actor.siteActressUnfetched", { name: actress.name });

  return (
    <Stack gap={4}>
      <Group gap={4} wrap="nowrap">
        <Tooltip
          label={t("communityCast.actor.siteActressHint", {
            aliases,
            numbers: actress.linked_numbers.join("、"),
          })}
          multiline
          w={320}
          withArrow
        >
          <Text size="xs">{heading}</Text>
        </Tooltip>
        {cookieConfigured && (
          <HintedActionIcon
            label={t("communityCast.actor.refreshWorks")}
            size="xs"
            variant="subtle"
            color="gray"
            loading={refresh.isPending}
            onClick={() => refresh.mutate({ path: { actress_id: actress.actress_id } })}
          >
            <IconRefresh size={12} />
          </HintedActionIcon>
        )}
      </Group>
      {actress.works.length > 0 && (
        <Group gap={6}>
          {actress.works.map((work) => (
            <SiteWorkBadge key={work.number} work={work} />
          ))}
        </Group>
      )}
      {refresh.isPending && actress.works.length === 0 && <Loader size="xs" />}
      {attempt === "login_expired" && <LoginHint text={t("communityCast.film.loginExpired")} />}
      {attempt === "not_found" && <Text size="xs">{t("communityCast.actor.worksNotFound")}</Text>}
      {attempt === "no_works_field" && (
        <Text size="xs">{t("communityCast.actor.worksNoField")}</Text>
      )}
      {error && (
        <Text size="xs" c="red">
          {t("communityCast.actor.worksFailed", { reason: error })}
        </Text>
      )}
      <Group gap={6} wrap="nowrap">
        <SourceLine name="FC2CMADB" url={actress.url} fetchedAt={actress.fetched_at} />
        {cookieConfigured && nextPage != null && (
          <Button
            size="compact-xs"
            variant="subtle"
            loading={refresh.isPending}
            onClick={() =>
              refresh.mutate({
                path: { actress_id: actress.actress_id },
                query: { page: nextPage },
              })
            }
          >
            {t("communityCast.actor.nextPage")}
          </Button>
        )}
      </Group>
    </Stack>
  );
}

/** 还没对上站内演员时: 由用户点一下, 用 wiki 记载的几部作品反查 (每部 2 个请求), 对上就停. */
function DiscoverButton({ actorId, numbers }: { actorId: number; numbers: string[] }) {
  const { t } = useTranslation(["metadata", "common"]);
  const queryClient = useQueryClient();
  const discover = useMutation({
    ...discoverActorActressMutation(),
    onSuccess: () =>
      queryClient.invalidateQueries({
        queryKey: getActorCommunityWorksQueryKey({ path: { actor_id: actorId } }),
      }),
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: notificationColor("error"),
      }),
  });
  const result = discover.data;
  const expired = result?.attempts.some((a) => a === "login_expired") ?? false;
  return (
    <Stack gap={4}>
      <Group gap={6} wrap="nowrap">
        <Button
          size="compact-xs"
          variant="light"
          loading={discover.isPending}
          onClick={() => discover.mutate({ path: { actor_id: actorId } })}
        >
          {t("communityCast.actor.discover", { n: numbers.length })}
        </Button>
      </Group>
      {expired && <LoginHint text={t("communityCast.film.loginExpired")} />}
      {result?.error && (
        <Text size="xs" c="red">
          {t("communityCast.film.failed", { reason: result.error })}
        </Text>
      )}
      {result && !result.error && !expired && result.checked.length > 0 && (
        <Text size="xs" c="dimmed">
          {t("communityCast.actor.discoverNone", { n: result.checked.length })}
        </Text>
      )}
    </Stack>
  );
}

/** 演员页: wiki 记载的 FC2 作品与 FC2CMADB 站内演员的作品列表 (按番号反查过、对上她的作品已在列表里, 不另列); 都没有时不显示. */
export function ActorCommunityWorks({ actorId }: { actorId: number }) {
  const { t } = useTranslation("metadata");
  const { data } = useQuery(getActorCommunityWorksOptions({ path: { actor_id: actorId } }));
  if (!data || (!data.wiki && data.actresses.length === 0)) return null;
  return (
    <Block label={t("communityCast.actor.label")}>
      <Stack gap={8}>
        {data.wiki && (
          <Stack gap={4}>
            <Text size="xs">{t("communityCast.actor.wiki", { n: data.wiki.works.length })}</Text>
            <Group gap={6}>
              {data.wiki.works.map((work) => (
                <WorkBadge
                  key={work.number}
                  work={work}
                  hint={
                    work.metadata_id == null ? t("communityCast.actor.notInLibrary") : undefined
                  }
                />
              ))}
            </Group>
            <SourceLine
              name={t("communityCast.actor.wikiSource")}
              url={data.wiki.source_url}
              fetchedAt={data.wiki.fetched_at}
            />
          </Stack>
        )}
        {data.actresses.map((actress) => (
          <SiteActressWorks
            key={actress.actress_id}
            actorId={actorId}
            actress={actress}
            cookieConfigured={data.cookie_configured}
          />
        ))}
        {data.actresses.length === 0 &&
          data.discoverable.length > 0 &&
          (data.cookie_configured ? (
            <DiscoverButton actorId={actorId} numbers={data.discoverable} />
          ) : (
            <LoginHint text={t("communityCast.actor.needLogin")} />
          ))}
      </Stack>
    </Block>
  );
}
