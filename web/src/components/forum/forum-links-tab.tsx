import {
  Alert,
  Anchor,
  Badge,
  Button,
  Center,
  Group,
  Loader,
  Paper,
  Stack,
  Switch,
  Text,
  TextInput,
  Tooltip,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import {
  IconAlertCircle,
  IconCopy,
  IconDownload,
  IconExternalLink,
  IconFilter,
  IconHash,
  IconLink,
  IconListNumbers,
  IconPhotoOff,
  IconPlus,
} from "@tabler/icons-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  addForumTrackingMutation,
  forumStatusQueryKey,
  listForumLinksOptions,
  listForumLinksQueryKey,
  listForumTrackingQueryKey,
  listTasksQueryKey,
} from "@/client/@tanstack/react-query.gen";
import type { ForumLinkGroup, ForumLinkItem, ForumSource } from "@/client/types.gen";
import { BrowseFilterPanel, BrowseFilterSection } from "@/components/common/browse-filter-panel";
import { EmptyState } from "@/components/common/empty-state";
import { EnumToggle } from "@/components/common/enum-toggle";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { ListToolbar } from "@/components/common/list-toolbar";
import { TabToolbar } from "@/components/common/tab-toolbar";
import { extractErrorMessage } from "@/lib/api-error";
import { copyText } from "@/lib/clipboard";
import { FORUM_SOURCES } from "@/lib/exhaustive-maps";
import { notificationColor, toneColor } from "@/lib/ui-colors";
import { useLocalPref } from "@/lib/ui-prefs";
import { useUrlPage, useSearchUpdater, useRawSearchValue } from "@/lib/url-state";

const PAGE_SIZE = 20;

/** 按空格 / 逗号 / 顿号 / 换行切开用户输入的番号. */
function splitNumbers(text: string): string[] {
  return text
    .split(/[\s,，、;；]+/)
    .map((item) => item.trim())
    .filter((item) => item.length > 0);
}

