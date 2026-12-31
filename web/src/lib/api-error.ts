import { isRecord } from "@/lib/utils";

/**
 * Pydantic 校验错误信息
 */
interface ValidationError {
  loc: Array<string | number>;
  msg: string;
  type: string;
}

/** 设置保存失败 (422) 时后端按字段整理好的中文说明. */
export interface FieldError {
  /** 点号路径, 如 `llm.local_service.command`; 整个模型的错误为空串. */
  field_path: string;
  message: string;
}

function isFieldErrorArray(v: unknown): v is FieldError[] {
  return (
    Array.isArray(v) &&
    v.length > 0 &&
    v.every(
      (item) =>
        isRecord(item) && typeof item.field_path === "string" && typeof item.message === "string",
    )
  );
}

/** 取出后端按字段整理的错误; 不是这种形状返回空数组. */
export function extractFieldErrors(error: unknown): FieldError[] {
  if (isRecord(error) && isFieldErrorArray(error.detail)) return error.detail;
  return [];
}

/**
 * (fork) 保存会清空已保存的凭据或站点出口时后端回的 409 (`config/clear_guard.py`): 要用户确认的路径; 不是这种错误返回空数组.
 */
export function extractClearConfirm(error: unknown): string[] {
  if (!isRecord(error) || !isRecord(error.detail)) return [];
  const { code, paths } = error.detail;
  if (code !== "confirm_clear" || !Array.isArray(paths)) return [];
  return paths.filter((path): path is string => typeof path === "string");
}

function isValidationArray(v: unknown): v is ValidationError[] {
  return (
    Array.isArray(v) &&
    v.every((item) => isRecord(item) && typeof item.msg === "string" && Array.isArray(item.loc))
  );
}

/** (fork) `detail.code` (如账号停用的 409 没有中文说明, 只有代号); 不是这种错误返回 undefined. */
export function extractErrorCode(error: unknown): string | undefined {
  if (!isRecord(error) || !isRecord(error.detail)) return undefined;
  const { code } = error.detail;
  return typeof code === "string" ? code : undefined;
}

/**
 * 从抛出的错误提取人类可读消息.
 * @param fallback 无法解析时的默认文案.
 */
export function extractErrorMessage(error: unknown, fallback: string): string {
  if (typeof error === "string" && error.trim()) return error;

  if (isRecord(error)) {
    const detail = error.detail;
    if (typeof detail === "string" && detail.trim()) return detail;
    // (fork) 带 code 的结构化错误 (如 409 confirm_clear) 自带中文说明
    if (isRecord(detail) && typeof detail.message === "string" && detail.message.trim()) {
      return detail.message;
    }
    if (isFieldErrorArray(detail)) {
      return detail.map((item) => item.message).join("; ");
    }
    if (isValidationArray(detail)) {
      return detail
        .map((item) => {
          const field = item.loc.filter((p) => p !== "body").join(".");
          return field ? `${field}: ${item.msg}` : item.msg;
        })
        .join("; ");
    }
    if (typeof error.message === "string" && error.message.trim()) return error.message;
  }

  return fallback;
}
