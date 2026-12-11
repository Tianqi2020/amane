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

function isValidationArray(v: unknown): v is ValidationError[] {
  return (
    Array.isArray(v) &&
    v.every((item) => isRecord(item) && typeof item.msg === "string" && Array.isArray(item.loc))
  );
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
