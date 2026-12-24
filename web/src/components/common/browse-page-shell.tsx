import { Box, Drawer, Group, Stack } from "@mantine/core";
import { useDisclosure } from "@mantine/hooks";
import { IconAdjustmentsHorizontal } from "@tabler/icons-react";
import type { ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { BrowseFilterClearAction } from "@/components/common/browse-filter-summary";
import { APP_SHELL_MAIN_HEIGHT } from "@/components/layout/app-shell-metrics";
import { useNarrowViewport } from "@/hooks/use-narrow-viewport";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";

export interface BrowsePageShellProps {
  /** 标题区 (可含面包屑). */
  title: ReactNode;
  /**
   * 视图切换 (海报/列表, 词云/列表 等).
   * 与标题同一行居中, 作为全局模式总览.
   */
  viewSwitch?: ReactNode;
  /**
   * (fork) 标题行下方独立一行的页签 (如分类种类): 宽窄屏都占整行, 自己负责横向滚动 (用 `ScrollTabsList`),
   * 不放进 title 槽, 免得窄屏被视图切换盖住.
   */
  tabs?: ReactNode;
  /** 标题行右侧可选动作 (少用). 窄屏进筛选抽屉. */
  actions?: ReactNode;
  /**
   * (fork) 页面主动作 (如「新建」): 宽屏排在 `actions` 之后; 窄屏保持可见, 单独一行放在标题下, 不进筛选抽屉.
   */
  primaryAction?: ReactNode;
  /** 搜索行最左侧: 总计数等摘要 (不参与居中组; 小屏移到搜索上方). */
  summary?: ReactNode;
  /** 搜索框 - 与 extras / pageSize 组成居中控件组. */
  search: ReactNode;
  /** 搜索槽最大宽度 (px), 默认 480; 搜索槽内另有按钮时可放宽, 以免输入框被压缩. */
  searchMaxWidth?: number;
  /** 搜索右侧附属控件 (排序, 筛选). */
  extras?: ReactNode;
  /** 搜索右侧末尾 (分页大小). */
  pageSize?: ReactNode;
  /**
   * 高级筛选面板 (控件在面板里应常驻展开, 如 `opened` 恒为 true).
   * (fork) 宽屏进右侧抽屉 (不再插在列表上方, 展开时不会把影片推出第一屏); 窄屏进底部面板, 与它的开关同处一地.
   */
  filterPanel?: ReactNode;
  /** (fork) 宽屏右侧筛选抽屉是否打开; 由页面上的「筛选」按钮控制. 窄屏不用. */
  filterOpened?: boolean;
  onFilterOpenedChange?: (open: boolean) => void;
  onClearFilters?: () => void;
  /**
   * 撑满 AppShell.Main 剩余高度, children 吃掉标题/搜索之下的空间.
   * 给 list + ListToolbar; 不要给依赖 window 滚动的 grid/cloud.
   */
  fill?: boolean;
  children: ReactNode;
}

/**
 * 片库 / 分类共用的浏览页壳.
 *
 * 宽屏标头层级:
 * 1. 标题 | **居中视图切换** | 右侧动作
 * 2. 左侧摘要 | **(搜索+排序/筛选/每页条数) 整体居中**
 *
 * 窄屏只剩一行 (标题 + 视图切换 + 筛选入口), 其余控件全进底部面板 (见 docs/dev/frontend.md).
 * 因此调用方必须把高级筛选面板经 `filterPanel` 传进来, 不能自行放进 children; 同一批控件只渲染一处.
 *
 * 搜索宽度为 min(searchMaxWidth, 可用宽), 控件组 max-width:100% + min-width:0, 避免小屏横向滚动.
 * fill 时高度钉在 Main 内容区, 标题/搜索不滚, children 必须自己消化剩余高度.
 */
export function BrowsePageShell({
  title,
  viewSwitch,
  tabs,
  actions,
  primaryAction,
  summary,
  search,
  searchMaxWidth = 480,
  extras,
  pageSize,
  filterPanel,
  filterOpened = false,
  onFilterOpenedChange,
  onClearFilters,
  fill = false,
  children,
}: BrowsePageShellProps) {
  const { t } = useTranslation("common");
  const narrowViewport = useNarrowViewport("md");
  const [filtersOpened, { open: openFilters, close: closeFilters }] = useDisclosure(false);
  const drawerOpen = narrowViewport && filtersOpened;

  return (
    <Stack
      gap="md"
      style={{
        minWidth: 0,
        // fill: 高度钉在 Main 内容区; 纵向仍可滚动, 避免 chrome 过高时把分页裁掉.
        ...(fill
          ? { height: APP_SHELL_MAIN_HEIGHT, overflowY: "auto", overflowX: "hidden" }
          : undefined),
      }}
    >
      <Box
        pb="md"
        style={{
          borderBottom: "1px solid var(--mantine-color-default-border)",
          minWidth: 0,
          flexShrink: 0,
        }}
      >
        <Stack gap="md" style={{ minWidth: 0 }}>
          {/* 三列标题行需要 md: sm 断点上导航栏刚展开, 内容宽度反而收窄. */}
          <Box
            visibleFrom="md"
            style={{
              display: "grid",
              gridTemplateColumns: "minmax(0, 1fr) auto minmax(0, 1fr)",
              gap: "var(--mantine-spacing-sm)",
              alignItems: "center",
              minWidth: 0,
            }}
          >
            <Box style={{ minWidth: 0 }}>{title}</Box>
            <Box style={{ minWidth: 0 }}>{viewSwitch}</Box>
            <Group justify="flex-end" gap="sm" wrap="wrap">
              {actions}
              {primaryAction}
            </Group>
          </Box>

          {/* (fork) 放不下时视图切换与筛选入口换到标题下一行, 不挤压标题. */}
          <Group hiddenFrom="md" gap="xs" wrap="wrap" style={{ minWidth: 0 }}>
            <Box style={{ flex: "1 0 auto", maxWidth: "100%" }}>{title}</Box>
            <Group gap="xs" wrap="nowrap" style={{ minWidth: 0, maxWidth: "100%" }}>
              {viewSwitch != null && <Box style={{ minWidth: 0 }}>{viewSwitch}</Box>}
              <HintedActionIcon
                label={t("actions.filters")}
                variant="light"
                size="lg"
                onClick={openFilters}
              >
                <IconAdjustmentsHorizontal size={18} />
              </HintedActionIcon>
            </Group>
          </Group>

          {tabs != null && <Box style={{ minWidth: 0 }}>{tabs}</Box>}

          {primaryAction != null && (
            <Box hiddenFrom="md" style={{ minWidth: 0 }}>
              {primaryAction}
            </Box>
          )}

          {narrowViewport ? null : (
            <Stack gap="md" style={{ minWidth: 0 }}>
              {/* 居中控件组在 lg 以下占满整行, 总数只能单独成行, 否则与搜索框重叠 */}
              {summary != null && <Box hiddenFrom="lg">{summary}</Box>}

              {/* (fork) 摘要在 lg 以上占左列、不再绝对定位, 控件组在余下宽度里居中, 二者不会重叠. */}
              <Group wrap="nowrap" align="center" gap="md" w="100%" style={{ minWidth: 0 }}>
                {summary != null && (
                  <Box visibleFrom="lg" style={{ flex: "0 0 auto" }}>
                    {summary}
                  </Box>
                )}
                <Group
                  justify="center"
                  align="center"
                  gap="xs"
                  wrap="wrap"
                  style={{ minWidth: 0, flex: "1 1 0" }}
                >
                  <Box
                    style={{
                      flex: "1 1 12rem",
                      maxWidth: searchMaxWidth,
                      minWidth: 0,
                      width: "100%",
                    }}
                  >
                    {search}
                  </Box>
                  {extras}
                  {pageSize}
                </Group>
              </Group>
            </Stack>
          )}
        </Stack>
      </Box>

      <Drawer
        opened={drawerOpen}
        onClose={closeFilters}
        position="bottom"
        size="60%"
        title={t("actions.filters")}
      >
        <Stack gap="md" style={{ minWidth: 0 }}>
          {onClearFilters != null ? (
            <Group justify="space-between" gap="xs">
              {summary}
              <BrowseFilterClearAction onClear={onClearFilters} />
            </Group>
          ) : (
            summary
          )}
          <Box style={{ minWidth: 0 }}>{search}</Box>
          {filterPanel}
          {extras}
          {pageSize}
          {actions != null && (
            <Group justify="flex-end" gap="sm" wrap="wrap">
              {actions}
            </Group>
          )}
        </Stack>
      </Drawer>

      {/* (fork) 宽屏筛选面板: 右侧抽屉, 遮罩很淡且不锁滚动, 改动即时生效, 后面的列表实时刷新. */}
      {narrowViewport || filterPanel == null ? null : (
        <Drawer
          opened={filterOpened}
          onClose={() => onFilterOpenedChange?.(false)}
          position="right"
          size={440}
          title={t("actions.filters")}
          lockScroll={false}
          overlayProps={{ backgroundOpacity: 0.15 }}
        >
          <Stack gap="sm" style={{ minWidth: 0 }}>
            {onClearFilters != null && (
              <Group justify="flex-end">
                <BrowseFilterClearAction onClear={onClearFilters} />
              </Group>
            )}
            {filterPanel}
          </Stack>
        </Drawer>
      )}

      <Stack gap="md" style={{ minWidth: 0, ...(fill ? { flex: 1, minHeight: 0 } : undefined) }}>
        {children}
      </Stack>
    </Stack>
  );
}
