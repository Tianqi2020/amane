import {
  AppShell,
  Badge,
  Box,
  Burger,
  Divider,
  Group,
  Menu,
  NavLink,
  ScrollArea,
  Text,
  Title,
  Tooltip,
} from "@mantine/core";
import { useDisclosure } from "@mantine/hooks";
import {
  IconBook,
  IconBookmark,
  IconBrandGithub,
  IconCategory,
  IconClock,
  IconDeviceMobile,
  IconFileText,
  IconFlask,
  IconFolders,
  IconLanguage,
  IconLayoutSidebarLeftCollapse,
  IconLayoutSidebarLeftExpand,
  IconListDetails,
  IconListTree,
  IconMessageChatbot,
  IconMoonStars,
  IconMovie,
  IconPuzzle,
  IconRss,
  IconSun,
  IconSunMoon,
  IconUsers,
  IconWorldSearch,
  type Icon,
} from "@tabler/icons-react";
import { Link, Outlet, useLocation, useNavigate } from "@tanstack/react-router";
import type { ParseKeys } from "i18next";
import { useMemo, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { APP_SHELL_HEADER_HEIGHT } from "@/components/layout/app-shell-metrics";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { ManualLink } from "@/components/layout/manual-link"; // (fork)
import { arrangeNav, navOwner, visibleNav } from "@/components/layout/nav-layout"; // (fork)
import { VersionMenu } from "@/components/layout/version-menu";
import { GlobalSearch } from "@/components/layout/global-search"; // (fork)
import { searchablePages } from "@/components/layout/page-search"; // (fork)
import { ConnectionAlertBadge, ConnectionNavDot } from "@/components/connections/connection-alert"; // (fork)
import { DependencyUpdatesBadge } from "@/components/dependencies/dependency-updates-badge"; // (fork)
import { SeriesAlertBell } from "@/components/series/series-alert-badge";
import { TranslationServiceBanner } from "@/components/llm-service/translation-service-banner";
import { UiPairingHost } from "@/components/auth/ui-pairing"; // (fork)
import { UnattendedBadge } from "@/components/auth/unattended"; // (fork)
import { SystemAlertsBanner } from "./system-alerts-banner";
import { ResumeBadge } from "@/components/task/resume-banner";
import { useConfig } from "@/hooks/use-config";
import { FeatureHiddenNotice } from "@/components/ui-features/feature-hidden-notice"; // (fork)
import { sectionTarget } from "@/lib/last-view"; // (fork)
import { isPathVisible, useFeatureVisible, useHiddenFeatures } from "@/lib/feature-visibility"; // (fork)
import { APP_NAME, GITHUB_URL } from "@/lib/app";
import { navItemClick } from "@/lib/nav-defaults";
import { toneColor } from "@/lib/ui-colors"; // (fork)
import { shellEnvironment } from "@/lib/shell";
import { useConnectionStore } from "@/stores/connection";
import { useUIStore } from "@/stores/ui";

type CommonKey = ParseKeys<"common">;

// (fork) 两个类型导出给 nav-layout.ts.
export interface NavItem {
  to: string;
  labelKey: CommonKey;
  icon: Icon;
  end?: boolean;
}

export interface NavGroup {
  key: string;
  labelKey: CommonKey;
  items: NavItem[];
}

export const NAV_GROUPS: NavGroup[] = [
  {
    key: "browse",
    labelKey: "nav.groups.browse",
    items: [
      { to: "/", labelKey: "nav.agent", icon: IconMessageChatbot },
      { to: "/meta", labelKey: "nav.meta", icon: IconMovie },
      { to: "/actors", labelKey: "nav.actors", icon: IconUsers },
      { to: "/catalog", labelKey: "nav.catalog", icon: IconCategory },
      { to: "/feeds", labelKey: "nav.feeds", icon: IconRss, end: true },
      { to: "/saved-queries", labelKey: "nav.savedQueries", icon: IconBookmark },
    ],
  },
  {
    key: "manage",
    labelKey: "nav.groups.manage",
    items: [
      { to: "/libraries", labelKey: "nav.libraries", icon: IconFolders },
      { to: "/plugins", labelKey: "nav.plugins", icon: IconPuzzle },
      { to: "/feeds/sources", labelKey: "nav.feedSources", icon: IconListTree },
      { to: "/manual", labelKey: "nav.manual", icon: IconBook },
    ],
  },
  {
    key: "ops",
    labelKey: "nav.groups.ops",
    items: [
      { to: "/tasks", labelKey: "nav.tasks", icon: IconListDetails },
      { to: "/schedules", labelKey: "nav.schedules", icon: IconClock },
      { to: "/logs", labelKey: "nav.logs", icon: IconFileText },
      { to: "/network", labelKey: "nav.networkCheck", icon: IconWorldSearch },
    ],
  },
];

// (fork) 侧栏按 nav-layout.ts 的登记表排, 上面的 NAV_GROUPS 保持上游原样 (只加了 export, 给测试核对); 这一份也供 lib/origin.ts 取导航名称.
export const SIDEBAR_GROUPS = arrangeNav(NAV_GROUPS);

function isNavActive(pathname: string, to: string, end = false): boolean {
  if (to === "/") return pathname === "/";
  if (end) return pathname === to || pathname === `${to}/`;
  return pathname === to || pathname.startsWith(`${to}/`);
}

/** (fork) 点侧栏当作重新进入页面: 没有「设为默认」时恢复上次的选择, 见 lib/last-view.ts. */
const NAV_STATE = { lastView: "arrive" } as const;

function NavItemLink({
  item,
  active,
  onNavigate,
}: {
  item: NavItem;
  /** (fork) 由 nav-layout.ts 按当前地址算出: 系列补全算「片库」, 查询预设算「助理」. */
  active: boolean;
  onNavigate?: () => void;
}) {
  const { t } = useTranslation("common");
  const navigate = useNavigate();
  const listDefaults = useUIStore((state) => state.listDefaults);
  const hidden = useHiddenFeatures(); // (fork)
  const Icon = item.icon;
  // (fork) 页签各有自己地址的页面: 回到上次停留的页签 (「设为默认」优先), 见 lib/last-view.ts.
  const resume = (to: string): boolean => {
    const target = sectionTarget(to);
    if (target === null || target === to || !isPathVisible(hidden, target)) return false;
    void navigate({ to: target, state: NAV_STATE });
    return true;
  };
  const shell = {
    label: t(item.labelKey),
    leftSection: <Icon size={18} stroke={1.6} />,
    active,
    variant: "filled" as const,
    style: { borderRadius: "var(--mantine-radius-md)" },
    // (fork) 「设置」旁的红点: 账号与密钥里有现在用不了的项; 数字: 有新版的依赖项
    rightSection:
      item.to === "/settings" ? (
        <Group gap={6} wrap="nowrap">
          <ConnectionNavDot />
          <DependencyUpdatesBadge />
        </Group>
      ) : undefined,
  };
  // 列表条目携带该页的默认参数: 入口地址不残留搜索词、页码与 agent 深链.
  // 路由的参数类型各不相同, 因此按 `to` 分支给字面量目标. 分类入口是种类索引页, 没有可承载的参数.
  if (item.to === "/meta") {
    return (
      <NavLink
        component={Link}
        to="/meta"
        onClick={(event) =>
          navItemClick(event, onNavigate, () => {
            if (listDefaults.meta === undefined && resume("/meta")) return;
            void navigate({ to: "/meta", search: listDefaults.meta ?? {}, state: NAV_STATE });
          })
        }
        {...shell}
      />
    );
  }
  if (item.to === "/actors") {
    return (
      <NavLink
        component={Link}
        to="/actors"
        onClick={(event) =>
          navItemClick(
            event,
            onNavigate,
            () =>
              void navigate({ to: "/actors", search: listDefaults.actors ?? {}, state: NAV_STATE }),
          )
        }
        {...shell}
      />
    );
  }
  if (item.to === "/feeds") {
    return (
      <NavLink
        component={Link}
        to="/feeds"
        onClick={(event) =>
          navItemClick(event, onNavigate, () => {
            if (listDefaults.feeds === undefined && resume("/feeds")) return;
            void navigate({ to: "/feeds", search: listDefaults.feeds ?? {}, state: NAV_STATE });
          })
        }
        {...shell}
        activeOptions={{ exact: true, includeSearch: false }}
      />
    );
  }
  // (fork) 「日志与数据」从侧栏进先看日志; 别处不带页签的旧地址仍是「占用与清理」.
  if (item.to === "/data") {
    return (
      <NavLink
        component={Link}
        to="/data"
        onClick={(event) =>
          navItemClick(
            event,
            onNavigate,
            () => void navigate({ to: "/data", search: { tab: "logs" } }),
          )
        }
        {...shell}
      />
    );
  }
  return (
    <NavLink
      component={Link}
      to={item.to}
      state={NAV_STATE} // (fork)
      onClick={(event) => {
        // (fork) 没记过别的页签时走链接本身
        const target = sectionTarget(item.to);
        if (target === null || target === item.to || !isPathVisible(hidden, target)) {
          onNavigate?.();
          return;
        }
        navItemClick(event, onNavigate, () => void resume(item.to));
      }}
      {...shell}
      activeOptions={item.end ? { exact: true, includeSearch: false } : undefined}
    />
  );
}

function ThemeToggle() {
  const theme = useUIStore((s) => s.theme);
  const setTheme = useUIStore((s) => s.setTheme);
  const { t } = useTranslation("common");

  const next = theme === "light" ? "dark" : theme === "dark" ? "auto" : "light";
  const icon =
    theme === "light" ? (
      <IconSun size={18} />
    ) : theme === "dark" ? (
      <IconMoonStars size={18} />
    ) : (
      <IconSunMoon size={18} />
    );

  return (
    <HintedActionIcon
      variant="subtle"
      color="gray"
      size="lg"
      onClick={() => setTheme(next)}
      label={t(`theme.${theme}`)}
    >
      {icon}
    </HintedActionIcon>
  );
}

function LanguageMenu({ visibleFrom }: { visibleFrom?: "sm" }) {
  const { t, i18n } = useTranslation("common");
  const setLanguage = useUIStore((s) => s.setLanguage);

  return (
    <Menu position="bottom-end" shadow="md">
      <Menu.Target>
        <HintedActionIcon
          label={t("form.language")}
          variant="subtle"
          color="gray"
          size="lg"
          visibleFrom={visibleFrom}
        >
          <IconLanguage size={18} />
        </HintedActionIcon>
      </Menu.Target>
      <Menu.Dropdown>
        <Menu.Item
          onClick={() => {
            setLanguage("zh-CN");
            void i18n.changeLanguage("zh-CN");
          }}
        >
          {t("language.zh-CN")}
        </Menu.Item>
        <Menu.Item
          onClick={() => {
            setLanguage("en");
            void i18n.changeLanguage("en");
          }}
        >
          {t("language.en")}
        </Menu.Item>
      </Menu.Dropdown>
    </Menu>
  );
}

/**
 * 客户端设置入口: 服务器与登录态属于客户端, 不并入服务端配置. 只在壳内渲染 (判据见 lib/shell.ts).
 */
function ClientSettingsLink({ available }: { available: boolean }) {
  const { t } = useTranslation("common");
  const navigate = useNavigate();
  const { pathname } = useLocation();
  if (!available) return null;

  return (
    <HintedActionIcon
      variant="subtle"
      color={isNavActive(pathname, "/client") ? "brand" : "gray"}
      size="lg"
      onClick={() => void navigate({ to: "/client" })}
      label={t("nav.client")}
    >
      <IconDeviceMobile size={18} />
    </HintedActionIcon>
  );
}

function ConnectionIndicator() {
  const status = useConnectionStore((s) => s.status);
  const { t } = useTranslation("common");
  const color = status === "connected" ? "teal" : status === "reconnecting" ? "yellow" : "red";
  const labelKey =
    status === "connected"
      ? "status.connected"
      : status === "reconnecting"
        ? "status.reconnecting"
        : "status.disconnected";

  return (
    <HintedActionIcon variant="subtle" color="gray" size="lg" label={t(labelKey)}>
      <Box
        w={10}
        h={10}
        bg={`${color}.5`}
        style={{
          borderRadius: "50%",
          boxShadow:
            status === "reconnecting" ? `0 0 0 3px var(--mantine-color-${color}-2)` : undefined,
        }}
      />
    </HintedActionIcon>
  );
}

function HeaderSearch() {
  // (fork) 每一页都有, 带影片、演员、分类、设置与页面的建议, 见 global-search.tsx.
  const hidden = useHiddenFeatures();
  const pages = useMemo(
    () => searchablePages(SIDEBAR_GROUPS, (to) => isPathVisible(hidden, to)),
    [hidden],
  );
  return <GlobalSearch pages={pages} />;
}

function HeaderBrand() {
  // (fork) 助理对话入口隐藏时, 品牌链接回片库而不是落在隐藏的首页.
  const home = useFeatureVisible("agent") ? "/" : "/meta";
  return (
    <Group gap={8} wrap="nowrap" align="center">
      <Link to={home} style={{ textDecoration: "none", color: "inherit", whiteSpace: "nowrap" }}>
        <Group gap={8} wrap="nowrap" align="center">
          <img
            src="/favicon.svg"
            width={22}
            height={22}
            alt=""
            aria-hidden
            style={{ display: "block" }}
          />
          <Title order={4}>{APP_NAME}</Title>
        </Group>
      </Link>
      {/* 窄屏顶栏只保留品牌与图标动作, 版本号在侧栏内呈现; 不加包装元素, 避免改变宽屏下的行内基线. */}
      <VersionMenu visibleFrom="sm" />
    </Group>
  );
}

/** 测试模式开着时的顶栏标记, 点击跳到设置页的测试模式卡片. */
function TestModeBadge() {
  const { t } = useTranslation("common");
  const navigate = useNavigate();
  // 只读已有的配置查询: 状态接口要读账本并扫描存放处, 不该由常驻的顶栏轮询.
  const { data: config } = useConfig();
  if (!config?.test_mode?.enabled) return null;
  return (
    <Tooltip label={t("testMode.hint")}>
      <Badge
        color={toneColor("test")}
        variant="filled"
        leftSection={<IconFlask size={12} />}
        style={{ cursor: "pointer", flexShrink: 0 }}
        onClick={() => void navigate({ to: "/settings", search: { section: "test_mode" } })}
      >
        {t("testMode.badge")}
      </Badge>
    </Tooltip>
  );
}

function GithubLink({ visibleFrom }: { visibleFrom?: "sm" }) {
  const { t } = useTranslation("common");

  return (
    <HintedActionIcon
      label={t("about.github")}
      component="a"
      href={GITHUB_URL}
      target="_blank"
      rel="noreferrer"
      variant="subtle"
      color="gray"
      size="lg"
      visibleFrom={visibleFrom}
    >
      <IconBrandGithub size={18} />
    </HintedActionIcon>
  );
}

export function AppShellLayout(): ReactNode {
  const { t } = useTranslation("common");
  const [mobileOpened, { toggle: toggleMobile, close: closeMobile }] = useDisclosure(false);
  const desktopCollapsed = useUIStore((s) => s.navbarCollapsed);
  const toggleDesktop = useUIStore((s) => s.toggleNavbar);
  const shell = shellEnvironment();
  const hiddenFeatures = useHiddenFeatures(); // (fork)
  // (fork) 设置里隐藏的功能不显示导航项; 整组都隐藏时连组名一起去掉.
  const { pathname } = useLocation();
  const navGroups = visibleNav(SIDEBAR_GROUPS, (to) => isPathVisible(hiddenFeatures, to));
  const navActive = navOwner(
    pathname,
    navGroups.flatMap((group) => group.items),
  );

  return (
    <AppShell
      header={{ height: APP_SHELL_HEADER_HEIGHT }}
      navbar={{
        width: 260,
        breakpoint: "sm",
        collapsed: { mobile: !mobileOpened, desktop: desktopCollapsed },
      }}
      padding="md"
    >
      <AppShell.Header>
        <Group h="100%" px="md" gap="sm" wrap="nowrap">
          <Burger opened={mobileOpened} onClick={toggleMobile} hiddenFrom="sm" size="sm" />
          <HintedActionIcon
            label={t("form.toggleNavbar")}
            variant="subtle"
            color="gray"
            size="lg"
            visibleFrom="sm"
            onClick={toggleDesktop}
          >
            {desktopCollapsed ? (
              <IconLayoutSidebarLeftExpand size={18} />
            ) : (
              <IconLayoutSidebarLeftCollapse size={18} />
            )}
          </HintedActionIcon>
          <HeaderBrand />
          <HeaderSearch />
          <Group ml="auto" gap="xs" wrap="nowrap">
            <ResumeBadge />
            <TestModeBadge />
            <SeriesAlertBell />
            <ConnectionAlertBadge />
            <ConnectionIndicator />
            <ThemeToggle />
            {/* 窄屏顶栏放不下语言切换 (会被右缘裁掉一半), 该入口收进侧栏底部. */}
            <UnattendedBadge /> {/* (fork) */}
            <LanguageMenu visibleFrom="sm" />
            <ManualLink visibleFrom="sm" /> {/* (fork) */}
            <ClientSettingsLink available={shell != null} />
            {/* 窄屏顶栏放不下外链, 该入口收进侧栏底部. */}
            <GithubLink visibleFrom="sm" />
          </Group>
        </Group>
      </AppShell.Header>

      <AppShell.Navbar p="sm">
        <ScrollArea
          style={{ flex: 1 }}
          offsetScrollbars
          // 侧栏滚到尽头时不许把滚动传给底下的页面 (触屏上尤其明显).
          viewportProps={{ style: { overscrollBehavior: "contain" } }}
        >
          {navGroups.map((group) => (
            <div key={group.key} style={{ marginBottom: 16 }}>
              <Text
                size="xs"
                fw={700}
                c="dimmed"
                px="xs"
                mb={4}
                style={{ textTransform: "uppercase", letterSpacing: 0.5 }}
              >
                {t(group.labelKey)}
              </Text>
              {group.items.map((item) => (
                <NavItemLink
                  key={item.to}
                  item={item}
                  active={item.to === navActive}
                  onNavigate={closeMobile}
                />
              ))}
            </div>
          ))}
        </ScrollArea>
        {/* (fork) 「设置」在「程序」组里, 不再单独放底部. */}
        {/* 窄屏顶栏放不下版本与外链, 收进侧栏底部. */}
        <Divider hiddenFrom="sm" />
        <Group hiddenFrom="sm" gap="xs" px="xs" pt="sm" wrap="nowrap">
          <VersionMenu />
          <Box ml="auto">
            <ManualLink onNavigate={closeMobile} /> {/* (fork) */}
          </Box>
          <LanguageMenu />
          <GithubLink />
        </Group>
      </AppShell.Navbar>

      <AppShell.Main>
        <UiPairingHost /> {/* (fork) */}
        <SystemAlertsBanner />
        <TranslationServiceBanner />
        <FeatureHiddenNotice /> {/* (fork) */}
        <Outlet />
      </AppShell.Main>
    </AppShell>
  );
}
