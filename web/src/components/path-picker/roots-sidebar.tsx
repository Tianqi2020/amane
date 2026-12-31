import { Loader, ScrollArea, Stack, Text, Tooltip, UnstyledButton } from "@mantine/core";
import {
  IconBooks,
  IconDeviceDesktop,
  IconDeviceFloppy,
  IconDisc,
  IconFolder,
  IconServer2,
} from "@tabler/icons-react";
import type { ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { listLibrariesOptions, listRootsOptions } from "@/client/@tanstack/react-query.gen";
import type { RootEntry } from "@/client/types.gen";
import { QueryError } from "@/components/common/query-error";

interface RootsSidebarProps {
  /** 当前浏览位置 (服务端规范路径), 用来高亮所在的盘符 / 文件夹. */
  currentPath?: string;
  onNavigate: (path: string) => void;
}

/** 比较用: 统一斜杠方向与大小写 (Windows 盘符与 UNC 不分大小写). */
function pathKey(p: string): string {
  return p.replace(/\\/g, "/").replace(/\/+$/, "").toLowerCase();
}

function isUnder(path: string | undefined, root: string): boolean {
  if (!path) return false;
  const a = pathKey(path);
  const b = pathKey(root);
  return a === b || a.startsWith(`${b}/`);
}

function driveIcon(kind: RootEntry["kind"]) {
  switch (kind) {
    case "network":
      return <IconServer2 size={16} />;
    case "removable":
      return <IconDeviceFloppy size={16} />;
    case "optical":
      return <IconDisc size={16} />;
    case "folder":
      return <IconFolder size={16} />;
    default:
      return <IconDeviceDesktop size={16} />;
  }
}

function SidebarItem({
  icon,
  label,
  title,
  active,
  disabled,
  disabledHint,
  onClick,
}: {
  icon: ReactNode;
  label: string;
  title?: string;
  active: boolean;
  disabled?: boolean;
  disabledHint?: string;
  onClick: () => void;
}) {
  const button = (
    <UnstyledButton
      onClick={onClick}
      disabled={disabled}
      px="xs"
      py={5}
      style={{
        display: "flex",
        alignItems: "center",
        gap: 8,
        width: "100%",
        borderRadius: "var(--mantine-radius-sm)",
        backgroundColor: active ? "var(--mantine-color-blue-light)" : undefined,
        opacity: disabled ? 0.45 : 1,
        cursor: disabled ? "not-allowed" : "pointer",
      }}
    >
      <span style={{ display: "flex", flexShrink: 0, color: "var(--mantine-color-blue-6)" }}>
        {icon}
      </span>
      <Text
        size="sm"
        style={{ minWidth: 0, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}
      >
        {label}
      </Text>
    </UnstyledButton>
  );
  const hint = disabled ? disabledHint : title;
  return hint ? (
    <Tooltip label={hint} multiline maw={320} openDelay={disabled ? 0 : 400} withinPortal>
      <div>{button}</div>
    </Tooltip>
  ) : (
    button
  );
}

function SectionTitle({ children }: { children: ReactNode }) {
  return (
    <Text size="xs" c="dimmed" fw={600} px="xs" pt="xs">
      {children}
    </Text>
  );
}

/**
 * (fork) 选路径弹窗左栏, 像资源管理器的导航窗格: 盘符 (含映射的网络盘)、放行的文件夹、已有媒体库的文件夹.
 * 不在放行范围内的盘符灰显, 提示怎样放行; 浏览本身仍由 /files 按安全目录把关.
 */
export function RootsSidebar({ currentPath, onNavigate }: RootsSidebarProps) {
  const { t } = useTranslation("fileBrowser");
  const rootsQuery = useQuery(listRootsOptions());
  const { data: roots, isLoading } = rootsQuery;
  const { data: libraries } = useQuery(listLibrariesOptions());

  // 高亮最具体的那一项: 放行文件夹 / 库文件夹比盘符更具体.
  const candidates = [
    ...(roots?.drives ?? []).filter((d) => d.allowed).map((d) => d.path),
    ...(roots?.allowed_dirs ?? []).map((d) => d.path),
    ...(libraries?.items ?? []).map((lib) => lib.path),
  ];
  const activeRoot = candidates
    .filter((root) => isUnder(currentPath, root))
    .sort((a, b) => pathKey(b).length - pathKey(a).length)[0];

  return (
    <ScrollArea h="100%" type="auto">
      <Stack gap={2} pb="xs">
        <SectionTitle>{t("roots.drives")}</SectionTitle>
        {isLoading && <Loader size="xs" mx="xs" />}
        {rootsQuery.isError && (
          <QueryError error={rootsQuery.error} onRetry={() => void rootsQuery.refetch()} />
        )}
        {(roots?.drives ?? []).map((d) => (
          <SidebarItem
            key={d.path}
            icon={driveIcon(d.kind)}
            label={d.label}
            title={d.remote ?? d.path}
            active={d.path === activeRoot}
            disabled={!d.allowed}
            disabledHint={t("roots.notAllowed")}
            onClick={() => onNavigate(d.path)}
          />
        ))}
        {roots?.allowed_dirs && roots.allowed_dirs.length > 0 && (
          <>
            <SectionTitle>{t("roots.allowed")}</SectionTitle>
            {roots.allowed_dirs.map((d) => (
              <SidebarItem
                key={d.path}
                icon={driveIcon("folder")}
                label={d.label}
                title={d.path}
                active={d.path === activeRoot}
                onClick={() => onNavigate(d.path)}
              />
            ))}
          </>
        )}
        {(libraries?.items.length ?? 0) > 0 && (
          <>
            <SectionTitle>{t("roots.libraries")}</SectionTitle>
            {libraries?.items.map((lib) => (
              <SidebarItem
                key={lib.id}
                icon={<IconBooks size={16} />}
                label={lib.name}
                title={lib.path}
                active={lib.path === activeRoot}
                onClick={() => onNavigate(lib.path)}
              />
            ))}
          </>
        )}
      </Stack>
    </ScrollArea>
  );
}