export function ForumLinksTab() {
  const { t } = useTranslation(["forum", "common"]);
  const [page, setPage] = useUrlPage();
  // 筛选存进地址 (番号 `number`、来源 `sources`), 刷新 / 返回不丢; 「只显示第一个有结果的源」是个人习惯, 存本机偏好.
  const patch = useSearchUpdater();
  const rawNumber = useRawSearchValue("number");
  const rawSources = useRawSearchValue("sources");
  const number =
    typeof rawNumber === "string"
      ? rawNumber
      : typeof rawNumber === "number"
        ? String(rawNumber)
        : "";
  const sources = FORUM_SOURCES.filter(
    (source) => typeof rawSources === "string" && rawSources.split(",").includes(source),
  );
  const [firstOnly, setFirstOnly] = useLocalPref("forum.links.firstOnly", false);
  const setNumber = (value: string) =>
    patch({ number: value === "" ? undefined : value, page: undefined });
  const setSources = (next: ForumSource[]) =>
    patch({ sources: next.length === 0 ? undefined : next.join(","), page: undefined });
  const query = useQuery(
    listForumLinksOptions({
      query: {
        number: number.trim() || undefined,
        source: sources.length > 0 ? sources : undefined,
        first_only: firstOnly,
        limit: PAGE_SIZE,
        offset: (page - 1) * PAGE_SIZE,
      },
    }),
  );
  const data = query.data;
  const filtered = sources.length > 0 || firstOnly || number.trim().length > 0;
  const [filterOpen, setFilterOpen] = useState(filtered); // 带着上次的筛选进来时直接展开, 看得见才清得掉
  const clearFilters = () => {
    patch({ sources: undefined, number: undefined, page: undefined });
    setFirstOnly(false);
  };
  return (
    <Stack gap="md" style={{ flex: 1, minHeight: 0 }}>
      <TabToolbar
        start={
          <>
            <HintedActionIcon
              size={36}
              variant={filtered ? "filled" : "default"}
              label={t("forum:links.filter.title")}
              onClick={() => setFilterOpen((open) => !open)}
            >
              <IconFilter size={16} />
            </HintedActionIcon>
            {data && (
              <Text size="sm" c="dimmed">
                {t("forum:links.count", { count: data.link_total })}
              </Text>
            )}
          </>
        }
      />
      <BrowseFilterPanel opened={filterOpen}>
        <BrowseFilterSection label={t("forum:links.filter.number")} icon={<IconHash size={16} />}>
          <TextInput
            size="sm"
            aria-label={t("forum:links.filter.number")}
            value={number}
            onChange={(event) => {
              setNumber(event.currentTarget.value);
            }}
          />
        </BrowseFilterSection>
        <BrowseFilterSection label={t("forum:links.filter.sources")} icon={<IconLink size={16} />}>
          <EnumToggle
            multiple
            options={FORUM_SOURCES}
            value={sources}
            getLabel={(source) => t(`forum:links.source.${source}`)}
            onChange={(next) => {
              setSources(next);
            }}
            ariaLabel={t("forum:links.filter.sources")}
          />
        </BrowseFilterSection>
        <BrowseFilterSection
          label={t("forum:links.filter.firstOnly")}
          icon={<IconListNumbers size={16} />}
        >
          <Switch
            label={t("forum:links.filter.firstOnly")}
            description={t("forum:links.filter.firstOnlyHint")}
            checked={firstOnly}
            onChange={(event) => {
              setFirstOnly(event.currentTarget.checked);
              setPage(1);
            }}
          />
        </BrowseFilterSection>
      </BrowseFilterPanel>
      <AddNumbers />
      {query.isLoading && (
        <Center>
          <Loader size="sm" />
        </Center>
      )}
      {query.error && (
        <Alert
          color={toneColor("danger")}
          variant="light"
          title={t("forum:links.loadFailed")}
          icon={<IconAlertCircle size={16} />}
        >
          <Group gap="sm" wrap="wrap">
            <Text size="sm">{extractErrorMessage(query.error, t("forum:links.loadFailed"))}</Text>
            <Button size="xs" variant="default" onClick={() => void query.refetch()}>
              {t("forum:links.retry")}
            </Button>
          </Group>
        </Alert>
      )}
      {data && data.total === 0 && (
        <EmptyState
          variant={filtered ? "filtered" : "empty"}
          message={filtered ? undefined : t("forum:links.empty")}
          onClearFilters={clearFilters}
        />
      )}
      {data && data.total > 0 && (
        <ListToolbar
          totalPages={Math.max(1, Math.ceil(data.total / PAGE_SIZE))}
          page={page}
          onChange={setPage}
        >
          <Stack gap="md">
            {data.items.map((group) => (
              <GroupCard key={group.number} group={group} />
            ))}
          </Stack>
        </ListToolbar>
      )}
    </Stack>
  );
}

function AddNumbers() {
  const { t } = useTranslation("forum");
  const queryClient = useQueryClient();
  const [text, setText] = useState("");
  const add = useMutation({
    ...addForumTrackingMutation(),
    onSuccess: (result) => {
      const queued = result.task_id != null;
      notifications.show({
        message: t(queued ? "links.add.addedQueued" : "links.add.added", { count: result.added }),
        color: notificationColor(queued ? "submitted" : "success"),
      });
      setText("");
      void queryClient.invalidateQueries({ queryKey: listForumTrackingQueryKey() });
      void queryClient.invalidateQueries({ queryKey: listForumLinksQueryKey() });
      void queryClient.invalidateQueries({ queryKey: forumStatusQueryKey() });
      void queryClient.invalidateQueries({ queryKey: listTasksQueryKey() });
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("links.add.failed")),
        color: notificationColor("error"),
      }),
  });
  const numbers = splitNumbers(text);
  const submit = () => {
    if (numbers.length > 0) add.mutate({ body: { numbers, search_now: true } });
  };
  return (
    <Group gap="xs" align="flex-end" wrap="wrap">
      <TextInput
        size="sm"
        style={{ flex: "1 1 18rem" }}
        placeholder={t("links.add.placeholder")}
        value={text}
        onChange={(event) => setText(event.currentTarget.value)}
        onKeyDown={(event) => {
          if (event.key === "Enter") submit();
        }}
      />
      <Button
        size="sm"
        leftSection={<IconPlus size={16} />}
        loading={add.isPending}
        disabled={numbers.length === 0}
        onClick={submit}
      >
        {t("links.add.button")}
      </Button>
    </Group>
  );
}

