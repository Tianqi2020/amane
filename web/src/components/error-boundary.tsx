import { Alert, Button, Code, Group, Stack, Text } from "@mantine/core";
import { IconAlertTriangle, IconRefresh, IconServer } from "@tabler/icons-react";
import { Component, type ErrorInfo, type ReactNode } from "react";
import { useTranslation } from "react-i18next";

import { shellEnvironment, shellSwitchServer } from "@/lib/shell";

interface ErrorBoundaryProps {
  children: ReactNode;
  /** (fork) 应用最外层: 整页重新载入, 而不是原地重试. */
  reload?: boolean;
}

interface ErrorBoundaryState {
  error: Error | null;
}

interface ErrorFallbackProps {
  message: string;
  onRetry: () => void;
  /** (fork) 应用最外层的兜底: 「出错了」+「重新载入」. */
  reload?: boolean;
}

/** 兜底界面: 走 i18n, 语言切换后随之更新. 单个页面的错误也用它 (`route-error.tsx`, fork). */
export function ErrorFallback({ message, onRetry, reload }: ErrorFallbackProps) {
  const { t } = useTranslation("common");
  return (
    <Alert
      color="red"
      variant="light"
      icon={<IconAlertTriangle size={20} />}
      title={reload ? t("errorBoundary.crashed") : t("errorBoundary.title")}
      m="xl"
      radius="md"
    >
      <Stack gap="sm">
        {!reload && <Text size="sm">{t("errorBoundary.description")}</Text>}
        <Code block>{message}</Code>
        <Group gap="xs">
          <Button
            size="xs"
            variant="light"
            leftSection={<IconRefresh size={14} />}
            onClick={onRetry}
          >
            {reload ? t("errorBoundary.reload") : t("errorBoundary.retry")}
          </Button>
          {/* 壳内渲染失败时页面入口点不到, 这里是唯一的补救操作. */}
          {shellEnvironment() ? (
            <Button
              size="xs"
              variant="light"
              color="gray"
              leftSection={<IconServer size={14} />}
              onClick={() => shellSwitchServer()}
            >
              {t("errorBoundary.switchServer")}
            </Button>
          ) : null}
        </Group>
      </Stack>
    </Alert>
  );
}

/** 捕获子树异常, 展示可重试提示而非白屏. */
export class ErrorBoundary extends Component<ErrorBoundaryProps, ErrorBoundaryState> {
  state: ErrorBoundaryState = { error: null };

  static getDerivedStateFromError(error: Error): ErrorBoundaryState {
    return { error };
  }

  override componentDidCatch(error: Error, info: ErrorInfo): void {
    console.error("Unhandled render error", error, info.componentStack);
  }

  private readonly reset = () => this.setState({ error: null });

  override render(): ReactNode {
    const { error } = this.state;
    if (!error) return this.props.children;

    if (this.props.reload) {
      return (
        <ErrorFallback reload message={error.message} onRetry={() => window.location.reload()} />
      );
    }
    return <ErrorFallback message={error.message} onRetry={this.reset} />;
  }
}
