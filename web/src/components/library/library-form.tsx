import {
  Accordion,
  Alert,
  Anchor,
  Badge,
  Button,
  Checkbox,
  Group,
  Input,
  NumberInput,
  SimpleGrid,
  Stack,
  Switch,
  Text,
  Textarea,
  TextInput,
  Tooltip,
} from "@mantine/core";
import { IconChevronDown, IconChevronRight } from "@tabler/icons-react";
import { useMemo, useState } from "react";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import {
  getConfigOptions,
  getConfigQueryKey,
  getPathTemplateSchemaOptions,
  listLibrariesOptions,
  updateConfigMutation,
} from "@/client/@tanstack/react-query.gen";
import { LibraryCreateRequestSchema, LibraryResponseSchema } from "@/client/schemas.gen";
import type {
  DownloadableResource,
  LibraryAutomation,
  LibraryCreateRequest,
  LibraryDefaultsConfig,
  LibraryIngest,
  LibraryResponse,
  LibrarySeriesKind,
  LibraryUpdateRequest,
  OptionalPathTemplateDefaults,
  PathTemplateSchemaResponse,
} from "@/client/types.gen";
import { extractErrorMessage } from "@/lib/api-error";
import { PathPicker } from "@/components/path-picker";
import { copyText } from "@/lib/clipboard";
import { encodeFormBody } from "@/components/schema-form/encode";
import { EnumToggle } from "@/components/common/enum-toggle";
import { FieldChrome } from "@/components/schema-form/fields/field-chrome";
import {
  DOWNLOADABLE_RESOURCES,
  LIBRARY_AUTOMATIONS,
  LIBRARY_INGESTS,
  LIBRARY_SERIES_KINDS,
  LINK_MODES,
} from "@/lib/exhaustive-maps";
import classes from "./library-form.module.css";
import { templateCatalogFromPlaceholders, templateUsesPlaceholder } from "./template-highlight";
import { TemplateInput } from "./template-input";
import { ExtraPathsInput } from "./extra-paths-input";

/** 创建/编辑共用: 宽屏两列, 窄屏仍单列. */
export const LIBRARY_FORM_MODAL_SIZE = "min(64rem, 94vw)";

function isCopyResource(v: string): v is DownloadableResource {
  return DOWNLOADABLE_RESOURCES.some((item) => item === v);
}

function parseCopyResources(values: string[]): DownloadableResource[] {
  return values.filter(isCopyResource);
}

const OPTIONAL_TEMPLATE_KEYS = [
  "thumb_template",
  "poster_template",
  "fanart_template",
  "extrafanart_template",
  "extrafanart_name_template",
  "nfo_template",
  "trailer_template",
  "subtitle_template",
] as const satisfies readonly (keyof OptionalPathTemplateDefaults)[];

type OptionalTemplateKey = (typeof OPTIONAL_TEMPLATE_KEYS)[number];

const MOVE_MODES: readonly LibraryResponse["move_mode"][] = ["move", "copy", "hardlink", "symlink"];

const BYTES_PER_MB = 1024 * 1024;

function bytesToMb(bytes: number): number {
  return bytes <= 0 ? 0 : bytes / BYTES_PER_MB;
}

function mbToBytes(mb: number): number {
  return mb <= 0 ? 0 : Math.round(mb * BYTES_PER_MB);
}

export const LIBRARY_AUTOMATION_BADGE_COLOR = {
  none: "gray",
  watch: "blue",
  scrape: "teal",
} as const satisfies Record<LibraryAutomation, string>;

export interface LibraryFormState {
  name: string;
  path: string;
  /** (fork) 额外文件夹, 按填写顺序. */
  extra_paths: string[];
  recursive: boolean;
  patterns: string;
  move_mode: LibraryResponse["move_mode"];
  link_template: string;
  link_mode: LibraryResponse["link_mode"];
  strm_content_template: string;
  write_nfo: boolean;
  copy_resources: DownloadableResource[];
  trailer_pattern: string;
  blacklist_patterns: string;
  min_file_size: number;
  subtitle_extensions: string;
  video_template: string;
  thumb_template: string;
  poster_template: string;
  fanart_template: string;
  extrafanart_template: string;
  extrafanart_name_template: string;
  nfo_template: string;
  trailer_template: string;
  subtitle_template: string;
  automation: LibraryAutomation;
  auto_organize: boolean;
  ingest: LibraryIngest;
  cloud_path: string;
  series_kind: LibrarySeriesKind;
  /** 整理到 / 纠错到的文件夹; 空为不设. 不是已有媒体库的根目录时, 保存时后端自动建库. */
  organize_target_path: string;
  misfit_target_path: string;
  scan: boolean;
}