function GroupCard({ group }: { group: ForumLinkGroup }) {
  const { t } = useTranslation("forum");
  return (
    <Paper withBorder radius="md" p="md">
      <Stack gap="xs">
        <Group gap="xs" wrap="wrap">
          <Text fw={600}>{group.number}</Text>
          {group.has_subtitle && (
            <Badge color={toneColor("success")} variant="light">
              {t("links.hasSubtitle")}
            </Badge>
          )}
        </Group>
        {group.links.map((link) => (
          <LinkRow key={link.id} link={link} />
        ))}
      </Stack>
    </Paper>
  );
}

function CopyButton({ text }: { text: string }) {
  const { t } = useTranslation("forum");
  return (
    <Button
      size="compact-xs"
      variant="light"
      leftSection={<IconCopy size={14} />}
      style={{ flexShrink: 0 }}
      onClick={() => {
        void copyText(text).then((ok) =>
          notifications.show({
            message: ok ? t("links.copied") : t("links.copyFailed"),
            color: notificationColor(ok ? "success" : "error"),
          }),
        );
      }}
    >
      {t("links.copy")}
    </Button>
  );
}

const postHref = (resourceId: string) =>
  `/api/forum/resources/${encodeURIComponent(resourceId)}/open`;

/** 打开原帖: 新标签页, 只在用户点击时打开. */
function PostLinkButton({ resourceId, label }: { resourceId: string; label: string }) {
  return (
    <HintedActionIcon
      component="a"
      href={postHref(resourceId)}
      target="_blank"
      rel="noopener noreferrer"
      variant="subtle"
      size="sm"
      label={label}
    >
      <IconExternalLink size={14} />
    </HintedActionIcon>
  );
}

