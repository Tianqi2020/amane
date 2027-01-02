import { Input } from "@mantine/core";
import { IconAlertTriangle, IconLanguage, IconMovie, IconTags } from "@tabler/icons-react";
import type { ReactNode } from "react";
import { useTranslation } from "react-i18next";
import type {
  ContentType,
  FacetKind,
  LibraryResponse,
  MetadataMatchGroup,
  Mosaic,
} from "@/client/types.gen";
import { BrowseFilterPanel, BrowseFilterSection } from "@/components/common/browse-filter-panel";
import { EnumToggle } from "@/components/common/enum-toggle";
import { TriStateSegment } from "@/components/common/tri-state-segment";
import {
  CONTENT_TYPES,
  FACET_KINDS,
  FILE_DEFINITIONS,
  MOSAICS,
  PERFORMER_CATEGORIES,
  PERFORMER_FLAG_LEVELS,
  PLOT_TRANSLATION_STATES,
} from "@/lib/exhaustive-maps";
import { facetIdsOf, type FacetFilters } from "@/lib/facets";
import { isMetadataMatchKind } from "@/lib/media/browse";
import { BrowseFacetPicker } from "./browse-facet-picker";
import { type CompletenessFilter, CompletenessFilterControls } from "./completeness-filter";
import classes from "./facet-filter-controls.module.css";

/** URL / 控件用的三态; null = 不限. */
export type HasFilesFilter = boolean | null;
/** (fork) 弃置筛选: ``null`` 默认 (不含), ``"all"`` 都显示. */
export type DiscardFilter = HasFilesFilter | "all";

export type FilePhaseFilters = {
  has_subtitle: HasFilesFilter;
  uncensored: HasFilesFilter;
  mosaic: Mosaic | null;
  definition: (typeof FILE_DEFINITIONS)[number] | null;
  content_type: ContentType | null;
};

interface FacetFilterControlsProps {
  /** 是否展开高级筛选表单. */
  opened: boolean;
  /** 当前已激活的过滤参数; 已选同一实体时禁用对应选项. */
  filters: FacetFilters;
  matchAny: MetadataMatchGroup[] | undefined;
  onMatchChange: (kind: MetadataMatchGroup, matchAny: boolean) => void;
  onFacetChange: (kind: FacetKind, ids: number[]) => void;
  /** 当前媒体库筛选; 空数组 = 全部. */
  libraryIds: number[];
  libraries: LibraryResponse[];
  onLibrariesChange: (ids: number[]) => void;
  /** 当前关联文件筛选; null = 不限. */
  hasFiles: HasFilesFilter;
  onHasFilesChange: (value: HasFilesFilter) => void;
  /** 片库级 VR 判定 (来自标签), 与文件相位无关. */
  vr: HasFilesFilter;
  onVrChange: (value: HasFilesFilter) => void;
  /** 弃置状态; null = 不限. */
  discarded: DiscardFilter;
  onDiscardedChange: (value: DiscardFilter) => void;
  filePhase: FilePhaseFilters;
  onFilePhaseChange: (value: FilePhaseFilters) => void;
  /** 信息完整度筛选. */
  completeness: CompletenessFilter;
  onCompletenessChange: (value: CompletenessFilter) => void;
  /** 变性/伪娘类演员标记筛选 (fork). */
  performerFlag: PerformerFlagFilters;
  onPerformerFlagChange: (value: PerformerFlagFilters) => void;
  /** 合集识别的筛选组 (fork). */
  compilation: ReactNode;
  /** 简介翻译状态筛选 (fork); null = 不限. */
  plotTranslation: PlotTranslationState | null;
  onPlotTranslationChange: (value: PlotTranslationState | null) => void;
}

export type PlotTranslationState = (typeof PLOT_TRANSLATION_STATES)[number];

export interface PerformerFlagFilters {
  level: (typeof PERFORMER_FLAG_LEVELS)[number] | null;
  category: (typeof PERFORMER_CATEGORIES)[number] | null;
}