/**
 * 新建表单的初始值. 路径模板的优先级: 已保存的默认模板 > path-template schema 默认 > 内置兜底.
 * saved 里为 null 的项视为未保存, 退回 schema 默认.
 */
export function emptyLibraryForm(
  schema?: PathTemplateSchemaResponse | null,
  saved?: LibraryDefaultsConfig | null,
): LibraryFormState {
  const defaults = schema?.optional_defaults;
  const pick = (key: OptionalTemplateKey): string => saved?.[key] ?? defaults?.[key] ?? "";
  return {
    name: "",
    path: "",
    extra_paths: [],
    recursive: true,
    patterns: "",
    move_mode: "move",
    link_template: "",
    link_mode: "strm",
    strm_content_template: "",
    write_nfo: true,
    copy_resources: DOWNLOADABLE_RESOURCES.filter((r) => r !== "trailer"),
    trailer_pattern: "(?i)trailer",
    blacklist_patterns: "",
    min_file_size: 0,
    subtitle_extensions: (
      schema?.subtitle_extensions_default ?? [".srt", ".ass", ".ssa", ".vtt", ".sub"]
    ).join(", "),
    video_template:
      saved?.video_template ??
      schema?.video_default ??
      "{studio}/{number}/{number}[-CD{cd?}][-{sub?}].{ext}",
    thumb_template: pick("thumb_template"),
    poster_template: pick("poster_template"),
    fanart_template: pick("fanart_template"),
    extrafanart_template: pick("extrafanart_template"),
    extrafanart_name_template: pick("extrafanart_name_template"),
    nfo_template: pick("nfo_template"),
    trailer_template: pick("trailer_template"),
    subtitle_template: pick("subtitle_template"),
    automation: "scrape",
    auto_organize: false,
    ingest: "native",
    cloud_path: "",
    series_kind: "none",
    organize_target_path: "",
    misfit_target_path: "",
    scan: true,
  };
}

export function libraryFormFromResponse(lib: LibraryResponse): LibraryFormState {
  return {
    name: lib.name,
    path: lib.path,
    extra_paths: lib.extra_paths ?? [],
    recursive: lib.recursive,
    patterns: lib.patterns?.join(", ") ?? "",
    move_mode: lib.move_mode,
    link_template: lib.link_template ?? "",
    link_mode: lib.link_mode,
    strm_content_template: lib.strm_content_template ?? "",
    write_nfo: lib.write_nfo,
    copy_resources: parseCopyResources(lib.copy_resources),
    trailer_pattern: lib.trailer_pattern,
    blacklist_patterns: lib.blacklist_patterns?.join("\n") ?? "",
    min_file_size: lib.min_file_size ?? 0,
    subtitle_extensions: lib.subtitle_extensions?.join(", ") ?? "",
    video_template: lib.video_template,
    thumb_template: lib.thumb_template ?? "",
    poster_template: lib.poster_template ?? "",
    fanart_template: lib.fanart_template ?? "",
    extrafanart_template: lib.extrafanart_template ?? "",
    extrafanart_name_template: lib.extrafanart_name_template ?? "",
    nfo_template: lib.nfo_template ?? "",
    trailer_template: lib.trailer_template ?? "",
    subtitle_template: lib.subtitle_template ?? "",
    automation: lib.automation,
    auto_organize: lib.auto_organize,
    ingest: lib.ingest,
    cloud_path: lib.cloud_path ?? "",
    series_kind: lib.series_kind,
    organize_target_path: lib.organize_target_path ?? "",
    misfit_target_path: lib.misfit_target_path ?? "",
    scan: false,
  };
}

export function parseLibraryPatterns(s: string): string[] {
  return s
    .split(",")
    .map((p) => p.trim())
    .filter(Boolean);
}

/** 黑名单正则按行分隔: 正则本身可含逗号 (如量词 {2,3}), 不能按逗号分隔. */
export function parseBlacklistPatterns(s: string): string[] {
  return s
    .split(/\r?\n/)
    .map((p) => p.trim())
    .filter(Boolean);
}

