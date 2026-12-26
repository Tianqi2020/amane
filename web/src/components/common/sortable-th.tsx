import {
  Box,
  Group,
  Table,
  Text,
  Tooltip,
  UnstyledButton,
  type MantineBreakpoint,
} from "@mantine/core";
import { IconChevronDown, IconChevronUp, IconSelector } from "@tabler/icons-react";
import type { MouseEvent as ReactMouseEvent, ReactNode } from "react";

interface ResizeHandleProps {
  onMouseDown: (event: ReactMouseEvent) => void;
  onDoubleClick: () => void;
}

interface SortableThProps<T extends string> {
  label: string;
  field: T;
  sortBy: T | undefined;
  order: "asc" | "desc" | undefined;
  onSort: (field: T) => void;
  w?: number | string;
  /** (fork) 列的最小宽度. */
  miw?: number | string;
  /** (fork) 数值列右对齐, 与单元格一致. */
  ta?: "left" | "right";
  /** 列宽拖拽柄; 传入后 th 相对定位并渲染右侧把手. */
  resizeHandle?: ResizeHandleProps;
  /** 该断点以下隐藏本列; 同一列的 `Table.Td` 必须传入同一断点, 任一处缺失即列错位. */
  visibleFrom?: MantineBreakpoint;
}

function ColumnResizeHandle({ onMouseDown, onDoubleClick }: ResizeHandleProps) {
  return (
    <Box
      component="span"
      onMouseDown={onMouseDown}
      onDoubleClick={onDoubleClick}
      style={{
        position: "absolute",
        top: 0,
        right: 0,
        bottom: 0,
        width: 6,
        cursor: "col-resize",
        touchAction: "none",
        userSelect: "none",
        zIndex: 1,
      }}
    />
  );
}

/** 可点击排序的表头; 当前列加粗并显示升降序指示. 可选右侧拖拽调宽. */
export function SortableTh<T extends string>({
  label,
  field,
  sortBy,
  order,
  onSort,
  w,
  miw,
  ta,
  resizeHandle,
  visibleFrom,
}: SortableThProps<T>) {
  const active = sortBy === field;
  const Icon = !active ? IconSelector : order === "asc" ? IconChevronUp : IconChevronDown;

  return (
    <Table.Th
      w={w}
      miw={miw}
      ta={ta}
      visibleFrom={visibleFrom}
      pos={resizeHandle ? "relative" : undefined}
      style={{ overflow: "hidden" }}
      aria-sort={!active ? undefined : order === "asc" ? "ascending" : "descending"}
    >
      <UnstyledButton onClick={() => onSort(field)} style={{ display: "block", width: "100%" }}>
        <Group
          gap={4}
          wrap="nowrap"
          justify={ta === "right" ? "flex-end" : undefined}
          style={{ minWidth: 0 }}
        >
          {/* (fork) 窄列 (如三围) 的标题会被截断, 悬浮显示完整名称. */}
          <Tooltip label={label} openDelay={300}>
            <Text span size="sm" fw={active ? 700 : 500} truncate>
              {label}
            </Text>
          </Tooltip>
          <Icon size={14} stroke={1.5} style={{ flexShrink: 0 }} />
        </Group>
      </UnstyledButton>
      {resizeHandle && <ColumnResizeHandle {...resizeHandle} />}
    </Table.Th>
  );
}

interface StaticThProps {
  children: ReactNode;
  w?: number | string;
  ta?: "left" | "right" | "center";
  resizeHandle?: ResizeHandleProps;
  /** 该断点以下隐藏本列; 同一列的 `Table.Td` 必须传入同一断点, 任一处缺失即列错位. */
  visibleFrom?: MantineBreakpoint;
}

/** 不可排序表头, 可选列宽拖拽. */
export function ResizableTh({ children, w, ta, resizeHandle, visibleFrom }: StaticThProps) {
  return (
    <Table.Th
      w={w}
      ta={ta}
      visibleFrom={visibleFrom}
      pos={resizeHandle ? "relative" : undefined}
      style={{ overflow: "hidden" }}
    >
      {children}
      {resizeHandle && <ColumnResizeHandle {...resizeHandle} />}
    </Table.Th>
  );
}
