import { Button, Menu, Text, type ButtonProps } from "@mantine/core";
import { IconChevronDown } from "@tabler/icons-react";
import { Fragment, type ReactNode } from "react";

/** 分体按钮下拉里的一项: 标题 + 一行说明. */
export interface SplitButtonItem {
  key: string;
  label: string;
  description?: string;
  onClick: () => void;
  /** 分组标题: 该项是组里第一项 (前一项的分组不同) 时, 前面先画分隔线和标题. */
  group?: string;
}

interface SplitButtonProps extends Pick<ButtonProps, "size" | "variant" | "leftSection" | "color"> {
  /** 主按钮文字; 点主按钮执行默认动作. */
  label: ReactNode;
  onClick: () => void;
  loading?: boolean;
  /** 下拉里的其它变体动作 (例: 强制刮削). */
  items: SplitButtonItem[];
  /** 下拉小按钮的无障碍名称. */
  menuLabel: string;
}

/**
 * (fork) 分体按钮: 左边默认动作, 右边小箭头展开同类的变体动作.
 * 影片、演员详情页头的「刮削 / 强制刮削」共用, 避免按钮和菜单里各摆一个同名项.
 */
export function SplitButton({
  label,
  onClick,
  loading,
  items,
  menuLabel,
  size = "sm",
  variant = "default",
  leftSection,
  color,
}: SplitButtonProps) {
  return (
    <Button.Group>
      <Button
        size={size}
        variant={variant}
        color={color}
        leftSection={leftSection}
        loading={loading}
        onClick={onClick}
      >
        {label}
      </Button>
      <Menu shadow="md" position="bottom-end">
        <Menu.Target>
          <Button
            size={size}
            variant={variant}
            color={color}
            px={6}
            disabled={loading}
            aria-label={menuLabel}
          >
            <IconChevronDown size={16} />
          </Button>
        </Menu.Target>
        <Menu.Dropdown>
          {items.map((it, index) => (
            <Fragment key={it.key}>
              {it.group !== undefined && it.group !== items[index - 1]?.group ? (
                <>
                  {index > 0 ? <Menu.Divider /> : null}
                  <Menu.Label>{it.group}</Menu.Label>
                </>
              ) : null}
              <Menu.Item onClick={it.onClick}>
                <Text size="sm">{it.label}</Text>
                {it.description ? (
                  <Text size="xs" c="dimmed">
                    {it.description}
                  </Text>
                ) : null}
              </Menu.Item>
            </Fragment>
          ))}
        </Menu.Dropdown>
      </Menu>
    </Button.Group>
  );
}
