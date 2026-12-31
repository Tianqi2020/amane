import {
  Alert,
  Button,
  Checkbox,
  Group,
  Loader,
  ScrollArea,
  Stack,
  Text,
  TextInput,
  Tooltip,
  UnstyledButton,
} from "@mantine/core";
import {
  IconArrowLeft,
  IconArrowRight,
  IconArrowUp,
  IconChevronRight,
  IconDeviceDesktop,
  IconEye,
  IconEyeOff,
  IconFile,
  IconFolder,
  IconServer2,
} from "@tabler/icons-react";
import { useQuery } from "@tanstack/react-query";
import { useLayoutEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { listRootsOptions } from "@/client/@tanstack/react-query.gen";
import type { FileItem } from "@/client/types.gen";
import { QueryError } from "@/components/common/query-error";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { useFileList } from "@/hooks/use-files";
import { extractErrorMessage } from "@/lib/api-error";
import { canonicalAncestor, splitCanonicalPath } from "@/lib/canonical-path";
import { RootsSidebar } from "./roots-sidebar";

/** (fork) 虚拟位置「此电脑」: 列出全部盘符, 不请求 /files. */
const COMPUTER = "::computer";

/** 比较用的路径写法: 斜杠统一、去尾斜杠、不分大小写 (放行判断与服务端一样按前缀). */
function pathKey(p: string): string {
  return p.replaceAll("\\", "/").replace(/\/+$/, "").toLowerCase();
}

interface FileBrowserProps {
  /** 起始浏览路径 (仅作首次请求起点; 渲染由服务端规范 path 驱动). */
  initialPath?: string;
  /** Callback when selection is confirmed. */
  onSelect: (paths: string[]) => void;
  /** Allow multiple selections. */
  allowMultiple?: boolean;
  /** What types can be selected: file, directory, or mixed. */
  selectionType?: "file" | "directory" | "mixed";
  /** Show the path input field. */
  showPathInput?: boolean;
  /** (fork) 左栏显示盘符、放行的文件夹与媒体库文件夹. */
  showRoots?: boolean;
}

export function FileBrowser({
  initialPath = ".",
  onSelect,
  allowMultiple = false,
  selectionType = "mixed",
  showPathInput = true,
  showRoots = true,
}: FileBrowserProps) {
  const { t } = useTranslation(["fileBrowser", "common"]);
  const [path, setPath] = useState(initialPath);
  const [pathInputValue, setPathInputValue] = useState(initialPath);
  // 相对路径输入时的基准目录 (当前浏览位置); 绝对导航时清空, 由服务端缺省回退.
  const [base, setBase] = useState<string | null>(null);
  const [selectedPaths, setSelectedPaths] = useState(new Set<string>());
  const [showHidden, setShowHidden] = useState(false);

  const atComputer = path === COMPUTER;
  const { data, error, isLoading, refetch } = useFileList({
    path,
    base: base ?? undefined,
    show_hidden: showHidden,
    enabled: !atComputer,
  });
  // 放行范围也用它判断 (向上、面包屑), 所以总是取.
  const rootsQuery = useQuery(listRootsOptions());
  const { data: roots } = rootsQuery;
  // (fork) 资源管理器式的后退 / 前进: 记的是导航前所在的规范位置.
  const [backStack, setBackStack] = useState<string[]>([]);
  const [forwardStack, setForwardStack] = useState<string[]>([]);
  const items = data?.items ?? [];
  const total = data?.total;

  // 报错时 react-query 会清空 data (keepPreviousData 仅在挂起期生效), 记录最近一次
  // 成功的规范路径 (render 期状态调整), 保证面包屑在错误态仍可点击返回.
  const [lastGoodPath, setLastGoodPath] = useState<string | null>(null);
  if (data?.path && data.path !== lastGoodPath) {
    setLastGoodPath(data.path);
  }

  /** 当前所在位置 (规范路径或「此电脑」), 后退 / 前进 / 向上都以它为准. */
  const here = atComputer ? COMPUTER : (data?.path ?? lastGoodPath ?? path);

  /** 跳到 target, 不动历史 (后退 / 前进用). */
  const jump = (target: string, nextBase: string | null = null) => {
    setPath(target);
    setPathInputValue(target === COMPUTER ? "" : target);
    setBase(nextBase);
  };

  /** 导航到 target 并记入历史 (点目录、面包屑、左栏、地址栏、向上). */
  const navigate = (target: string, nextBase: string | null = null) => {
    if (target === here && nextBase === null) return;
    setBackStack((prev) => [...prev, here]);
    setForwardStack([]);
    jump(target, nextBase);
  };

  const goBack = () => {
    const prev = backStack.at(-1);
    if (prev === undefined) return;
    setBackStack((s) => s.slice(0, -1));
    setForwardStack((f) => [here, ...f]);
    jump(prev);
  };

  const goForward = () => {
    const next = forwardStack[0];
    if (next === undefined) return;
    setForwardStack((f) => f.slice(1));
    setBackStack((b) => [...b, here]);
    jump(next);
  };

  /** 能否浏览: 在放行的盘或放行的文件夹里. 盘符列表还没取到时不拦, 交给服务端判. */
  const allowedRoots = roots
    ? [
        ...roots.drives.filter((d) => d.allowed).map((d) => pathKey(d.path)),
        ...(roots.allowed_dirs ?? []).map((d) => pathKey(d.path)),
      ]
    : null;
  const browsable = (location: string): boolean => {
    if (allowedRoots === null) return true;
    const key = pathKey(location);
    return allowedRoots.some((r) => key === r || key.startsWith(`${r}/`));
  };

  /** 上一级: 盘符根 / UNC 共享根 / POSIX 根再往上是「此电脑」; 上一级没有放行时也直接回「此电脑」. */
  const parentOf = (location: string): string | null => {
    if (location === COMPUTER) return null;
    const p = splitCanonicalPath(location);
    if (!p.root) return null;
    if (p.segments.length === 0) return COMPUTER;
    const parent = canonicalAncestor(p, p.segments.length - 1);
    return browsable(parent) ? parent : COMPUTER;
  };
  const upTarget = parentOf(here);

  const isItemSelectable = (item: FileItem) => {
    if (selectionType === "mixed") return true;
    return item.type === selectionType;
  };

  const handleItemClick = (item: FileItem) => {
    if (item.type === "directory") {
      navigate(item.path);
      return;
    }
    if (isItemSelectable(item)) {
      if (allowMultiple) {
        handleToggleSelection(item.path);
      } else {
        setSelectedPaths(new Set([item.path]));
      }
    }
  };

  const handleToggleSelection = (itemPath: string) => {
    setSelectedPaths((prev) => {
      const next = new Set(prev);
      if (next.has(itemPath)) {
        next.delete(itemPath);
      } else {
        next.add(itemPath);
      }
      return next;
    });
  };

  const handleSelectAll = () => {
    setSelectedPaths((prev) => {
      const next = new Set(prev);
      for (const item of items.filter(isItemSelectable)) {
        next.add(item.path);
      }
      return next;
    });
  };

  const handleClearAll = () => setSelectedPaths(new Set());

  const handleConfirm = () => {
    if (!allowMultiple && selectedPaths.size === 0 && selectionType !== "file") {
      // 回传规范路径: 服务器 resolve 后的绝对形态 (选目录时回退)
      onSelect([data?.path ?? path]);
    } else {
      onSelect(Array.from(selectedPaths));
    }
  };

  const handlePathInputSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    // (fork) 弹窗外层是 FormModal 的 <form>, 路径框回车不能冒泡成外层表单提交.
    e.stopPropagation();
    const newPath = pathInputValue.trim();
    if (newPath) {
      // 相对输入以当前浏览目录 (data.path) 为基准; 绝对输入不携带 base (服务端忽略)
      const isRelative = splitCanonicalPath(newPath).root === "";
      navigate(newPath, isRelative && !atComputer ? (data?.path ?? null) : null);
    }
  };

  const handleBreadcrumbClick = (targetPath: string) => navigate(targetPath);

  const handleReset = () => navigate(initialPath);

  // Breadcrumb 由服务端规范路径 (根 + 段) 驱动, 三类前缀互斥, 无平台猜测.
  // load 期间 data 保留上一次响应 (keepPreviousData), 面包屑不闪烁.
  const parts = splitCanonicalPath(atComputer ? "" : (data?.path ?? lastGoodPath ?? ""));
  const rows = parts.root ? [parts.root, ...parts.segments] : [];
  const rowLen = rows.length;

  // Dynamic breadcrumb collapse: always show first 2 + last 2, hide middle segments on overflow
  const MIN_FIRST = 2;
  const MIN_LAST = 2;
  const [collapseCount, setCollapseCount] = useState(0);
  const breadcrumbRef = useRef<HTMLDivElement>(null);
  const prevLenRef = useRef(rowLen);

  // Reset collapse when path changes, then incrementally collapse until nav fits
  useLayoutEffect(() => {
    const len = rowLen;
    if (prevLenRef.current !== len) {
      prevLenRef.current = len;
      setCollapseCount(0);
      return;
    }
    const nav = breadcrumbRef.current;
    const maxCollapse = Math.max(0, len - MIN_FIRST - MIN_LAST);
    if (!nav || maxCollapse === 0) return;
    if (collapseCount >= maxCollapse) return;
    if (nav.scrollWidth > nav.clientWidth) {
      setCollapseCount((c) => c + 1);
    }
  }, [collapseCount, rowLen]);

  const shouldCollapse = collapseCount > 0;

  return (
    <Stack gap="sm" style={{ minWidth: 0 }}>
      {/* Path input */}
      {showPathInput && (
        <Group component="form" gap="xs" wrap="nowrap" onSubmit={handlePathInputSubmit}>
          <HintedActionIcon
            type="button"
            variant="default"
            size="lg"
            label={t("nav.back")}
            disabled={backStack.length === 0}
            onClick={goBack}
          >
            <IconArrowLeft size={16} />
          </HintedActionIcon>
          <HintedActionIcon
            type="button"
            variant="default"
            size="lg"
            label={t("nav.forward")}
            disabled={forwardStack.length === 0}
            onClick={goForward}
          >
            <IconArrowRight size={16} />
          </HintedActionIcon>
          <HintedActionIcon
            type="button"
            variant="default"
            size="lg"
            label={t("nav.up")}
            disabled={upTarget === null}
            onClick={() => upTarget !== null && navigate(upTarget)}
          >
            <IconArrowUp size={16} />
          </HintedActionIcon>
          <TextInput
            value={pathInputValue}
            onChange={(e) => setPathInputValue(e.target.value)}
            placeholder={atComputer ? t("nav.computer") : t("pathPlaceholder")}
            style={{ flex: 1, minWidth: 0 }}
          />
          <Tooltip label={t("toggleHidden")}>
            <Button
              type="button"
              variant={showHidden ? "light" : "outline"}
              size="sm"
              onClick={() => setShowHidden(!showHidden)}
              aria-label={t("toggleHidden")}
            >
              {showHidden ? <IconEye size={16} /> : <IconEyeOff size={16} />}
            </Button>
          </Tooltip>
          <Button type="submit" size="sm">
            {t("go")}
          </Button>
        </Group>
      )}

      {/* Breadcrumbs */}
      <Group ref={breadcrumbRef} gap={2} wrap="nowrap" style={{ overflowX: "auto" }}>
        {/* (fork) 最上一级「此电脑」 */}
        <UnstyledButton
          onClick={() => navigate(COMPUTER)}
          px={4}
          style={{ borderRadius: "var(--mantine-radius-sm)", whiteSpace: "nowrap", flexShrink: 0 }}
        >
          <Group gap={4} wrap="nowrap">
            <IconDeviceDesktop size={14} style={{ opacity: 0.7 }} />
            <Text size="sm" c={atComputer ? undefined : "dimmed"}>
              {t("nav.computer")}
            </Text>
          </Group>
        </UnstyledButton>
        {rows.map((row, index) => {
          // Always show first MIN_FIRST + last MIN_LAST; hide middle segments on overflow
          const len = rowLen;
          const isHiddenSegment =
            shouldCollapse &&
            index >= MIN_FIRST &&
            index < MIN_FIRST + collapseCount &&
            index < len - MIN_LAST;
          if (isHiddenSegment) {
            if (index === MIN_FIRST) {
              return (
                <Group key="ellipsis" gap={2} wrap="nowrap" style={{ flexShrink: 0 }}>
                  <IconChevronRight size={12} style={{ flexShrink: 0, opacity: 0.6 }} />
                  <Text size="sm" c="dimmed" px={4}>
                    ...
                  </Text>
                </Group>
              );
            }
            return null;
          }
          const targetPath = canonicalAncestor(parts, index);
          if (!browsable(targetPath)) {
            // 没放行的上级: 只显示, 不能点.
            return (
              <Group key={targetPath} gap={2} wrap="nowrap" style={{ flexShrink: 0 }}>
                <IconChevronRight size={12} style={{ flexShrink: 0, opacity: 0.6 }} />
                <Tooltip label={t("nav.notAllowedAncestor")}>
                  <Text size="sm" c="dimmed" px={4} style={{ opacity: 0.5, whiteSpace: "nowrap" }}>
                    {row}
                  </Text>
                </Tooltip>
              </Group>
            );
          }
          return (
            <Group key={targetPath} gap={2} wrap="nowrap" style={{ flexShrink: 0 }}>
              <IconChevronRight size={12} style={{ flexShrink: 0, opacity: 0.6 }} />
              <UnstyledButton
                onClick={() => handleBreadcrumbClick(targetPath)}
                px={4}
                style={{ borderRadius: "var(--mantine-radius-sm)", whiteSpace: "nowrap" }}
              >
                <Text size="sm" c="dimmed">
                  {row}
                </Text>
              </UnstyledButton>
            </Group>
          );
        })}
      </Group>

      {/* Truncation warning */}
      {total != null && total > items.length && (
        <Alert color="yellow" variant="light" py={8}>
          {t("tooManyEntries", {
            shown: items.length,
            total,
          })}
        </Alert>
      )}

      <Group align="stretch" gap="sm" wrap="nowrap" h={384}>
        {showRoots && (
          <div
            style={{
              width: 240,
              flexShrink: 0,
              border: "1px solid var(--mantine-color-default-border)",
              borderRadius: "var(--mantine-radius-sm)",
            }}
          >
            <RootsSidebar
              currentPath={data?.path ?? lastGoodPath ?? undefined}
              onNavigate={handleBreadcrumbClick}
            />
          </div>
        )}
        {/* File list area - fixed height to prevent layout shift */}
        <Stack
          h={384}
          style={{
            flex: 1,
            minWidth: 0,
            border: "1px solid var(--mantine-color-default-border)",
            borderRadius: "var(--mantine-radius-sm)",
            position: "relative",
          }}
        >
          {atComputer && (
            <ScrollArea h="100%">
              <Stack gap={0}>
                {rootsQuery.isError && (
                  <QueryError error={rootsQuery.error} onRetry={() => void rootsQuery.refetch()} />
                )}
                {(roots?.drives ?? []).map((d, idx) => (
                  <UnstyledButton
                    key={d.path}
                    onClick={() => navigate(d.path)}
                    disabled={!d.allowed}
                    px="sm"
                    py={6}
                    style={{
                      display: "flex",
                      alignItems: "center",
                      gap: 8,
                      borderTop:
                        idx === 0 ? undefined : "1px solid var(--mantine-color-default-border)",
                      opacity: d.allowed ? 1 : 0.5,
                      cursor: d.allowed ? "pointer" : "not-allowed",
                    }}
                  >
                    {d.kind === "network" ? (
                      <IconServer2 size={16} color="var(--mantine-color-blue-6)" />
                    ) : (
                      <IconDeviceDesktop size={16} color="var(--mantine-color-blue-6)" />
                    )}
                    <Text size="sm" style={{ flex: 1, minWidth: 0, textAlign: "left" }}>
                      {d.label}
                    </Text>
                    {!d.allowed && (
                      <Text size="xs" c="dimmed">
                        {t("roots.notAllowedShort")}
                      </Text>
                    )}
                  </UnstyledButton>
                ))}
              </Stack>
            </ScrollArea>
          )}
          {!atComputer && isLoading && (
            <Group justify="center" align="center" style={{ position: "absolute", inset: 0 }}>
              <Loader size="sm" />
            </Group>
          )}

          {!atComputer && error && (
            <Group
              justify="center"
              align="center"
              p="md"
              style={{ position: "absolute", inset: 0 }}
            >
              <Alert color="red" variant="light">
                <Group gap="sm" wrap="nowrap">
                  <Text size="sm">{extractErrorMessage(error, t("nav.loadFailed"))}</Text>
                  <Button variant="subtle" size="compact-xs" onClick={() => refetch()}>
                    {t("common:actions.retry")}
                  </Button>
                  <Button variant="subtle" size="compact-xs" onClick={handleReset}>
                    {t("common:actions.reset")}
                  </Button>
                </Group>
              </Alert>
            </Group>
          )}

          {!atComputer && !isLoading && !error && (
            <ScrollArea h="100%">
              <Stack gap={0}>
                {items.length === 0 ? (
                  <Group justify="center" py="xl">
                    <Text size="sm" c="dimmed">
                      {t("empty")}
                    </Text>
                  </Group>
                ) : (
                  items.map((item, idx) => {
                    const isSelected = selectedPaths.has(item.path);
                    const selectable = isItemSelectable(item);
                    const disabled = !selectable && item.type !== "directory";
                    return (
                      <UnstyledButton
                        key={item.path}
                        onClick={() => handleItemClick(item)}
                        disabled={disabled}
                        px="sm"
                        py={6}
                        style={{
                          display: "flex",
                          alignItems: "center",
                          gap: 8,
                          borderTop:
                            idx === 0 ? undefined : "1px solid var(--mantine-color-default-border)",
                          backgroundColor: isSelected
                            ? "var(--mantine-color-blue-light)"
                            : undefined,
                          opacity: disabled ? 0.5 : 1,
                          cursor: disabled ? "not-allowed" : "pointer",
                        }}
                      >
                        {allowMultiple && selectable && (
                          <Checkbox
                            checked={isSelected}
                            onChange={() => handleToggleSelection(item.path)}
                            onClick={(e) => e.stopPropagation()}
                          />
                        )}
                        {item.type === "directory" ? (
                          <IconFolder
                            size={16}
                            color="var(--mantine-color-blue-6)"
                            style={{ flexShrink: 0 }}
                          />
                        ) : (
                          <IconFile
                            size={16}
                            color="var(--mantine-color-dimmed)"
                            style={{ flexShrink: 0 }}
                          />
                        )}
                        <Text
                          size="sm"
                          style={{
                            flex: 1,
                            minWidth: 0,
                            overflow: "hidden",
                            textOverflow: "ellipsis",
                            whiteSpace: "nowrap",
                            textAlign: "left",
                          }}
                        >
                          {item.name}
                        </Text>
                        {item.type === "directory" && (
                          <IconChevronRight
                            size={14}
                            color="var(--mantine-color-dimmed)"
                            style={{ flexShrink: 0 }}
                          />
                        )}
                      </UnstyledButton>
                    );
                  })
                )}
              </Stack>
            </ScrollArea>
          )}
        </Stack>
      </Group>

      {/* (fork) 所选路径预览: 选目录时未勾选就是当前所在目录. */}
      <Text size="sm" c="dimmed" style={{ wordBreak: "break-all" }}>
        {t("selectedPreview")}{" "}
        <Text span size="sm" c="var(--mantine-color-text)">
          {selectedPaths.size > 0
            ? Array.from(selectedPaths).join("；")
            : selectionType === "file" || atComputer
              ? "—"
              : (data?.path ?? lastGoodPath ?? "—")}
        </Text>
      </Text>

      {/* Actions */}
      <Group justify="space-between">
        <Group gap={6}>
          {allowMultiple && (
            <>
              <Button
                variant="outline"
                size="compact-xs"
                onClick={handleSelectAll}
                disabled={
                  isLoading ||
                  !!error ||
                  items.filter(isItemSelectable).every((i) => selectedPaths.has(i.path))
                }
              >
                {t("selectAll")}
              </Button>
              <Button
                variant="outline"
                size="compact-xs"
                onClick={handleClearAll}
                disabled={selectedPaths.size === 0}
              >
                {t("common:actions.clear")}
              </Button>
            </>
          )}
        </Group>
        <Button
          size="sm"
          onClick={handleConfirm}
          disabled={
            (selectedPaths.size === 0 && (isLoading || !!error || atComputer)) ||
            (selectedPaths.size === 0 && (allowMultiple || selectionType === "file"))
          }
        >
          {!allowMultiple && selectedPaths.size === 0 && selectionType !== "file"
            ? t("selectDir")
            : `${t("common:actions.confirm")}${selectedPaths.size > 1 ? ` (${selectedPaths.size})` : ""}`}
        </Button>
      </Group>
    </Stack>
  );
}
