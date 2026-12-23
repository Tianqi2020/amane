import {
  Alert,
  Button,
  Group,
  type MantineColor,
  Modal,
  Stack,
  useMantineTheme,
} from "@mantine/core";
import { useMediaQuery } from "@mantine/hooks";
import type { FormEvent, ReactNode } from "react";
import { useTranslation } from "react-i18next";

export interface FormModalProps {
  opened: boolean;
  onClose: () => void;
  title: ReactNode;
  /** `form`: min(64rem, 94vw); `simple`: lg. */
  size?: "form" | "simple";
  /** 点保存 / 回车提交. 不传则只有关闭, 不渲染保存按钮. */
  onSubmit?: () => void;
  /** 保存中: 保存按钮 loading, 取消与关闭禁用. */
  submitting?: boolean;
  submitDisabled?: boolean;
  submitLabel?: ReactNode;
  cancelLabel?: ReactNode;
  /** 保存按钮颜色: 危险确认传 red, 需注意的确认传 yellow; 默认主题色. */
  submitColor?: MantineColor;
  /** 关闭动画结束后回调 (用来复位弹窗内的临时状态, 如确认勾选). */
  onExitTransitionEnd?: () => void;
  /** 提交错误, 显示在页脚上方. */
  error?: ReactNode;
  /** 页脚吸底 (默认 true), 长表单首屏即可见保存. */
  stickyFooter?: boolean;
  /** 页脚左侧的次要动作 (如「存为模板」), 取消 / 保存仍在右侧. */
  footerStart?: ReactNode;
  /**
   * 表单本身在 children 里 (如 SchemaForm 自带 `<form id>`): 不再套 `<form>`, 保存按钮用 `form` 属性提交它.
   * 此时 `onSubmit` 只用来决定是否渲染保存按钮, 不会被调用.
   */
  externalFormId?: string;
  /** 从确认框 (`lib/confirm`) 里打开时传比它高的层级; 不传为弹窗默认层级. */
  zIndex?: number;
  children: ReactNode;
}

/**
 * 表单弹窗 (fork): 两档尺寸, 页脚右对齐「取消 default / 保存 filled」, md 以下全屏.
 * 确认框仍用 `lib/confirm`. 组件自带 `<form>`, children 里不要再套 `<form>` (嵌套表单无效).
 */
export function FormModal({
  opened,
  onClose,
  title,
  size = "form",
  onSubmit,
  submitting = false,
  submitDisabled = false,
  submitLabel,
  cancelLabel,
  submitColor,
  onExitTransitionEnd,
  error,
  stickyFooter = true,
  footerStart,
  externalFormId,
  zIndex,
  children,
}: FormModalProps) {
  const { t } = useTranslation("common");
  const theme = useMantineTheme();
  const fullScreen = useMediaQuery(`(max-width: ${theme.breakpoints.md})`, false, {
    getInitialValueInEffect: false,
  });

  const handleSubmit = (e: FormEvent) => {
    e.preventDefault();
    // 弹窗内嵌的子表单 (如路径选择器的路径框) 的 submit 会经 React 树冒泡到这里, 只认自己的提交.
    if (e.target !== e.currentTarget) return;
    // 弹窗经 Portal 挂在父组件的 React 树里 (如设置表单内的 Cookie 导入): 不让提交冒泡成外层表单的保存.
    e.stopPropagation();
    if (!submitting && !submitDisabled) onSubmit?.();
  };

  return (
    <Modal
      opened={opened}
      onClose={onClose}
      title={title}
      centered
      size={size === "form" ? "min(64rem, 94vw)" : "lg"}
      fullScreen={fullScreen}
      onExitTransitionEnd={onExitTransitionEnd}
      closeOnClickOutside={!submitting}
      closeOnEscape={!submitting}
      closeButtonProps={{ disabled: submitting }}
      zIndex={zIndex}
    >
      <Wrapper onSubmit={handleSubmit} external={externalFormId != null}>
        <Stack gap="md">
          {children}
          <Stack
            gap="xs"
            pt="sm"
            pb={stickyFooter ? "sm" : 0}
            style={
              stickyFooter
                ? {
                    position: "sticky",
                    bottom: 0,
                    zIndex: 1,
                    background: "var(--mantine-color-body)",
                    borderTop: "1px solid var(--mantine-color-default-border)",
                  }
                : undefined
            }
          >
            {error && (
              <Alert color="red" variant="light">
                {error}
              </Alert>
            )}
            <Group justify={footerStart ? "space-between" : "flex-end"} gap="xs" wrap="wrap">
              {footerStart}
              <Group gap="xs" wrap="nowrap">
                <Button variant="default" onClick={onClose} disabled={submitting}>
                  {cancelLabel ?? t("actions.cancel")}
                </Button>
                {onSubmit && (
                  <Button
                    type="submit"
                    form={externalFormId}
                    color={submitColor}
                    loading={submitting}
                    disabled={submitDisabled}
                  >
                    {submitLabel ?? t("actions.save")}
                  </Button>
                )}
              </Group>
            </Group>
          </Stack>
        </Stack>
      </Wrapper>
    </Modal>
  );
}

/** 默认套 `<form>`; 外部已有表单时只渲染一个无样式容器, 避免嵌套 `<form>`. */
function Wrapper({
  external,
  onSubmit,
  children,
}: {
  external: boolean;
  onSubmit: (e: FormEvent) => void;
  children: ReactNode;
}) {
  return external ? <div>{children}</div> : <form onSubmit={onSubmit}>{children}</form>;
}
