import { useTranslation } from "react-i18next";

/** 有说明文字的失败原因; 带状态码的 (``site_error_-1`` / ``http_500``) 按前缀认. */
const KNOWN_ERRORS = [
  "already",
  "cancel_too_late",
  "local_changed",
  "no_request",
  "not_found",
  "no_ajax_id",
  "number_mismatch",
  "page_unrecognized",
  "parse_error",
] as const;

/** 决定历史里的失败原因: 认得的给说明, 认不得的原样带出代码. */
export function useDecisionErrorText() {
  const { t } = useTranslation("settings");
  return (error: string) => {
    const known = KNOWN_ERRORS.find((name) => name === error);
    if (known) return t(`javlibrarySync.history.error.${known}`);
    if (error.startsWith("site_error_")) {
      return t("javlibrarySync.history.error.site_error", { code: error.slice(11) });
    }
    if (error.startsWith("http_")) {
      return t("javlibrarySync.history.error.http", { code: error.slice(5) });
    }
    return t("javlibrarySync.history.error.other", { code: error });
  };
}
