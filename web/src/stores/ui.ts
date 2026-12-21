import { create } from "zustand";
import { persist } from "zustand/middleware";
import type { ColumnWidths } from "@/hooks/use-resizable-columns";
import {
  DEFAULT_METADATA_SORT_PREFERENCE,
  type MetadataSortPreference,
  metadataSortPreferenceSchema,
} from "@/lib/media/browse";
import {
  actorListDefaultsSchema,
  feedsListDefaultsSchema,
  type NavListDefaults,
  type NavListDefaultsUpdate,
  type NavListKey,
  metaListDefaultsSchema,
  withoutListDefault,
  withListDefault,
} from "@/lib/nav-defaults";
import {
  clampPageSize,
  DEFAULT_PAGE_SIZES,
  type PageSize,
  type PageSizeKey,
} from "@/lib/page-size";
import { DEFAULT_SHOWN_LOG_LEVELS, shownLogLevels } from "@/lib/log-levels"; // (fork)
import type { LogLevel } from "./logs";

type Theme = "light" | "dark" | "auto";
type Language = "zh-CN" | "en";
type BrowseFilterPage = "meta" | "actors" | "tasks";
/** (fork) 系列补全总览的显示方式. */
export const SERIES_OVERVIEW_VIEWS = ["list", "grid"] as const;
export type SeriesOverviewView = (typeof SERIES_OVERVIEW_VIEWS)[number];

const STORAGE_KEY = "amane-web";

/** 与 MetaTable 列 key 对齐. */
export type MetaTableColumnKey =
  | "number"
  | "title"
  | "studio"
  | "release"
  | "updated_at"
  | "file_count"
  | "score";

/** 与 ActorTable 列 key 对齐. */
export type ActorTableColumnKey =
  | "name"
  | "count"
  | "gender"
  | "birthday"
  | "height"
  | "bust"
  | "waist"
  | "hip"
  | "cup"
  | "has_image"
  | "updated_at";

interface UIState {
  navbarCollapsed: boolean;
  theme: Theme;
  language: Language;
  autoScroll: boolean;
  /** (fork) 日志页显示哪些等级 (没选的不显示), 默认信息及以上; 读回经 `shownLogLevels` 校验. */
  logLevelFilter: LogLevel[];
  pageSizes: Record<PageSizeKey, PageSize>;
  /** 片库 list 列宽覆盖; 缺省列采用组件内默认值. */
  metaColumnWidths: ColumnWidths<MetaTableColumnKey>;
  /** 演员 list 列宽覆盖. */
  actorColumnWidths: ColumnWidths<ActorTableColumnKey>;
  /**
   * 播放源的用户顺序, 元素是来源 ID.
   *
   * 顺序只影响展示: 后端仍按来源 ID 返回, 详情页面板与插件页都按这里排. 不在表里的来源保持
   * 后端顺序追加在后, 因此新装与重装的来源落末位; 卸载不清理, 装回来仍在原位.
   */
  playbackSourceOrder: string[];
  /**
   * 侧栏「片库 / 演员 / 订阅」条目携带的默认列表参数.
   *
   * 只在从侧栏进入时注入 URL, 页面内不再引用; 读取经 `lib/nav-defaults.ts` 的 schema 校验, 非法项丢弃.
   */
  listDefaults: Partial<NavListDefaults>;
  browseFilterOpen: Partial<Record<BrowseFilterPage, boolean>>;
  /**
   * 演员详情页出演作品的排序记忆.
   *
   * 该页没有其它导航态, 排序不写地址栏, 由这里在会话之间保留; 片库排序仍以 URL 为准.
   */
  actorWorksSort: MetadataSortPreference;
  /** (fork) 系列作品清单的非正片总开关, 默认关 (都不显示). */
  seriesShowLimited: boolean;
  /** (fork) 总开关打开后逐类关掉的非正片类别 (`series-works-section.tsx` 的类别名). */
  seriesHiddenLimited: string[];
  /** (fork) 系列作品清单的排序 (`series-works-section.tsx` 的排序键), 默认发售日倒序. */
  seriesWorksSort: { sort_by: string; order: "asc" | "desc" };
  /** (fork) 系列补全总览的显示方式: 列表 (表格) 或海报墙, 默认列表. */
  seriesOverviewView: SeriesOverviewView;
  toggleNavbar: () => void;
  setNavbarCollapsed: (collapsed: boolean) => void;
  setTheme: (theme: Theme) => void;
  setLanguage: (language: Language) => void;
  setAutoScroll: (autoScroll: boolean) => void;
  setLogLevelFilter: (levels: LogLevel[]) => void;
  setPageSize: (key: PageSizeKey, size: PageSize) => void;
  setMetaColumnWidths: (widths: ColumnWidths<MetaTableColumnKey>) => void;
  setActorColumnWidths: (widths: ColumnWidths<ActorTableColumnKey>) => void;
  setPlaybackSourceOrder: (order: string[]) => void;
  setListDefault: (update: NavListDefaultsUpdate) => void;
  clearListDefault: (key: NavListKey) => void;
  setActorWorksSort: (sort: MetadataSortPreference) => void;
  setBrowseFilterOpen: (page: BrowseFilterPage, open: boolean) => void;
  setSeriesShowLimited: (show: boolean) => void; // (fork)
  setSeriesHiddenLimited: (categories: string[]) => void; // (fork)
  setSeriesWorksSort: (sort: { sort_by: string; order: "asc" | "desc" }) => void; // (fork)
  setSeriesOverviewView: (view: SeriesOverviewView) => void; // (fork)
}

