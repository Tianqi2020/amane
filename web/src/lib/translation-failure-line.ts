// (fork) 翻译类任务 (演员简介翻译、名称中文版) 的失败明细是「名字: 原因代号」; 代号换成界面语言的说明.
// 代号来自后端 `TranslationFailureKind` 与 `localized_names/generate.py::check_machine_output`; 不认识的原样显示.
import { TRANSLATION_FAILURE_KINDS } from "@/lib/exhaustive-maps";

type Translate = (key: string) => string;

const NAME_CHECK_REASONS = ["empty", "unchanged", "kana_left", "too_long", "refusal"] as const;

export function translationFailureLine(t: Translate, line: string): string {
  const at = line.lastIndexOf(": ");
  if (at < 0) return line;
  const name = line.slice(0, at);
  const code = line.slice(at + 2);
  const kind = TRANSLATION_FAILURE_KINDS.find((item) => item === code);
  if (kind) return `${name}: ${t(`metadata:browse.overviewTranslation.failureKind.${kind}`)}`;
  const reason = NAME_CHECK_REASONS.find((item) => item === code);
  if (reason) return `${name}: ${t(`tasks:result.translationFailureReason.${reason}`)}`;
  return line;
}