function LinkRow({ link }: { link: ForumLinkItem }) {
  const { t } = useTranslation("forum");
  const isQr = link.source === "baidu_qr";
  const isSubtitle = link.source === "subtitle";
  const alsoIn = link.also_in ?? [];
  // 二维码链接里带的提取码; 与帖子里写的相同就不重复显示
  const qrCode =
    link.decoded_code && link.decoded_code !== link.extract_code ? link.decoded_code : null;
  return (
    <Stack gap={4}>
      <Group gap="xs" wrap="nowrap" align="center">
        <Badge style={{ flexShrink: 0 }}>{t(`links.source.${link.source}`)}</Badge>
        {link.quality !== "unknown" && (
          <Badge color="grape" variant="light" style={{ flexShrink: 0 }}>
            {t(`links.quality.${link.quality}`)}
          </Badge>
        )}
        {link.volume && (
          <Badge color={toneColor("neutral")} variant="light" style={{ flexShrink: 0 }}>
            {t(link.volume.guessed ? "links.volumeGuessed" : "links.volume", {
              index: link.volume.index,
              total: link.volume.total,
            })}
          </Badge>
        )}
        {link.together ? (
          <Badge color={toneColor("neutral")} variant="light" style={{ flexShrink: 0 }}>
            {t("links.together", { n: link.together })}
          </Badge>
        ) : null}
        {link.volume?.missing?.length ? (
          <Badge color={toneColor("warning")} variant="light" style={{ flexShrink: 0 }}>
            {t("links.volumeMissing", { volumes: link.volume.missing.join(", ") })}
          </Badge>
        ) : null}
        {isSubtitle ? (
          <>
            <Text size="sm" style={{ minWidth: 0, flex: 1 }} truncate>
              {t("links.subtitleName", { name: link.suggested_filename ?? "" })}
            </Text>
            <Button
              component="a"
              href={`/api/forum/links/${link.id}/file`}
              download
              size="compact-xs"
              variant="light"
              leftSection={<IconDownload size={14} />}
              style={{ flexShrink: 0 }}
            >
              {t("links.subtitleDownload")}
            </Button>
          </>
        ) : isQr && link.decoded_url ? (
          <>
            {/* 解出的链接只当文本显示、可复制, 不做成可点的链接 (二维码内容来自外部, 不自动打开) */}
            <Tooltip label={t("links.qrDecodedLink")}>
              <Text size="sm" style={{ minWidth: 0, flex: 1 }} truncate>
                {link.decoded_url}
              </Text>
            </Tooltip>
            <CopyButton text={link.decoded_url} />
          </>
        ) : isQr ? (
          <Text size="xs" c="dimmed" style={{ minWidth: 0 }} truncate>
            {link.title ?? ""}
          </Text>
        ) : (
          <>
            <Text size="sm" style={{ minWidth: 0, flex: 1 }} truncate>
              {link.value}
            </Text>
            <CopyButton text={link.value} />
          </>
        )}
        <PostLinkButton resourceId={link.resource_id} label={t("links.openPost")} />
      </Group>
      {isQr && <QrImage id={link.id} />}
      {alsoIn.length > 0 && (
        <Group gap={6} wrap="wrap">
          <Text size="xs" c="dimmed">
            {t("links.alsoIn")}
          </Text>
          {alsoIn.map((post) => (
            <Tooltip
              key={post.resource_id}
              label={t("links.openPostNamed", { title: post.title || post.resource_id })}
            >
              <Anchor
                size="xs"
                href={postHref(post.resource_id)}
                target="_blank"
                rel="noopener noreferrer"
              >
                {post.board_name || post.title || post.resource_id}
              </Anchor>
            </Tooltip>
          ))}
        </Group>
      )}
      {(link.extract_code || link.unzip_password || qrCode) && (
        <Group gap="md" wrap="wrap">
          {link.extract_code && (
            <Group gap={4} wrap="nowrap">
              <Text size="xs" c="dimmed">
                {t("links.extractCode")}: {link.extract_code}
              </Text>
              <CopyButton text={link.extract_code} />
            </Group>
          )}
          {qrCode && (
            <Group gap={4} wrap="nowrap">
              <Text size="xs" c="dimmed">
                {t("links.qrDecodedCode")}: {qrCode}
              </Text>
              <CopyButton text={qrCode} />
            </Group>
          )}
          {link.unzip_password && (
            <Group gap={4} wrap="nowrap">
              <Text size="xs" c="dimmed">
                {t("links.unzipPassword")}: {link.unzip_password}
              </Text>
              <CopyButton text={link.unzip_password} />
            </Group>
          )}
        </Group>
      )}
    </Stack>
  );
}

/** 二维码图片; 加载失败 (文件被删 / 接口 404) 时给占位, 不露出 alt 文本. */
function QrImage({ id }: { id: number }) {
  const { t } = useTranslation("forum");
  const [failed, setFailed] = useState(false);
  if (failed) {
    return (
      <Group
        gap="xs"
        wrap="nowrap"
        p="sm"
        style={{
          alignSelf: "flex-start",
          border: "1px dashed var(--mantine-color-default-border)",
          borderRadius: "var(--mantine-radius-md)",
        }}
      >
        <IconPhotoOff size={20} />
        <Text size="xs" c="dimmed">
          {t("links.qrMissing")}
        </Text>
      </Group>
    );
  }
  return (
    <img
      src={`/api/forum/links/${id}/image`}
      alt=""
      aria-label={t("links.qrAlt")}
      onError={() => setFailed(true)}
      style={{ maxWidth: 200, maxHeight: 200, objectFit: "contain", alignSelf: "flex-start" }}
    />
  );
}