function libraryFormValues(form: LibraryFormState): Record<string, unknown> {
  return {
    name: form.name.trim(),
    path: form.path.trim(),
    extra_paths: form.extra_paths.map((p) => p.trim()).filter(Boolean),
    recursive: form.recursive,
    patterns: parseLibraryPatterns(form.patterns),
    move_mode: form.move_mode,
    link_template: form.link_template.trim(),
    link_mode: form.link_mode,
    strm_content_template: form.strm_content_template.trim(),
    write_nfo: form.write_nfo,
    copy_resources: form.copy_resources,
    trailer_pattern: form.trailer_pattern,
    blacklist_patterns: parseBlacklistPatterns(form.blacklist_patterns),
    min_file_size: form.min_file_size,
    subtitle_extensions: parseLibraryPatterns(form.subtitle_extensions),
    video_template: form.video_template.trim(),
    thumb_template: form.thumb_template.trim(),
    poster_template: form.poster_template.trim(),
    fanart_template: form.fanart_template.trim(),
    extrafanart_template: form.extrafanart_template.trim(),
    extrafanart_name_template: form.extrafanart_name_template.trim(),
    nfo_template: form.nfo_template.trim(),
    trailer_template: form.trailer_template.trim(),
    subtitle_template: form.subtitle_template.trim(),
    automation: form.automation,
    auto_organize: form.auto_organize,
    ingest: form.ingest,
    cloud_path: form.ingest === "clouddrive" ? form.cloud_path.trim() : "",
    series_kind: form.series_kind,
    organize_target_path: form.organize_target_path.trim(),
    misfit_target_path: form.series_kind === "none" ? "" : form.misfit_target_path.trim(),
  };
}

/** 创建体: 空值按 LibraryCreateRequest schema 编码 (name 可空 → null; patterns → []). */
export function libraryFormToCreateBody(form: LibraryFormState): LibraryCreateRequest {
  // encodeFormBody 按 OpenAPI 列契约编码, 与生成的 CreateRequest 字段集一致.
  return encodeFormBody(LibraryCreateRequestSchema, {
    ...libraryFormValues(form),
    scan: form.scan,
  }) as LibraryCreateRequest;
}

/** 更新体: 空值按 LibraryResponse / 列契约编码 (name/path 非空; patterns → []). 不用 Update schema. */
export function libraryFormToUpdateBody(form: LibraryFormState): LibraryUpdateRequest {
  // 故意不用 LibraryUpdateRequestSchema: partial 把非空列标成 T|null, 空 glob 会编成 JSON null.
  return encodeFormBody(LibraryResponseSchema, libraryFormValues(form)) as LibraryUpdateRequest;
}

function orNull(v: string): string | null {
  return v.trim() || null;
}

/** 表单里的整套路径模板 → library_defaults 配置段; 去空白, 空串存成 null (沿用内置默认). */
export function libraryDefaultsFromForm(form: LibraryFormState): LibraryDefaultsConfig {
  return {
    video_template: orNull(form.video_template),
    thumb_template: orNull(form.thumb_template),
    poster_template: orNull(form.poster_template),
    fanart_template: orNull(form.fanart_template),
    extrafanart_template: orNull(form.extrafanart_template),
    extrafanart_name_template: orNull(form.extrafanart_name_template),
    nfo_template: orNull(form.nfo_template),
    trailer_template: orNull(form.trailer_template),
    subtitle_template: orNull(form.subtitle_template),
  };
}

/** 弹窗底部按钮: 把表单里的整套路径模板存为新建媒体库的默认值. 不依赖目录等其它字段. */
export function SaveAsTemplateButton({ form }: { form: LibraryFormState }) {
  const { t } = useTranslation("library");
  const queryClient = useQueryClient();
  const saveDefaults = useMutation({
    ...updateConfigMutation(),
    onSuccess: () => {
      notifications.show({ message: t("saveAsTemplateDone"), color: "teal" });
      void queryClient.invalidateQueries({ queryKey: getConfigQueryKey() });
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("saveAsTemplateFailed")),
        color: "red",
      }),
  });
  return (
    <Tooltip label={t("saveAsTemplateHint")} multiline maw={320}>
      <Button
        variant="light"
        loading={saveDefaults.isPending}
        disabled={!form.video_template.trim()}
        onClick={() =>
          saveDefaults.mutate({ body: { library_defaults: libraryDefaultsFromForm(form) } })
        }
      >
        {t("saveAsTemplate")}
      </Button>
    </Tooltip>
  );
}

