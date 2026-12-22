/**
 * (fork) 模型设置里「总是用最新型号」的写法 `claude-<档>-latest`.
 * 选项与后端 `src/amane/utils/claude_models.py::CLAUDE_LINES` 一致.
 */
export const LATEST_CLAUDE_MODELS = [
  { value: "claude-opus-latest", line: "Opus" },
  { value: "claude-sonnet-latest", line: "Sonnet" },
  { value: "claude-haiku-latest", line: "Haiku" },
  { value: "claude-fable-latest", line: "Fable" },
] as const;

/** 这个模型名写的是哪一档的最新型号; 不是这种写法返回 undefined. */
export function latestClaudeLine(model: string): string | undefined {
  const name = model.trim().toLowerCase();
  return LATEST_CLAUDE_MODELS.find((m) => m.value === name)?.line;
}

/** 谁来把「最新」换成具体型号: 本机 Claude Code、Anthropic 接口; 其它接口不认识这种写法. */
export type LatestResolver = "claude_code" | "anthropic" | null;

/** `provider` / `api_type` 是同一段设置里的两项; 没有 `provider` 的段 (翻译、智能体) 只看接口类型. */
export function latestResolver(provider: unknown, apiType: unknown): LatestResolver {
  if (provider === "claude_cli") return "claude_code";
  return apiType === "anthropic" ? "anthropic" : null;
}
