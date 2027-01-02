import {
  Alert,
  Badge,
  Box,
  Button,
  Card,
  Group,
  Loader,
  Modal,
  Skeleton,
  Stack,
  Text,
  Title,
  Tooltip,
} from "@mantine/core";
import { useDisclosure } from "@mantine/hooks";
import { notifications } from "@mantine/notifications";
import {
  IconAlertCircle,
  IconCrop,
  IconExternalLink,
  IconFileInfo,
  IconFolders,
  IconPencil,
  IconPhotoOff,
  IconPlayerPlay,
  IconRefresh,
  IconStar,
  IconX,
} from "@tabler/icons-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { createFileRoute, useNavigate } from "@tanstack/react-router";
import type { ReactNode } from "react";
import { Suspense, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { z } from "zod";
import {
  batchMetadataMutation,
  batchMetadataUserTagsMutation,
  createUserTagsMutation,
  deleteMetadataMutation,
  getMetadataOptions,
  getMetadataQueryKey,
  getMovieCompilationHeadlineOptions, // (fork)
  listFacetsOptions,
  listFacetsQueryKey,
  listMetadataQueryKey,
  setMetadataLocksMutation,
  submitTaskMutation,
  updateMetadataMutation,
} from "@/client/@tanstack/react-query.gen";
import { getMetadataSchema } from "@/client/sdk.gen";
import type { MetadataField, MetadataResponse } from "@/client/types.gen";
import { QueryError } from "@/components/common/query-error";
import { FacetBadge } from "@/components/media/facet-badge";
import { FavoriteStarButton } from "@/components/media/favorite-star";
import { WantedButton } from "@/components/media/wanted-button"; // (fork)
import { LockChip, LockToggle, type LockProps } from "@/components/media/field-lock";
import { UserTagActions } from "@/components/media/user-tag-add";
import { UserRatingInput } from "@/components/media/user-rating-input";
import { VrBadge } from "@/components/media/vr-badge";
import { FanartLightbox, FanartStrip } from "@/components/media/fanart-lightbox";
import { PerformerFlagNotice } from "@/components/media/performer-flag-hint";
import { FilmCommunityCast } from "@/components/community-cast/community-cast"; // (fork)
import { CoverMarks } from "@/components/cover-marks/cover-marks"; // (fork)
import { phaseMarks } from "@/components/cover-marks/movie-marks"; // (fork)
import { FilePhaseBadges } from "@/components/media/file-phase-badges";
import { MetadataImageImportMenu } from "@/components/media/image-import";
import { PosterCropDialog } from "@/components/media/poster-crop-dialog";
import { MetaDownloadControl } from "@/components/downloads/meta-download";
import { DiscardedPanel, RestoreInternalCard, useDiscardFilm } from "@/components/metadata/discard";
import { AddSourceModal } from "@/components/compilation/add-source-modal"; // (fork)
import { CompilationHeadline } from "@/components/compilation/compilation-badges"; // (fork)
import {
  CompilationContainers,
  CompilationSources,
} from "@/components/compilation/compilation-tab"; // (fork)
import { ContentOverlapHeadline } from "@/components/compilation/content-overlap-headline"; // (fork)
import { containersTabKey, sourcesTabKey } from "@/lib/compilation-overlap"; // (fork)
import { FILM_TABS, FilmDetailTabs } from "@/components/metadata/detail-tabs"; // (fork)
import { FilmMoreMenu } from "@/components/metadata/film-more-menu"; // (fork)
import { LineagePanel } from "@/components/metadata/lineage-panel";
import { ReleaseVersionField } from "@/components/metadata/release-version-field"; // (fork) 影片版本
import { OutputsPanel } from "@/components/metadata/outputs-panel";
import { PinnedUrlsPanel } from "@/components/metadata/pinned-urls-panel"; // (fork)
import { SourceGapCompleteness, SourceGapPanel } from "@/components/metadata/source-gap-panel"; // (fork)
import { Cloud115MoviePanel } from "@/components/cloud115/movie-panel"; // (fork)
import { useWideStills } from "@/components/metadata/wide-stills"; // (fork)
import { MergeDialog } from "@/components/metadata/merge-dialog";
import { type JSONSchemaObject, resolveSchema } from "@/components/schema-form/schema";
import { SchemaForm } from "@/components/schema-form/schema-form";
import { useConfig } from "@/hooks/use-config"; // (fork)
import { extractErrorMessage } from "@/lib/api-error";
import { trailerOrigin } from "@/lib/media/trailer-origin"; // (fork)
import { confirm } from "@/lib/confirm";
import { USER_TAG_FACET_LIST } from "@/lib/facets";
import { LOCKABLE_FIELDS } from "@/lib/media/metadata-fields";
import { formatFileSize, proxyImageUrl } from "@/lib/utils";
import { mediaFileStatusColor } from "@/lib/ui-colors";
import { PageHeader } from "@/components/common/page-header";
import { UndoRecordsModal } from "@/components/undo/undo-records-panel";
import { LocalizedHeadingTitle } from "@/components/localized-names/localized-name-editor"; // (fork)
import { ProxyImage } from "@/components/media/proxy-image";
import { CommentSection } from "@/components/media/comment-section";
import { UnmaskEvidenceCard } from "@/components/reviews/unmask-reviews";
import { PlaybackPanel } from "@/components/media/playback-panel";
import { useFeatureVisible } from "@/lib/feature-visibility"; // (fork)
import { LazyPlaybackPlayer } from "@/components/media/playback-player-lazy";
import type { SeekRequest } from "@/components/media/playback-player";
import { SplitButton } from "@/components/common/split-button";
import {
  SCRAPE_NORMAL,
  scrapeBody,
  scrapeSitesChoice,
  useScrapeItemDefs,
  useScrapeSitesPicker,
  type ScrapeChoice,
} from "@/components/media/scrape-parts";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { OriginCrumb } from "@/components/common/origin-crumb";
import { originSearchParam, useCurrentOrigin } from "@/lib/origin";

/**
 * `t` 是评论时间戳跳转的目标秒数: 写进地址栏以便分享与刷新后定位, 因此可以非整数以外的任何值
 * 都按未提供处理.
 */
const metaDetailSearchSchema = z.object({
  t: z.coerce.number().int().min(0).optional().catch(undefined),
  /** (fork) 下半部的页签, 缺省是第一个. */
  tab: z.enum(FILM_TABS).optional().catch(undefined),
  /** (fork) 来处: 从别的功能页点进来时的站内地址, 面包屑第一节据此指回去. */
  from: originSearchParam,
});

export const Route = createFileRoute("/meta/$metadataId")({
  validateSearch: metaDetailSearchSchema,
  component: TitleDetailPage,
});

function formatRuntime(minutes?: number | null): string | null {
  if (!minutes) return null;
  const h = Math.floor(minutes / 60);
  const m = minutes % 60;
  return h > 0 ? `${h}h ${m}m` : `${m}m`;
}

/**
 * 预告片地址的媒体类型.
 * 来源给出的地址大多是直链 MP4, 少数是 HLS 播放列表. 判据只取路径后缀, 并且偏向直链: 误判为 HLS 会把可以
 * 直接播放的地址交给 hls.js (经 XHR 取分片, 需要上游允许跨源), 漏判在 Android 与 iOS 上仍由内核原生播放.
 */
function trailerKind(url: string): "video" | "hls" {
  try {
    return new URL(url).pathname.toLowerCase().endsWith(".m3u8") ? "hls" : "video";
  } catch {
    // 地址不能解析时按直链处理.
    return "video";
  }
}

function FieldBlock({
  label,
  children,
  lock,
}: {
  label: string;
  children: ReactNode;
  lock?: LockProps<MetadataField>;
}) {
  return (
    <div>
      <Group gap={4} wrap="nowrap" align="center">
        <Text size="xs" c="dimmed">
          {label}
        </Text>
        {lock && <LockToggle {...lock} />}
      </Group>
      <div>{children}</div>
    </div>
  );
}

function TitleDetailPage() {
  const { metadataId } = Route.useParams();
  const { from } = Route.useSearch();
  const { t } = useTranslation(["metadata", "library", "common"]);
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const here = useCurrentOrigin();
  const [editOpen, setEditOpen] = useState(false);
  const [mergeOpen, setMergeOpen] = useState(false);
  const [addSourceOpen, setAddSourceOpen] = useState(false); // (fork)
  const [historyOpen, setHistoryOpen] = useState(false); // (fork)
  const [cropOpen, setCropOpen] = useState(false);
  const [coverLightboxOpen, coverLightbox] = useDisclosure(false);
  const [shownStills, setShownStills] = useState(0); // (fork) 剧照里能加载的张数
  const stillsLayout = useWideStills(); // (fork) 剧照够低时占整页宽
  const [playingTrailer, setPlayingTrailer] = useState(false);
  // 播放失败的预告片地址: 只对该地址有效, 记录之外 (条目切换或重新刮削换了地址) 一律不算失败.
  const [failedTrailerUrl, setFailedTrailerUrl] = useState<string | null>(null);
  const [thumbBroken, setThumbBroken] = useState(false);
  const [posterBroken, setPosterBroken] = useState(false);
  // 评论时间戳的跳转: 本地请求负责即时响应 (同一秒连点也要重新触发), 地址栏的 `t` 负责分享与刷新定位.
  const [seekRequest, setSeekRequest] = useState<SeekRequest | null>(null);
  const [canSeek, setCanSeek] = useState(false);
  const showPlayback = useFeatureVisible("playback"); // (fork)
  const trailerMuted = useConfig().data?.ui?.trailer_muted ?? true; // (fork)
  const showComments = useFeatureVisible("comments"); // (fork)
  const seekFromUrlRef = useRef<number | null>(null);
  // 跳转请求在处理之后会被清空, 因此 nonce 不能取自请求本身: 每次都从 1 重新计数时, 播放器会把
  // 新请求当成已处理的那一条而忽略. 计数只增不减, 见 `SeekRequest`.
  const seekNonceRef = useRef(0);
  const { t: urlSeekSeconds } = Route.useSearch();

  useEffect(() => {
    if (urlSeekSeconds == null || seekFromUrlRef.current === urlSeekSeconds) {
      return;
    }
    seekFromUrlRef.current = urlSeekSeconds;
    seekNonceRef.current += 1;
    setSeekRequest({ seconds: urlSeekSeconds, nonce: seekNonceRef.current });
  }, [urlSeekSeconds]);

  const requestSeek = useCallback(
    // (fork) 从别的页签跳到某一段时, 连同播放所在的页签一起切过去
    (seconds: number, tab?: "watch") => {
      seekFromUrlRef.current = seconds;
      seekNonceRef.current += 1;
      setSeekRequest({ seconds, nonce: seekNonceRef.current });
      // replace: 时间戳是定位而不是导航, 不该在历史里堆一串记录.
      // resetScroll: 路由默认在位置提交后把页面滚动到顶部, 与定位的语义冲突; 滚动由播放器按需调整.
      void navigate({
        from: Route.fullPath, // (fork) `tab` 与别页的同名参数取值不同, 要指明是本页的地址参数
        to: "/meta/$metadataId",
        params: { metadataId },
        search: (prev) => ({ ...prev, t: seconds, ...(tab && { tab }) }),
        replace: true,
        resetScroll: false,
      });
    },
    [metadataId, navigate],
  );

  const playFrom = (seconds: number) => requestSeek(seconds, "watch"); // (fork)

  const id = Number(metadataId);
  const validId = Number.isInteger(id) && id > 0;
  const [prevId, setPrevId] = useState(id);
  // (fork) 网址里的编号不是数字时 id 为 NaN, 须按 Object.is 比较.
  if (!Object.is(id, prevId)) {
    setPrevId(id);
    setPlayingTrailer(false);
    setThumbBroken(false);
    setPosterBroken(false);
  }

  const detailQuery = useQuery({
    ...getMetadataOptions({ path: { metadata_id: id } }),
    enabled: validId,
  });
  const { data, isLoading, isError } = detailQuery;

  const invalidateDetail = () => {
    void queryClient.invalidateQueries({
      queryKey: getMetadataQueryKey({ path: { metadata_id: id } }),
    });
  };

  const scrapeMutation = useMutation({
    ...submitTaskMutation(),
    onSuccess: () => {
      notifications.show({
        message: t("common:toast.scrapeStarted"),
        color: "blue",
      });
      void queryClient.invalidateQueries({ queryKey: listMetadataQueryKey() });
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });

  const discard = useDiscardFilm(id); // (fork)
  // (fork) 「被收录」页签的叫法要看收录方的种类; 与页头、页签共用缓存.
  const { data: compilationHeadline } = useQuery(
    getMovieCompilationHeadlineOptions({ path: { metadata_id: id } }),
  );
  const sitesPicker = useScrapeSitesPicker();
  const scrapeDefs = useScrapeItemDefs();
  const scrapeItems = [
    ...scrapeDefs.whole.filter((it) => it.key !== "normal"),
    ...scrapeDefs.parts,
  ];
  const runScrape = (number: string, choice: ScrapeChoice) =>
    scrapeMutation.mutate({
      body: { type: "scrape", number, ...scrapeBody(choice) },
    });

  const deleteMutation = useMutation({
    ...deleteMetadataMutation(),
    onSuccess: () => {
      notifications.show({
        message: t("common:toast.metadataDeleted"),
        color: "teal",
      });
      void queryClient.invalidateQueries({ queryKey: listMetadataQueryKey() });
      void navigate({ to: "/meta" });
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });

  async function handleDelete() {
    const ok = await confirm({
      title: t("common:actions.delete"),
      // (fork) 显示认得出的番号, 不是内部 id.
      message: t("confirmDelete", { name: data?.metadata.number || `#${id}` }),
      confirmLabel: t("common:actions.delete"),
    });
    if (!ok) return;
    deleteMutation.mutate({ path: { metadata_id: id } });
  }

  const { data: userTagOptions } = useQuery(listFacetsOptions(USER_TAG_FACET_LIST));
  const { data: rawSchema } = useQuery({
    queryKey: ["metadata-schema"],
    queryFn: async () => {
      const { data: schemaData } = await getMetadataSchema();
      // OpenAPI schema 运行时对象 → Schema 表单内部类型.
      return schemaData as JSONSchemaObject;
    },
  });
  const editSchema = useMemo(
    () => (rawSchema ? resolveSchema(rawSchema, rawSchema) : null),
    [rawSchema],
  );

  const updateMutation = useMutation({
    ...updateMetadataMutation(),
    onSuccess: () => {
      notifications.show({
        message: t("common:toast.metadataUpdated"),
        color: "teal",
      });
      setEditOpen(false);
      invalidateDetail();
      void queryClient.invalidateQueries({ queryKey: listMetadataQueryKey() });
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });

  const ensureTagsMutation = useMutation(createUserTagsMutation());
  const applyTagsMutation = useMutation(batchMetadataUserTagsMutation());

  const favoriteMutation = useMutation({
    ...batchMetadataMutation(),
    onSuccess: () => {
      invalidateDetail();
      void queryClient.invalidateQueries({ queryKey: listMetadataQueryKey() });
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });

  const [pendingLock, setPendingLock] = useState<MetadataField | null>(null);
  const [lockTarget, setLockTarget] = useState<{
    id: number;
    fields: MetadataField[];
  } | null>(null);
  // 锁写入串行化: 在途点击合并为最后目标, 结算后补发.
  const queuedLocksRef = useRef<{
    id: number;
    fields: MetadataField[];
    markUser: MetadataField[];
  } | null>(null);
  const lockMutation = useMutation({
    ...setMetadataLocksMutation(),
    onSuccess: async (_data, variables) => {
      // 失效按本次请求的条目; 等重取完成再撤销乐观显示, 避免图标回退翻转.
      await queryClient.invalidateQueries({
        queryKey: getMetadataQueryKey({
          path: { metadata_id: variables.path.metadata_id },
        }),
      });
    },
    onError: (err) => {
      queuedLocksRef.current = null;
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      });
    },
    onSettled: () => {
      const queued = queuedLocksRef.current;
      queuedLocksRef.current = null;
      if (queued) {
        // 条目已切换时按原条目补发.
        lockMutation.mutate({
          path: { metadata_id: queued.id },
          body: { fields: queued.fields, mark_user: queued.markUser },
        });
        return;
      }
      setPendingLock(null);
      setLockTarget(null);
    },
  });
  const serverLockedFields = useMemo(
    () => new Set<MetadataField>(data?.metadata.locked_fields ?? []),
    [data?.metadata.locked_fields],
  );
  // 乐观显示目标集合; 在途状态不扩散到其它锁控件.
  const lockedFields = useMemo(
    () =>
      lockTarget && lockTarget.id === id
        ? new Set<MetadataField>(lockTarget.fields)
        : serverLockedFields,
    [lockTarget, id, serverLockedFields],
  );

  async function handleAddTags(selection: { tagIds: number[]; createNames: string[] }) {
    const names = [
      ...new Set(
        selection.createNames.map((name) => name.trim()).filter((name) => name.length > 0),
      ),
    ];
    if (selection.tagIds.length === 0 && names.length === 0) return;
    try {
      // 新建与挂载各一次请求: 名称 → id 由批量创建端点取回, 已存在的名称直接复用
      let createdIds: number[] = [];
      let created = 0;
      if (names.length > 0) {
        const ensured = await ensureTagsMutation.mutateAsync({
          body: { names },
        });
        createdIds = ensured.items.map((tag) => tag.id);
        created = ensured.created;
        // 标签此刻已落库; created 为 0 也可能是别人刚建的同名行落在候选之外, 故一律重取
        void queryClient.invalidateQueries({
          queryKey: listFacetsQueryKey(USER_TAG_FACET_LIST),
        });
      }
      await applyTagsMutation.mutateAsync({
        body: {
          ids: [id],
          user_tag_ids: [...selection.tagIds, ...createdIds],
          action: "attach",
        },
      });
      notifications.show({
        message: created > 0 ? t("common:toast.userTagCreated") : t("common:toast.userTagAttached"),
        color: "teal",
      });
      invalidateDetail();
    } catch (err) {
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      });
    }
  }

  async function handleDetachTags(tagIds: number[]) {
    if (tagIds.length === 0) return;
    try {
      await applyTagsMutation.mutateAsync({
        body: { ids: [id], user_tag_ids: tagIds, action: "detach" },
      });
      notifications.show({
        message: t("common:toast.userTagDetached"),
        color: "teal",
      });
      invalidateDetail();
    } catch (err) {
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      });
    }
  }

  if (!validId) {
    return (
      <Alert color="red" icon={<IconAlertCircle size={18} />}>
        {t("invalidId")}
      </Alert>
    );
  }

  if (isLoading) {
    return <Loader />;
  }

  // (fork) 读取失败给出原因和重试, 不一律说成「未找到影片」.
  if (isError && !data) {
    return <QueryError error={detailQuery.error} onRetry={() => void detailQuery.refetch()} />;
  }

  if (!data) {
    return (
      <Alert color="red" icon={<IconAlertCircle size={18} />}>
        {t("notFound")}
      </Alert>
    );
  }

  const item: MetadataResponse = data.metadata;
  // 详情只展示一张主图: 优先横版封面 (thumb), 失败或不存在时回退竖版海报.
  const thumbSrc = item.thumb_url ?? item.thumb_urls?.[0] ?? null;
  const posterSrc = item.poster_url ?? item.poster_urls?.[0] ?? null;
  const coverSrc =
    thumbSrc && !thumbBroken ? thumbSrc : posterSrc && !posterBroken ? posterSrc : null;
  const coverUrl = proxyImageUrl(coverSrc);
  const coverFailed = Boolean((thumbSrc || posterSrc) && !coverUrl);
  // 取成局部量, 供播放分支在回调里引用 (属性访问的收窄不进闭包).
  // 本地已下载的预告片优先: 断网或换了出口时线上地址放不了.
  // (fork) 弃置片不提供播放: 本机预告片已打进 .internal
  const trailerUrl = item.discarded_at
    ? null
    : (data.trailer_local_url ?? item.trailer_url ?? null);
  const trailerNote = item.discarded_at ? null : trailerOrigin(item.trailer_url); // (fork)
  const hasExtrafanart = item.extrafanart && item.extrafanart.length > 0;
  const runtime = formatRuntime(item.runtime);

  function applyLocks(
    fields: readonly MetadataField[],
    pending: MetadataField | null = null,
    markUser: readonly MetadataField[] = [],
  ) {
    const target = [...fields];
    setPendingLock(pending);
    setLockTarget({ id, fields: target });
    if (lockMutation.isPending) {
      queuedLocksRef.current = { id, fields: target, markUser: [...markUser] };
      return;
    }
    lockMutation.mutate({
      path: { metadata_id: id },
      body: { fields: target, mark_user: [...markUser] },
    });
  }

  function toggleLock(field: MetadataField) {
    const next = new Set(lockedFields);
    if (next.has(field)) {
      next.delete(field);
    } else {
      next.add(field);
    }
    applyLocks(
      LOCKABLE_FIELDS.filter((candidate) => next.has(candidate)),
      field,
    );
  }

  const lockProps = (field: MetadataField): LockProps<MetadataField> => ({
    field,
    locked: lockedFields.has(field),
    busy: pendingLock === field,
    onToggleLock: toggleLock,
  });

  function handleCoverError() {
    if (coverSrc && coverSrc === thumbSrc) {
      setThumbBroken(true);
      return;
    }
    if (coverSrc && coverSrc === posterSrc) {
      setPosterBroken(true);
    }
  }

  // 失败记录按地址判定, 因此重新打开同一个地址时必须清除, 否则会直接显示上次的提示.
  function openTrailer() {
    setFailedTrailerUrl(null);
    setPlayingTrailer(true);
  }

  const trailerPlayButton =
    trailerUrl != null ? (
      <HintedActionIcon
        label={t("detail.playTrailer")}
        variant="filled"
        color="dark"
        radius="xl"
        size={56}
        onClick={openTrailer}
        style={{
          position: "absolute",
          top: "50%",
          left: "50%",
          transform: "translate(-50%, -50%)",
          opacity: 0.88,
          zIndex: 1,
        }}
      >
        <IconPlayerPlay size={28} />
      </HintedActionIcon>
    ) : null;
  // (fork) 备用来源的预告标出处
  const trailerOriginBadge = trailerNote ? (
    <Badge
      size="sm"
      variant="filled"
      color="dark"
      style={{ position: "absolute", left: 8, bottom: 8, zIndex: 1, textTransform: "none" }}
    >
      {trailerNote.kind === "javdb"
        ? t("detail.trailerFromJavdb")
        : trailerNote.lines
          ? t("detail.trailerFromArchiveLines", { lines: trailerNote.lines })
          : t("detail.trailerFromArchive")}
    </Badge>
  ) : null;

  // (fork) 可用/总数: 只显示能加载的图, 下不到的不出框.
  const stills = (
    <FieldBlock
      label={`${t("detail.fields.extrafanart")} (${shownStills}/${item.extrafanart?.length})`}
      lock={lockProps("extrafanart")}
    >
      <FanartStrip images={item.extrafanart ?? []} hideFailed onShownChange={setShownStills} />
    </FieldBlock>
  );

  return (
    // 下沿留出的空白比其余三边大得多: 滚到底时末尾的卡片不贴视口底边, 还能再滚一截.
    <Stack gap="md" pb="calc(var(--amane-vh) * 0.1)">
      {/* (fork) 界面统一: 动作与面包屑移到页头 (PageHeader), 原来在信息列底部. */}
      <PageHeader
        breadcrumbs={[
          <OriginCrumb
            key="meta"
            from={from}
            fallbackTo="/meta"
            fallbackLabel={t("common:nav.meta")}
          />,
        ]}
        title={
          <Group component="span" gap="xs" align="center" wrap="nowrap">
            <Text component="span" inherit ff="monospace">
              {item.number}
            </Text>
            {item.variant ? (
              <Text component="span" size="sm" c="dimmed" title={t("detail.variantHint")}>
                ({item.variant})
              </Text>
            ) : null}
            <FavoriteStarButton
              isFavorite={item.is_favorite}
              loading={favoriteMutation.isPending}
              iconSize={20}
              onToggle={() =>
                favoriteMutation.mutate({
                  body: {
                    ids: [id],
                    action: item.is_favorite ? "unfavorite" : "favorite",
                  },
                })
              }
            />
            <WantedButton item={item} />
          </Group>
        }
        actions={
          <>
            {/* (fork) 刮削 + 强制刮削 + 只重做一部分合成分体按钮 */}
            <SplitButton
              label={t("actions.scrape")}
              leftSection={<IconRefresh size={16} />}
              loading={scrapeMutation.isPending}
              menuLabel={t("common:actions.scrapeMore")}
              onClick={() => runScrape(item.number, SCRAPE_NORMAL)}
              items={[
                ...scrapeItems.map((it) => ({
                  key: it.key,
                  label: it.label,
                  description: it.desc,
                  group: it.key === "force" ? undefined : t("common:actions.scrapePartsLabel"),
                  onClick: () => runScrape(item.number, it.choice),
                })),
                {
                  key: "sites",
                  group: t("common:actions.scrapePartsLabel"),
                  label: t("common:actions.scrapeSites"),
                  description: t("common:actions.scrapeSitesDesc"),
                  onClick: () =>
                    sitesPicker.pick((sites) => runScrape(item.number, scrapeSitesChoice(sites))),
                },
              ]}
            />
            <Button
              size="sm"
              variant="default"
              leftSection={<IconPencil size={16} />}
              onClick={() => setEditOpen(true)}
            >
              {t("common:actions.edit")}
            </Button>
            {data.files.length === 0 && <MetaDownloadControl number={item.number} />}
            {/* (fork) 字段锁定、对比来源、弃置、删除收进「更多」 */}
            <FilmMoreMenu
              busy={lockMutation.isPending || deleteMutation.isPending || discard.busy}
              lockedFields={lockedFields}
              onToggleLock={toggleLock}
              onLockAll={(locked) =>
                applyLocks(locked ? LOCKABLE_FIELDS : [], null, locked ? LOCKABLE_FIELDS : [])
              }
              onMerge={() => setMergeOpen(true)}
              onAddSource={() => setAddSourceOpen(true)}
              onHistory={() => setHistoryOpen(true)}
              onDiscard={item.discarded_at ? null : discard.open}
              canDiscard={data.files.length > 0}
              onDelete={() => void handleDelete()}
            />
          </>
        }
      />
      <Group align="flex-start" wrap="wrap" gap="lg" style={{ flexDirection: "row-reverse" }}>
        <Stack ref={stillsLayout.coverRef} gap="xs" style={{ flex: "3 1 360px", minWidth: 280 }}>
          <div
            style={{
              position: "relative",
              width: "100%",
              borderRadius: "var(--mantine-radius-md)",
              overflow: "hidden",
              background: playingTrailer ? "#000" : "var(--mantine-color-default-hover)",
              // 无可展示封面时用 16:9 占位; 有封面则由 img 撑住尺寸, 播放不跳变.
              ...(!coverUrl ? { aspectRatio: "16 / 9" as const } : {}),
            }}
          >
            {coverUrl && (
              <ProxyImage
                key={coverUrl}
                src={coverUrl}
                alt={playingTrailer ? "" : item.number}
                referrerPolicy="no-referrer"
                aria-hidden={playingTrailer}
                onError={handleCoverError}
                style={{
                  width: "100%",
                  height: "auto",
                  display: "block",
                  // 播放时保留原图占位, 避免切换到 video 后比例跳变.
                  visibility: playingTrailer ? "hidden" : "visible",
                }}
                placeholder={<div style={{ aspectRatio: "16 / 9" }} aria-hidden />}
              />
            )}
            {!playingTrailer && ( // (fork) 与片库海报同一套标记设置
              <CoverMarks surface="movie" marks={phaseMarks(item.file_phase, t)} />
            )}

            {playingTrailer && trailerUrl != null ? (
              <>
                {/* 绝对定位铺满封面所在的盒子: 盒子的高度由封面撑住, 播放器不能改写它.
                    失败提示与点播面板同形: 播放器不渲染, 黑底给出说明. */}
                <div style={{ position: "absolute", inset: 0, background: "#000" }}>
                  {failedTrailerUrl === trailerUrl ? (
                    <div
                      style={{
                        height: "100%",
                        display: "flex",
                        alignItems: "center",
                        justifyContent: "center",
                        padding: 16,
                      }}
                    >
                      <Alert color="red" variant="light" maw={520}>
                        <Text size="sm">{t("detail.trailerFailed")}</Text>
                      </Alert>
                    </div>
                  ) : (
                    <Suspense fallback={<Skeleton height="100%" />}>
                      <LazyPlaybackPlayer
                        key={trailerUrl}
                        href={trailerUrl}
                        kind={trailerKind(trailerUrl)}
                        seekable
                        autoPlay
                        startMuted={trailerMuted} // (fork)
                        onFailed={() => setFailedTrailerUrl(trailerUrl)}
                      />
                    </Suspense>
                  )}
                </div>
                <HintedActionIcon
                  label={t("detail.closeTrailer")}
                  variant="filled"
                  color="dark"
                  radius="xl"
                  size="sm"
                  onClick={() => setPlayingTrailer(false)}
                  style={{ position: "absolute", top: 8, right: 8, zIndex: 1 }}
                >
                  <IconX size={14} />
                </HintedActionIcon>
              </>
            ) : coverUrl ? (
              <>
                <button
                  type="button"
                  onClick={coverLightbox.open}
                  aria-label={item.number}
                  style={{
                    position: "absolute",
                    inset: 0,
                    padding: 0,
                    border: "none",
                    background: "none",
                    cursor: "zoom-in",
                  }}
                />
                {trailerPlayButton}
                {trailerOriginBadge}
              </>
            ) : (
              <div
                style={{
                  position: "absolute",
                  inset: 0,
                  display: "flex",
                  flexDirection: "column",
                  alignItems: "center",
                  justifyContent: "center",
                  gap: 10,
                  padding: 16,
                }}
              >
                <IconPhotoOff
                  size={36}
                  stroke={1.25}
                  color="var(--mantine-color-dimmed)"
                  aria-hidden
                />
                <Text size="sm" ff="monospace" c="dimmed" ta="center">
                  {item.number}
                </Text>
                {coverFailed && (
                  <Text size="xs" c="dimmed" ta="center">
                    {t("detail.coverUnavailable")}
                  </Text>
                )}
                {trailerUrl != null && (
                  <HintedActionIcon
                    label={t("detail.playTrailer")}
                    variant="filled"
                    color="dark"
                    radius="xl"
                    size={48}
                    onClick={openTrailer}
                    style={{ opacity: 0.88 }}
                  >
                    <IconPlayerPlay size={24} />
                  </HintedActionIcon>
                )}
              </div>
            )}
          </div>
          <Group gap="xs" wrap="wrap">
            <Tooltip label={t("detail.cropPoster.noThumb")} disabled={thumbSrc != null}>
              <Box display="inline-block">
                <Button
                  size="xs"
                  variant="light"
                  leftSection={<IconCrop size={14} />}
                  disabled={!thumbSrc}
                  onClick={() => setCropOpen(true)}
                >
                  {t("detail.cropPoster.action")}
                </Button>
              </Box>
            </Tooltip>
            <MetadataImageImportMenu
              metadataId={id}
              onSuccess={() => {
                invalidateDetail();
                void queryClient.invalidateQueries({
                  queryKey: listMetadataQueryKey(),
                });
              }}
            />
            <LockChip label={t("detail.fields.thumb")} {...lockProps("thumb_urls")} />
            <LockChip label={t("detail.fields.poster")} {...lockProps("poster_urls")} />
            <LockChip label={t("detail.fields.trailer")} {...lockProps("trailer_urls")} />
          </Group>
        </Stack>

        <Stack gap="sm" style={{ flex: "2 1 280px", minWidth: 260 }}>
          <div>
            {item.title && (
              <Group gap={4} align="center" wrap="nowrap">
                <LocalizedHeadingTitle title={item.title} /> {/* (fork) 名称中文版 */}
                <LockToggle {...lockProps("title")} />
              </Group>
            )}
          </div>
          <PerformerFlagNotice flag={item.performer_flag} />
          <CompilationHeadline info={item.compilation} containedIn={data.contained_in ?? 0} />
          {/* (fork) 内容已在库 */}
          <ContentOverlapHeadline
            metadataId={id}
            onDiscard={item.discarded_at ? null : discard.openWith}
            discarding={discard.busy}
          />
          <Group gap="lg" wrap="wrap">
            {item.studio && (
              <FieldBlock label={t("detail.fields.studio")} lock={lockProps("studio")}>
                <FacetBadge kind="studio" id={data.studio_id} name={item.studio} />
              </FieldBlock>
            )}
            {item.publisher && (
              <FieldBlock label={t("detail.fields.publisher")} lock={lockProps("publisher")}>
                <FacetBadge kind="publisher" id={data.publisher_id} name={item.publisher} />
              </FieldBlock>
            )}
            {item.series && (
              <FieldBlock label={t("detail.fields.series")} lock={lockProps("series")}>
                <FacetBadge kind="series" id={data.series_id} name={item.series} />
              </FieldBlock>
            )}
            {item.release && (
              <FieldBlock label={t("detail.fields.release")} lock={lockProps("release")}>
                <Text size="sm">{item.release}</Text>
              </FieldBlock>
            )}
            {(item.release_physical || item.release_digital) && (
              <FieldBlock label={t("detail.fields.releaseKinds")}>
                <Text size="sm">
                  {t("detail.fields.releasePhysical")}{" "}
                  {item.release_physical ?? t("detail.fields.releaseNone")}
                  {" / "}
                  {t("detail.fields.releaseDigital")}{" "}
                  {item.release_digital ?? t("detail.fields.releaseNone")}
                </Text>
              </FieldBlock>
            )}
            {runtime && (
              <FieldBlock label={t("detail.fields.runtime")} lock={lockProps("runtime")}>
                <Text size="sm">{runtime}</Text>
              </FieldBlock>
            )}
            <ReleaseVersionField metadataId={id} /> {/* (fork) 影片版本 */}
            <FieldBlock label={t("detail.fields.userRating")}>
              <UserRatingInput
                value={item.user_rating ?? null}
                disabled={updateMutation.isPending}
                onCommit={(value) =>
                  updateMutation.mutate({
                    path: { metadata_id: id },
                    body: { user_rating: value },
                  })
                }
              />
            </FieldBlock>
            {item.rating != null && (
              <FieldBlock label={t("detail.fields.rating")} lock={lockProps("score")}>
                <Badge color="yellow" variant="light" leftSection={<IconStar size={12} />}>
                  {item.rating.toFixed(2)}
                </Badge>
              </FieldBlock>
            )}
            {Object.keys(item.scores ?? {}).length > 0 && (
              <FieldBlock label={t("detail.fields.siteScores")}>
                <Group gap={6}>
                  {Object.entries(item.scores ?? {}).map(([site, score]) => (
                    <Badge key={site} color="gray" variant="light">
                      {site} {score.toFixed(2)}
                    </Badge>
                  ))}
                </Group>
              </FieldBlock>
            )}
            {item.vr && (
              <FieldBlock label={t("detail.fields.vr")}>
                <VrBadge />
              </FieldBlock>
            )}
          </Group>
          {item.directors && item.directors.length > 0 && (
            <FieldBlock label={t("detail.fields.directors")} lock={lockProps("directors")}>
              <Group gap={6}>
                {item.directors.map((d) => (
                  <FacetBadge key={d} kind="director" id={data.director_ids?.[d]} name={d} />
                ))}
              </Group>
            </FieldBlock>
          )}
          {item.actors && item.actors.length > 0 && (
            <FieldBlock label={t("detail.fields.actors")} lock={lockProps("actors")}>
              <Group gap={6}>
                {item.actors.map((a) => (
                  <FacetBadge
                    key={a}
                    kind="actor"
                    id={data.actor_ids?.[a]}
                    name={a}
                    gender={data.actor_genders?.[a]}
                  />
                ))}
              </Group>
            </FieldBlock>
          )}
          <FilmCommunityCast number={item.number} /> {/* (fork) FC2 社区记载出演者 */}
          {item.tags && item.tags.length > 0 && (
            <FieldBlock label={t("detail.fields.tags")} lock={lockProps("tags")}>
              <Group gap={6}>
                {item.tags.map((tg) => (
                  <FacetBadge key={tg} kind="tag" id={data.tag_ids?.[tg]} name={tg} />
                ))}
              </Group>
            </FieldBlock>
          )}
          <FieldBlock label={t("detail.userTags")}>
            <Group gap={6} align="center" wrap="wrap">
              {(data.user_tags ?? []).map((tag) => (
                <FacetBadge key={tag.id} kind="user_tag" id={tag.id} name={tag.name} />
              ))}
              <UserTagActions
                attached={data.user_tags ?? []}
                candidates={(userTagOptions?.items ?? []).filter(
                  (tag) => !(data.user_tags ?? []).some((attached) => attached.id === tag.id),
                )}
                onChoose={(selection) => void handleAddTags(selection)}
                onDetach={(ids) => void handleDetachTags(ids)}
                disabled={ensureTagsMutation.isPending || applyTagsMutation.isPending}
              />
            </Group>
          </FieldBlock>
          {data.edition_gap_minutes != null && ( // (fork)
            <Text size="sm" c="dimmed">
              {t(data.edition_gap_minutes > 0 ? "detail.editionLonger" : "detail.editionShorter", {
                minutes: Math.abs(data.edition_gap_minutes),
              })}
            </Text>
          )}
          {data.completeness != null && data.completeness.length > 0 && (
            <FieldBlock label={t("completeness.detailTitle")}>
              <SourceGapCompleteness
                metadataId={id}
                entries={data.completeness}
                onOpenRecords={() =>
                  void navigate({
                    to: ".",
                    search: (prev) => ({ ...prev, tab: "records" }),
                    replace: true,
                  })
                }
              />
            </FieldBlock>
          )}
          {item.source_urls && Object.keys(item.source_urls).length > 0 && (
            <FieldBlock label={t("detail.fields.sourceUrls")}>
              <Group gap={6}>
                {Object.entries(item.source_urls).flatMap(([site, raw]) => {
                  if (typeof raw !== "string" || !/^https?:\/\//i.test(raw)) return [];
                  return [
                    <Badge
                      key={site}
                      component="a"
                      href={raw}
                      target="_blank"
                      rel="noreferrer"
                      variant="outline"
                      color="gray"
                      size="sm"
                      rightSection={<IconExternalLink size={12} />}
                      style={{
                        cursor: "pointer",
                        textTransform: "none",
                        textDecoration: "none",
                      }}
                    >
                      {site}
                    </Badge>,
                  ];
                })}
              </Group>
            </FieldBlock>
          )}
          {item.plot && (
            <FieldBlock label={t("detail.fields.plot")} lock={lockProps("plot")}>
              <Text size="sm" style={{ whiteSpace: "pre-line" }}>
                {item.plot}
              </Text>
            </FieldBlock>
          )}
          {/* (fork) 剧照的位置: 比封面栏低 3 行以上时剧照搬到两栏下面占整页宽, 这里只留定位用的空块 */}
          {hasExtrafanart && <div ref={stillsLayout.anchorRef}>{!stillsLayout.wide && stills}</div>}
        </Stack>
      </Group>
      {hasExtrafanart && stillsLayout.wide && stills /* (fork) */}

      {data.internal_restore_pending && <RestoreInternalCard metadataId={id} />}

      {item.discarded_at && <DiscardedPanel item={item} />}

      {/* (fork) 下半部分成三个页签 */}
      <FilmDetailTabs
        metadataId={id}
        sources={
          item.compilation != null || (data.contains ?? 0) > 0 ? (
            <CompilationSources
              metadataId={id}
              runtime={item.runtime}
              onPlayFrom={canSeek ? playFrom : null}
            />
          ) : null
        }
        sourcesLabel={t(`detailTabs.${sourcesTabKey(item.compilation?.kind)}`)}
        sourceCount={item.compilation?.total ?? data.contains ?? 0}
        containers={(data.contained_in ?? 0) > 0 ? <CompilationContainers metadataId={id} /> : null}
        containersLabel={t(
          `detailTabs.${containersTabKey(compilationHeadline?.containers_recut ?? false)}`,
        )}
        containerCount={data.contained_in ?? 0}
        playback={
          showPlayback && !item.discarded_at ? (
            <PlaybackPanel
              metadataId={id}
              seekRequest={seekRequest}
              onSeekHandled={() => setSeekRequest(null)}
              onCanSeekChange={setCanSeek}
            />
          ) : null
        }
        comments={
          showComments ? (
            <CommentSection
              metadataId={id}
              comments={data.comments ?? []}
              canSeek={canSeek}
              onSeek={requestSeek}
            />
          ) : null
        }
        fileCount={data.files.length}
        files={
          <>
            <Card withBorder radius="md" p="md">
              <Title order={5} mb="sm">
                {t("detail.connections")}
              </Title>
              {data.files.length === 0 ? (
                <Text size="sm" c="dimmed">
                  {t("detail.noFiles")}
                </Text>
              ) : (
                <Stack gap={6}>
                  {data.files.map((f) => (
                    <Group key={f.id} justify="space-between" gap="xs" wrap="nowrap">
                      <Stack gap={4} style={{ minWidth: 0, flex: 1 }}>
                        <Text size="sm" truncate="end" ff="monospace">
                          {f.path}
                        </Text>
                        <Group gap={4}>
                          <Tooltip label={t("library:columns.size")}>
                            <Badge
                              size="xs"
                              variant="light"
                              color="gray"
                              c="var(--mantine-color-text)"
                              leftSection={<IconFileInfo size={10} aria-hidden />}
                            >
                              {formatFileSize(f.size)}
                            </Badge>
                          </Tooltip>
                          <FilePhaseBadges phase={f} variant="light" />
                        </Group>
                      </Stack>
                      {/* (fork) 状态翻译与配色同媒体库详情 */}
                      <Badge size="sm" variant="light" color={mediaFileStatusColor(f.status)}>
                        {t(`library:filters.${f.status}`)}
                      </Badge>
                      {/* 逐文件的删除只在媒体库详情页做: 这里只把人送过去, 并按该文件的路径过滤列表. */}
                      <HintedActionIcon
                        label={t("detail.openInLibrary")}
                        variant="subtle"
                        size="sm"
                        onClick={() =>
                          void navigate({
                            to: "/libraries/$libraryId",
                            params: { libraryId: String(f.library_id) },
                            search: { q: f.path, from: here },
                          })
                        }
                      >
                        <IconFolders size={16} />
                      </HintedActionIcon>
                    </Group>
                  ))}
                </Stack>
              )}
            </Card>
            <Cloud115MoviePanel metadataId={id} number={item.number} />
          </>
        }
        records={
          <>
            <SourceGapPanel metadataId={id} entries={data.completeness ?? undefined} />
            <LineagePanel metadataId={id} />
            <PinnedUrlsPanel metadataId={id} />
            <OutputsPanel metadataId={id} />
            <UnmaskEvidenceCard metadataId={id} />
          </>
        }
      />

      {discard.modal}
      {sitesPicker.modal}

      <Modal
        opened={editOpen}
        onClose={() => setEditOpen(false)}
        title={`${t("edit.title")} — ${item.number}`}
        size="72rem"
        styles={{ body: { paddingBottom: 88 } }}
      >
        {editSchema ? (
          <SchemaForm
            schema={editSchema}
            prefix="editor"
            i18nPrefix="metadata"
            fieldLayout="grid"
            actionsPlacement="affix"
            values={(() => {
              const bag: Record<string, unknown> = { ...item };
              const out: Record<string, unknown> = {};
              for (const key of Object.keys(editSchema.properties ?? {})) {
                out[key] = bag[key] ?? null;
              }
              return out;
            })()}
            onSave={(patch) => updateMutation.mutate({ path: { metadata_id: id }, body: patch })}
            saving={updateMutation.isPending}
          />
        ) : (
          <Text size="sm" c="dimmed">
            {t("common:status.loading")}
          </Text>
        )}
      </Modal>

      <MergeDialog
        metadata={item}
        opened={mergeOpen}
        onClose={() => setMergeOpen(false)}
        onMerged={invalidateDetail}
      />
      {/* (fork) 合集识别 */}
      <UndoRecordsModal
        scope={{ entity: "metadata", entityId: item.id }}
        opened={historyOpen}
        onClose={() => setHistoryOpen(false)}
      />
      <AddSourceModal
        metadataId={id}
        opened={addSourceOpen}
        onClose={() => setAddSourceOpen(false)}
      />

      {thumbSrc && (
        <PosterCropDialog
          opened={cropOpen}
          onClose={() => setCropOpen(false)}
          metadataId={id}
          thumbUrl={data.poster_crop_source ?? thumbSrc}
          onSuccess={() => {
            invalidateDetail();
            void queryClient.invalidateQueries({
              queryKey: listMetadataQueryKey(),
            });
          }}
        />
      )}

      {coverLightboxOpen && coverSrc && (
        <FanartLightbox images={[coverSrc]} onClose={coverLightbox.close} />
      )}
    </Stack>
  );
}