/** 路径模板字段: 「保存成模板」存的、「应用默认模板」填回的就是这一组. */
const TEMPLATE_FIELDS = [
  "video_template",
  "thumb_template",
  "poster_template",
  "fanart_template",
  "extrafanart_template",
  "extrafanart_name_template",
  "nfo_template",
  "trailer_template",
  "subtitle_template",
] as const satisfies readonly (keyof LibraryDefaultsConfig & keyof LibraryFormState)[];

/**
 * (fork) 把已保存的默认模板 (未保存的项退回内置默认) 填进表单的路径模板字段, 其它字段不变.
 * 只改表单: 用户按保存才写库, 不动磁盘上的文件, 也不入队整理.
 */
export function applyLibraryDefaults(
  form: LibraryFormState,
  schema?: PathTemplateSchemaResponse | null,
  saved?: LibraryDefaultsConfig | null,
): LibraryFormState {
  const defaults = emptyLibraryForm(schema, saved);
  const next = { ...form };
  for (const key of TEMPLATE_FIELDS) next[key] = defaults[key];
  return next;
}

/**
 * (fork) 弹窗底部按钮: 把「默认模板」填进当前表单, 给已建好的库套用模板.
 * 设了「整理到」时落盘用去向库的模板, 提示里写明, 免得以为改本库模板就会生效.
 */
export function ApplyTemplateButton({
  form,
  onChange,
}: {
  form: LibraryFormState;
  onChange: (v: LibraryFormState) => void;
}) {
  const { t } = useTranslation("library");
  const { data: config } = useQuery(getConfigOptions());
  const { data: schema } = useQuery(getPathTemplateSchemaOptions());
  const redirected = form.organize_target_path.trim() !== "";
  const hint = redirected
    ? `${t("applyTemplateHint")} ${t("applyTemplateRedirectedHint")}`
    : t("applyTemplateHint");
  return (
    <Tooltip label={hint} multiline maw={360}>
      <Button
        variant="light"
        onClick={() => {
          onChange(applyLibraryDefaults(form, schema, config?.library_defaults));
          notifications.show({ message: t("applyTemplateDone"), color: "blue" });
        }}
      >
        {t("applyTemplate")}
      </Button>
    </Tooltip>
  );
}

/** (fork) 配置弹窗底部的模板按钮组: 保存成模板 + 应用默认模板. */
export function LibraryTemplateButtons({
  form,
  onChange,
}: {
  form: LibraryFormState;
  onChange: (v: LibraryFormState) => void;
}) {
  return (
    <Group gap="xs">
      <SaveAsTemplateButton form={form} />
      <ApplyTemplateButton form={form} onChange={onChange} />
    </Group>
  );
}

const TPL_I18N = {
  thumb_template: "tpl.thumb",
  poster_template: "tpl.poster",
  fanart_template: "tpl.fanart",
  extrafanart_template: "tpl.extrafanart",
  extrafanart_name_template: "tpl.extrafanartName",
  nfo_template: "tpl.nfo",
  trailer_template: "tpl.trailer",
  subtitle_template: "tpl.subtitle",
} as const satisfies Record<keyof OptionalPathTemplateDefaults, string>;

interface LibraryFormFieldsProps {
  value: LibraryFormState;
  onChange: (v: LibraryFormState) => void;
  /** true: 创建表单 (显示 automation + 创建后扫描开关); false: 编辑表单 (仅 automation). */
  showCreateOnly: boolean;
  /** 编辑表单里正在编辑的库: 不能选自己作为整理去向. */
  libraryId?: number;
}