function BooleanFilter({
  label,
  value,
  onChange,
  labels,
}: {
  label: string;
  value: HasFilesFilter;
  onChange: (value: HasFilesFilter) => void;
  /** 默认 不限 / 是 / 否; 有专用说法的筛选自带三个选项名. */
  labels?: { any: string; yes: string; no: string };
}) {
  const { t } = useTranslation("metadata");
  return (
    <TriStateSegment
      label={label}
      value={value === null ? undefined : value ? "true" : "false"}
      anyLabel={labels?.any ?? t("search.any")}
      yesLabel={labels?.yes ?? t("search.yes")}
      noLabel={labels?.no ?? t("search.no")}
      onChange={(next) => onChange(next === undefined ? null : next === "true")}
    />
  );
}

function DiscardedFilter({
  value,
  onChange,
}: {
  value: DiscardFilter;
  onChange: (value: DiscardFilter) => void;
}) {
  const { t } = useTranslation("metadata");
  const labels = {
    any: "search.discardedAny",
    true: "search.discardedOnly",
    false: "search.discardedExclude",
    all: "search.discardedAll",
  } as const;
  return (
    <Input.Wrapper label={t("search.discarded")} size="sm" maw="100%">
      <EnumToggle<keyof typeof labels>
        ariaLabel={t("search.discarded")}
        options={["any", "true", "false", "all"]}
        value={value === null ? "any" : (`${value}` as keyof typeof labels)}
        onChange={(next) =>
          onChange(next === "any" ? null : next === "all" ? "all" : next === "true")
        }
        getLabel={(option) => t(labels[option])}
      />
    </Input.Wrapper>
  );
}

/**
 * 「不限」的占位值. 不能用 `"any"` 这类普通词: 选项本身可能就叫 `any`
 * (演员标记等级的「全部会提示的」), 撞上后两段同值, 既选不中又会让分段控件反复重挂 ref 死循环.
 */
const UNSET = "\u0000unset";

export function EnumFilter<T extends string>({
  label,
  options,
  getLabel,
  value,
  onChange,
}: {
  label: string;
  options: readonly T[];
  getLabel: (option: T) => string;
  value: T | null;
  onChange: (value: T | null) => void;
}) {
  const { t } = useTranslation("metadata");
  return (
    <Input.Wrapper label={label} size="sm" maw="100%">
      <EnumToggle<T | typeof UNSET>
        ariaLabel={label}
        options={[UNSET, ...options]}
        value={value ?? UNSET}
        getLabel={(option) => (option === UNSET ? t("search.any") : getLabel(option))}
        onChange={(option) => onChange(option === UNSET ? null : option)}
      />
    </Input.Wrapper>
  );
}

