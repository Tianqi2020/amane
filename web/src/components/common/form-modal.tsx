import { Alert, Button, Group, Modal, Stack, useMantineTheme } from "@mantine/core";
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
  /** 提交错误, 显示在页脚上方. */
  error?: ReactNode;
  /** 页脚吸底 (默认 true), 长表单首屏即可见保存. */
  stickyFooter?: boolean;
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
  error,
  stickyFooter = true,
  children,
}: FormModalProps) {
  const { t } = useTranslation("common");
  const theme = useMantineTheme();
  const fullScreen = useMediaQuery(`(max-width: ${theme.breakpoints.md})`, false, {
    getInitialValueInEffect: false,
  });

  const handleSubmit = (e: FormEvent) => {
    e.preventDefault();
    if (!submitting && !submitDisabled) onSubmit?.();
  };

  return (
    <Modal
      opened={opened}
      onClose={onClose}
      title={title}
      size={size === "form" ? "min(64rem, 94vw)" : "lg"}
      fullScreen={fullScreen}
      closeOnClickOutside={!submitting}
      closeOnEscape={!submitting}
      closeButtonProps={{ disabled: submitting }}
    >
      <form onSubmit={handleSubmit}>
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
            <Group justify="flex-end" gap="xs" wrap="nowrap">
              <Button variant="default" onClick={onClose} disabled={submitting}>
                {cancelLabel ?? t("actions.cancel")}
              </Button>
              {onSubmit && (
                <Button type="submit" loading={submitting} disabled={submitDisabled}>
                  {submitLabel ?? t("actions.save")}
                </Button>
              )}
            </Group>
          </Stack>
        </Stack>
      </form>
    </Modal>
  );
}