export function LibraryFormFields({
  value,
  onChange,
  showCreateOnly,
  libraryId,
}: LibraryFormFieldsProps) {
  const { t } = useTranslation("library");
  const { data: schema } = useQuery(getPathTemplateSchemaOptions());
  const { data: libraries } = useQuery(listLibrariesOptions());
  const targetSuggestions = useMemo(
    () =>
      (libraries?.items ?? [])
        .filter((lib) => lib.id !== libraryId)
        .map((lib) => ({ path: lib.path, name: lib.name })),
    [libraries?.items, libraryId],
  );
  // 单集库只收没有系列的片, 模板里的 {series} 会写成 Unknown; 后端保存时同样拒绝.
  const seriesError = (template: string): string | undefined =>
    value.series_kind === "single" && templateUsesPlaceholder(template, "series")
      ? t("singleSeriesTemplateError")
      : undefined;
  const [sidecarOpen, setSidecarOpen] = useState<string | null>(null);

  const placeholders = schema?.placeholders ?? [];
  const catalog = useMemo(
    () => templateCatalogFromPlaceholders(schema?.placeholders ?? []),
    [schema?.placeholders],
  );
  const optionalDefaults = schema?.optional_defaults;

  const copyPlaceholder = async (name: string) => {
    const text = `{${name}}`;
    const copied = await copyText(text);
    notifications.show({
      message: copied
        ? t("placeholders.copied", { placeholder: text })
        : t("placeholders.copyFailed"),
      color: copied ? "blue" : "red",
    });
  };

  return (
    <Stack gap="md">
      <Group align="flex-end" grow preventGrowOverflow={false} wrap="wrap">
        <TextInput
          label={t("fieldName")}
          value={value.name}
          onChange={(e) => onChange({ ...value, name: e.currentTarget.value })}
          style={{ flex: "1 1 16rem" }}
        />
        <Switch
          label={t("fieldRecursive")}
          checked={value.recursive}
          onChange={(e) => onChange({ ...value, recursive: e.currentTarget.checked })}
          style={{ flex: "1 1 12rem" }}
        />
      </Group>
      <PathPicker
        label={t("fieldPath")}
        placeholder={t("placeholder")}
        value={value.path}
        onChange={(path) => onChange({ ...value, path })}
        pathType="directory"
      />
      <ExtraPathsInput
        value={value.extra_paths}
        onChange={(extra_paths) => onChange({ ...value, extra_paths })}
        initialPath={value.path || undefined}
      />
      <SimpleGrid cols={{ base: 1, sm: 2 }} spacing="sm">
        <Input.Wrapper label={t("ingest.label")} description={t("ingest.hint")}>
          <div className={classes.ingestControl}>
            <EnumToggle
              options={LIBRARY_INGESTS}
              value={value.ingest}
              onChange={(ingest) =>
                onChange({
                  ...value,
                  ingest,
                  cloud_path: ingest === "native" ? "" : value.cloud_path,
                })
              }
              getLabel={(kind) => t(`ingest.${kind}`)}
            />
          </div>
        </Input.Wrapper>
        {value.ingest === "clouddrive" && (
          <TextInput
            label={t("ingest.cloudPath")}
            description={t("ingest.cloudPathHint")}
            placeholder="/115open/云下载"
            value={value.cloud_path}
            onChange={(e) => onChange({ ...value, cloud_path: e.currentTarget.value })}
          />
        )}
      </SimpleGrid>
      <Stack gap="sm">
        <SimpleGrid cols={{ base: 1, sm: 2 }} spacing="sm">
          <TextInput
            label={t("fieldPatterns")}
            description={t("fieldPatternsHint")}
            value={value.patterns}
            onChange={(e) => onChange({ ...value, patterns: e.currentTarget.value })}
          />
          <TextInput
            label={t("fieldTrailerPattern")}
            description={t("fieldTrailerPatternHint")}
            value={value.trailer_pattern}
            onChange={(e) => onChange({ ...value, trailer_pattern: e.currentTarget.value })}
          />
          <Textarea
            label={t("fieldBlacklistPatterns")}
            description={t("fieldBlacklistPatternsHint")}
            autosize
            minRows={1}
            maxRows={5}
            value={value.blacklist_patterns}
            onChange={(e) => onChange({ ...value, blacklist_patterns: e.currentTarget.value })}
          />
          <NumberInput
            label={t("fieldMinFileSize")}
            description={t("fieldMinFileSizeHint")}
            min={0}
            allowDecimal={false}
            suffix=" MB"
            value={bytesToMb(value.min_file_size)}
            onChange={(raw) => {
              const mb = typeof raw === "number" ? raw : 0;
              onChange({ ...value, min_file_size: mbToBytes(mb) });
            }}
          />
        </SimpleGrid>
        {value.organize_target_path.trim() !== "" && (
          <Alert color="blue" variant="light">
            {t("organizeTarget.outputIgnoredNotice")}
          </Alert>
        )}
        <div className={classes.alignedRow}>
          <Input.Label className={classes.l1} htmlFor="library-subtitle-extensions">
            {t("fieldSubtitleExtensions")}
          </Input.Label>
          <Input.Label className={classes.l2}>{t("fieldMoveMode")}</Input.Label>
          <Input.Label className={classes.l3} htmlFor="library-write-nfo">
            {t("fieldWriteNfo")}
          </Input.Label>
          <Input.Description className={classes.d1}>
            {t("fieldSubtitleExtensionsHint")}
          </Input.Description>
          <Input.Description className={classes.d2} aria-hidden>
            {"\u00a0"}
          </Input.Description>
          <Input.Description className={classes.d3} aria-hidden>
            {"\u00a0"}
          </Input.Description>
          <TextInput
            id="library-subtitle-extensions"
            className={classes.c1}
            value={value.subtitle_extensions}
            onChange={(e) => onChange({ ...value, subtitle_extensions: e.currentTarget.value })}
          />
          <div className={classes.c2}>
            <EnumToggle
              options={MOVE_MODES}
              value={value.move_mode}
              onChange={(move_mode) => onChange({ ...value, move_mode })}
              getLabel={(mode) => t(`moveMode.${mode}`)}
            />
          </div>
          <div className={classes.c3}>
            <Switch
              id="library-write-nfo"
              checked={value.write_nfo}
              onChange={(e) => onChange({ ...value, write_nfo: e.currentTarget.checked })}
              aria-label={t("fieldWriteNfo")}
            />
          </div>
        </div>
      </Stack>
      <Checkbox.Group
        label={t("fieldCopyResources")}
        description={t("fieldCopyResourcesHint")}
        value={value.copy_resources}
        onChange={(selected) =>
          onChange({ ...value, copy_resources: parseCopyResources(selected) })
        }
      >
        <Group mt="xs">
          {DOWNLOADABLE_RESOURCES.map((kind) => (
            <Checkbox key={kind} value={kind} label={t(`copyResource.${kind}`)} />
          ))}
        </Group>
      </Checkbox.Group>
      {value.organize_target_path.trim() !== "" && (
        <Alert color="yellow" variant="light" py={8}>
          {t("templateRedirectedNote")}
        </Alert>
      )}
      <TemplateInput
        label={t("fieldVideoTemplate")}
        description={t("fieldVideoTemplateHint")}
        error={seriesError(value.video_template)}
        catalog={catalog}
        value={value.video_template}
        onChange={(e) => onChange({ ...value, video_template: e.currentTarget.value })}
      />
      <TemplateInput
        label={t("fieldLinkTemplate")}
        description={t("fieldLinkTemplateHint")}
        placeholder={t("fieldLinkTemplatePlaceholder")}
        error={seriesError(value.link_template)}
        catalog={catalog}
        value={value.link_template}
        onChange={(e) => onChange({ ...value, link_template: e.currentTarget.value })}
      />
      {value.link_template.trim() !== "" && (
        <FieldChrome label={t("fieldLinkMode")}>
          <EnumToggle
            options={LINK_MODES}
            value={value.link_mode}
            onChange={(link_mode) => onChange({ ...value, link_mode })}
            getLabel={(mode) => t(`linkMode.${mode}`)}
          />
        </FieldChrome>
      )}
      {value.link_template.trim() !== "" && value.link_mode === "strm" && (
        <TemplateInput
          label={t("fieldStrmContentTemplate")}
          description={t("fieldStrmContentTemplateHint")}
          error={seriesError(value.strm_content_template)}
          catalog={catalog}
          value={value.strm_content_template}
          onChange={(e) => onChange({ ...value, strm_content_template: e.currentTarget.value })}
        />
      )}

      {placeholders.length > 0 && (
        <Stack gap={4}>
          <Text size="xs" c="dimmed">
            {t("placeholders.label")} · {t("placeholders.hint")}{" "}
            <Anchor
              href="https://sqzw-x.github.io/amane/user/organize/#placeholders"
              target="_blank"
              rel="noreferrer"
              size="xs"
            >
              {t("placeholders.docs")}
            </Anchor>
          </Text>
          <Group gap={4} wrap="wrap">
            {placeholders.map((p) => {
              const item = t(`placeholders.items.${p.name}`, { defaultValue: p.name });
              const keys = p.map_keys ?? [];
              const label =
                keys.length > 0
                  ? `${item} · ${t("placeholders.mapKeys", { keys: keys.join(", ") })}`
                  : item;
              return (
                <Tooltip key={p.name} label={label} multiline maw={280}>
                  <Badge
                    component="button"
                    type="button"
                    size="sm"
                    variant="light"
                    style={{ cursor: "pointer" }}
                    onClick={() => void copyPlaceholder(p.name)}
                  >
                    {`{${p.name}}`}
                  </Badge>
                </Tooltip>
              );
            })}
          </Group>
        </Stack>
      )}

      <Accordion
        variant="contained"
        radius="sm"
        chevronPosition="left"
        disableChevronRotation
        chevron={
          sidecarOpen === "templates" ? (
            <IconChevronDown size={16} />
          ) : (
            <IconChevronRight size={16} />
          )
        }
        value={sidecarOpen}
        onChange={setSidecarOpen}
      >
        <Accordion.Item value="templates">
          <Accordion.Control>{t("advancedTemplates")}</Accordion.Control>
          <Accordion.Panel>
            <Stack gap="sm">
              <Text size="xs" c="dimmed">
                {t("advancedTemplatesHint")}
              </Text>
              <SimpleGrid cols={{ base: 1, sm: 2 }} spacing="sm">
                {OPTIONAL_TEMPLATE_KEYS.map((key) => (
                  <TemplateInput
                    key={key}
                    label={t(TPL_I18N[key])}
                    description={
                      optionalDefaults?.[key]
                        ? t("optionalTemplateDefault", { default: optionalDefaults[key] })
                        : undefined
                    }
                    placeholder={optionalDefaults?.[key]}
                    error={seriesError(value[key])}
                    catalog={catalog}
                    value={value[key]}
                    onChange={(e) => onChange({ ...value, [key]: e.currentTarget.value })}
                  />
                ))}
              </SimpleGrid>
            </Stack>
          </Accordion.Panel>
        </Accordion.Item>
      </Accordion>

      <Stack gap="sm">
        <Text size="sm" fw={500}>
          {t("organizeTarget.title")}
        </Text>
        <Text size="xs" c="dimmed">
          {t("organizeTarget.hint")}
        </Text>
        <FieldChrome
          label={t("organizeTarget.seriesKind")}
          description={t("organizeTarget.seriesKindHint")}
        >
          <EnumToggle
            options={LIBRARY_SERIES_KINDS}
            value={value.series_kind}
            onChange={(series_kind) =>
              onChange({
                ...value,
                series_kind,
                misfit_target_path: series_kind === "none" ? "" : value.misfit_target_path,
              })
            }
            getLabel={(kind) => t(`organizeTarget.kind.${kind}`)}
          />
        </FieldChrome>
        <PathPicker
          label={t("organizeTarget.organizeTo")}
          description={t("organizeTarget.organizeToHint")}
          placeholder={t("organizeTarget.pathPlaceholder")}
          value={value.organize_target_path}
          onChange={(organize_target_path) => onChange({ ...value, organize_target_path })}
          suggestions={targetSuggestions}
          pathType="directory"
        />
        <PathPicker
          label={t("organizeTarget.misfitTo")}
          description={`${t("organizeTarget.misfitToHint")} ${t("organizeTarget.misfitOutputNote")}`}
          placeholder={t("organizeTarget.pathPlaceholder")}
          value={value.misfit_target_path}
          onChange={(misfit_target_path) => onChange({ ...value, misfit_target_path })}
          suggestions={targetSuggestions}
          disabled={value.series_kind === "none"}
          pathType="directory"
        />
      </Stack>

      <SimpleGrid cols={{ base: 1, sm: showCreateOnly ? 2 : 1 }} spacing="sm">
        <FieldChrome label={t("automation.label")} description={t("automation.hint")}>
          <EnumToggle
            options={LIBRARY_AUTOMATIONS}
            value={value.automation}
            onChange={(automation) => onChange({ ...value, automation })}
            getLabel={(level) => t(`automation.${level}`)}
          />
        </FieldChrome>
        <FieldChrome label={t("autoOrganize.label")} description={t("autoOrganize.hint")}>
          <Switch
            checked={value.auto_organize}
            onChange={(e) => onChange({ ...value, auto_organize: e.currentTarget.checked })}
            aria-label={t("autoOrganize.label")}
          />
        </FieldChrome>
        {showCreateOnly && (
          <FieldChrome label={t("fieldInitialRefresh")}>
            <Switch
              checked={value.scan}
              onChange={(e) => onChange({ ...value, scan: e.currentTarget.checked })}
              aria-label={t("fieldInitialRefresh")}
            />
          </FieldChrome>
        )}
      </SimpleGrid>
    </Stack>
  );
}