export function FacetFilterControls({
  opened,
  filters,
  matchAny,
  onMatchChange,
  onFacetChange,
  libraryIds,
  libraries,
  onLibrariesChange,
  hasFiles,
  onHasFilesChange,
  vr,
  onVrChange,
  discarded,
  onDiscardedChange,
  filePhase,
  onFilePhaseChange,
  completeness,
  onCompletenessChange,
  performerFlag,
  onPerformerFlagChange,
  compilation,
  plotTranslation,
  onPlotTranslationChange,
}: FacetFilterControlsProps) {
  const { t } = useTranslation("metadata");

  return (
    <BrowseFilterPanel opened={opened}>
      <BrowseFilterSection label={t("search.facetSection")} icon={<IconTags size={16} />}>
        <div className={classes.facetGrid}>
          {FACET_KINDS.map((kind) => (
            <BrowseFacetPicker
              key={kind}
              kind={kind}
              label={t(`browse.kinds.${kind}`)}
              ids={facetIdsOf(filters, kind)}
              enabled={opened}
              onChange={(ids) => onFacetChange(kind, ids)}
              match={
                isMetadataMatchKind(kind)
                  ? {
                      any: matchAny?.includes(kind) ?? false,
                      onChange: (any) => onMatchChange(kind, any),
                    }
                  : undefined
              }
            />
          ))}
          <BrowseFacetPicker
            options={libraries}
            label={t("search.library")}
            ids={libraryIds}
            enabled={opened}
            onChange={onLibrariesChange}
          />
        </div>
      </BrowseFilterSection>
      <BrowseFilterSection label={t("search.filmFilesSection")} icon={<IconMovie size={16} />}>
        <div className={classes.compactFields}>
          <BooleanFilter
            label={t("search.hasFiles")}
            value={hasFiles}
            onChange={onHasFilesChange}
          />
          <BooleanFilter label={t("search.vr")} value={vr} onChange={onVrChange} />
          {/* (fork) 弃置有四档: 默认 (不含) / 只显示 / 不显示 / 都显示 */}
          <DiscardedFilter value={discarded} onChange={onDiscardedChange} />
          <BooleanFilter
            label={t("search.hasSubtitle")}
            value={filePhase.has_subtitle}
            onChange={(has_subtitle) => onFilePhaseChange({ ...filePhase, has_subtitle })}
          />
          <BooleanFilter
            label={t("search.uncensored")}
            value={filePhase.uncensored}
            onChange={(uncensored) => onFilePhaseChange({ ...filePhase, uncensored })}
          />
        </div>
        <div className={classes.compactFields}>
          <EnumFilter
            label={t("search.contentType")}
            options={CONTENT_TYPES}
            getLabel={(contentType) => t(`search.contentTypes.${contentType}`)}
            value={filePhase.content_type}
            onChange={(content_type) => onFilePhaseChange({ ...filePhase, content_type })}
          />
          <EnumFilter
            label={t("search.mosaic")}
            options={MOSAICS}
            getLabel={(mosaic) => t(`search.mosaics.${mosaic}`)}
            value={filePhase.mosaic}
            onChange={(mosaic) => onFilePhaseChange({ ...filePhase, mosaic })}
          />
          <EnumFilter
            label={t("search.definition")}
            options={FILE_DEFINITIONS}
            getLabel={(definition) => definition}
            value={filePhase.definition}
            onChange={(definition) => onFilePhaseChange({ ...filePhase, definition })}
          />
        </div>
      </BrowseFilterSection>
      <BrowseFilterSection label={t("search.plotSection")} icon={<IconLanguage size={16} />}>
        <div className={classes.compactFields}>
          <EnumFilter
            label={t("search.plotTranslation")}
            options={PLOT_TRANSLATION_STATES}
            getLabel={(state) => t(`search.plotTranslations.${state}`)}
            value={plotTranslation}
            onChange={onPlotTranslationChange}
          />
        </div>
      </BrowseFilterSection>
      <BrowseFilterSection label={t("search.performerFlag")} icon={<IconAlertTriangle size={16} />}>
        <div className={classes.compactFields}>
          <EnumFilter
            label={t("search.performerFlagLevel")}
            options={PERFORMER_FLAG_LEVELS}
            getLabel={(level) =>
              level === "any"
                ? t("search.performerFlagAny")
                : t(`search.performerFlagLevels.${level}`)
            }
            value={performerFlag.level}
            onChange={(level) => onPerformerFlagChange({ ...performerFlag, level })}
          />
          <EnumFilter
            label={t("search.performerFlagCategory")}
            options={PERFORMER_CATEGORIES}
            getLabel={(category) => t(`performerFlag.categories.${category}`)}
            value={performerFlag.category}
            onChange={(category) => onPerformerFlagChange({ ...performerFlag, category })}
          />
        </div>
      </BrowseFilterSection>
      {compilation}
      <CompletenessFilterControls
        value={completeness}
        onChange={onCompletenessChange}
        enabled={opened}
      />
    </BrowseFilterPanel>
  );
}