export const useUIStore = create<UIState>()(
  persist(
    (set) => ({
      navbarCollapsed: false,
      theme: "dark",
      language: "zh-CN",
      autoScroll: true,
      logLevelFilter: [...DEFAULT_SHOWN_LOG_LEVELS], // (fork)
      pageSizes: { ...DEFAULT_PAGE_SIZES },
      metaColumnWidths: {},
      actorColumnWidths: {},
      playbackSourceOrder: [],
      listDefaults: {},
      browseFilterOpen: {},
      actorWorksSort: { ...DEFAULT_METADATA_SORT_PREFERENCE },
      seriesShowLimited: false, // (fork)
      seriesHiddenLimited: [], // (fork)
      seriesWorksSort: { sort_by: "release", order: "desc" }, // (fork)
      seriesOverviewView: "list", // (fork)
      toggleNavbar: () => set((s) => ({ navbarCollapsed: !s.navbarCollapsed })),
      setNavbarCollapsed: (collapsed) => set({ navbarCollapsed: collapsed }),
      setTheme: (theme) => set({ theme }),
      setLanguage: (language) => set({ language }),
      setAutoScroll: (autoScroll) => set({ autoScroll }),
      setLogLevelFilter: (levels) => set({ logLevelFilter: levels }),
      setPageSize: (key, size) =>
        set((s) => ({
          pageSizes: { ...s.pageSizes, [key]: size },
        })),
      setMetaColumnWidths: (widths) => set({ metaColumnWidths: widths }),
      setActorColumnWidths: (widths) => set({ actorColumnWidths: widths }),
      setPlaybackSourceOrder: (order) => set({ playbackSourceOrder: order }),
      setListDefault: (update) =>
        set((state) => ({ listDefaults: withListDefault(state.listDefaults, update) })),
      clearListDefault: (key) =>
        set((state) => ({ listDefaults: withoutListDefault(state.listDefaults, key) })),
      setActorWorksSort: (sort) => set({ actorWorksSort: sort }),
      setBrowseFilterOpen: (page, open) =>
        set((state) => ({ browseFilterOpen: { ...state.browseFilterOpen, [page]: open } })),
      setSeriesShowLimited: (show) => set({ seriesShowLimited: show }), // (fork)
      setSeriesHiddenLimited: (categories) => set({ seriesHiddenLimited: categories }), // (fork)
      setSeriesWorksSort: (sort) => set({ seriesWorksSort: sort }), // (fork)
      setSeriesOverviewView: (view) => set({ seriesOverviewView: view }), // (fork)
    }),
    {
      name: STORAGE_KEY,
      merge: (persisted, current) => {
        const p = persisted as Partial<UIState> | undefined;
        const pageSizes = { ...DEFAULT_PAGE_SIZES } as Record<PageSizeKey, PageSize>;
        for (const key of Object.keys(DEFAULT_PAGE_SIZES) as PageSizeKey[]) {
          const raw = p?.pageSizes?.[key];
          pageSizes[key] = clampPageSize(
            key,
            typeof raw === "number" ? raw : DEFAULT_PAGE_SIZES[key],
          );
        }
        return {
          ...current,
          ...p,
          pageSizes,
          metaColumnWidths: p?.metaColumnWidths ?? {},
          actorColumnWidths: p?.actorColumnWidths ?? {},
          playbackSourceOrder: p?.playbackSourceOrder ?? [],
          logLevelFilter: shownLogLevels(p?.logLevelFilter), // (fork)
          seriesShowLimited: p?.seriesShowLimited === true, // (fork)
          seriesHiddenLimited: Array.isArray(p?.seriesHiddenLimited)
            ? p.seriesHiddenLimited.filter((item) => typeof item === "string")
            : [], // (fork)
          seriesWorksSort:
            typeof p?.seriesWorksSort?.sort_by === "string" &&
            (p.seriesWorksSort.order === "asc" || p.seriesWorksSort.order === "desc")
              ? { sort_by: p.seriesWorksSort.sort_by, order: p.seriesWorksSort.order }
              : { sort_by: "release", order: "desc" }, // (fork)
          seriesOverviewView: p?.seriesOverviewView === "grid" ? "grid" : "list", // (fork)
          // 持久化值未经校验: 逐项过 schema, 非法项丢弃.
          listDefaults: {
            meta: metaListDefaultsSchema.safeParse(p?.listDefaults?.meta).data,
            actors: actorListDefaultsSchema.safeParse(p?.listDefaults?.actors).data,
            feeds: feedsListDefaultsSchema.safeParse(p?.listDefaults?.feeds).data,
          },
          browseFilterOpen: {
            meta:
              typeof p?.browseFilterOpen?.meta === "boolean" ? p.browseFilterOpen.meta : undefined,
            actors:
              typeof p?.browseFilterOpen?.actors === "boolean"
                ? p.browseFilterOpen.actors
                : undefined,
            tasks:
              typeof p?.browseFilterOpen?.tasks === "boolean"
                ? p.browseFilterOpen.tasks
                : undefined,
          },
          actorWorksSort: metadataSortPreferenceSchema.safeParse(p?.actorWorksSort).data ?? {
            ...DEFAULT_METADATA_SORT_PREFERENCE,
          },
        };
      },
    },
  ),
);
