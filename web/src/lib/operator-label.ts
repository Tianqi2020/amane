// (fork) 记录里的操作者 (后端 `amane.operator_context` 的取值) 在界面上的叫法.
import type { TFunction } from "i18next";

export function operatorLabel(t: TFunction<"undo">, operator: string): string {
  if (operator === "ui") return t("operator.ui");
  if (operator === "api") return t("operator.api");
  if (operator === "api:browser-automation") return t("operator.automation");
  if (operator === "api:agent") return t("operator.agent");
  if (operator.startsWith("api:")) return t("operator.apiNamed", { name: operator.slice(4) });
  if (operator === "user") return t("operator.legacy");
  if (operator === "unknown") return t("operator.unknown");
  return t("bySystem");
}
