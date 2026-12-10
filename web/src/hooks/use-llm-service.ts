import { useQuery } from "@tanstack/react-query";
import { getLlmServiceStatusOptions } from "@/client/@tanstack/react-query.gen";
import { useConfig } from "@/hooks/use-config";

/** 状态接口的常规轮询间隔; 服务不在时不加快, 免得后台一直刷. */
export const LLM_SERVICE_POLL_MS = 30_000;

/**
 * 本机翻译服务的状态 (顶栏提示与设置页卡片共用同一份查询).
 * 只在设置里打开了「本机翻译服务」管理时才请求; 页面在后台时 react-query 默认不轮询.
 * `pollMs` 给设置页卡片用 (正在看着, 刷得勤一点); 全局提示用默认的 30 秒.
 */
export function useLlmServiceStatus(pollMs: number = LLM_SERVICE_POLL_MS) {
  const { data: config } = useConfig();
  const managed = config?.llm?.local_service?.enabled === true;
  return useQuery({
    ...getLlmServiceStatusOptions(),
    enabled: managed,
    refetchInterval: pollMs,
  });
}
