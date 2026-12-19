import type { TFunction } from "i18next";

export type BirthdayPrecision = "day" | "month" | "year";

/** 生日的精度: 完整日期 / 只有年月 / 只有年份 (占位日期降精度后的值, 不显示假日期); 读不出返回 null. */
export function birthdayPrecision(birthday: string | null | undefined): BirthdayPrecision | null {
  const text = birthday?.trim();
  if (!text) return null;
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(text);
  if (m) {
    if (m[2] === "00") return m[3] === "00" ? "year" : null;
    return m[3] === "00" ? "month" : "day";
  }
  if (/^\d{4}-\d{2}$/.test(text)) return "month";
  if (/^\d{4}$/.test(text)) return "year";
  return null;
}

/**
 * 从生日字符串估算年龄 (周岁); 无法解析返回 null. `asOf` 为计算基准日 (默认今天).
 * 只有年份 / 年月时按已知区间里最早的一天算 (与后端 18 岁规则同一口径, 是「最大可能年龄」), 界面要标「约」.
 */
export function ageFromBirthday(
  birthday: string | null | undefined,
  asOf: Date = new Date(),
): number | null {
  if (!birthday) return null;
  const trimmed = birthday.trim();
  if (!trimmed) return null;
  const match = /^(\d{4})(?:[-/.](\d{1,2})(?:[-/.](\d{1,2}))?)?/.exec(trimmed);
  if (!match) return null;
  const year = Number(match[1]);
  // 00 = 不知道: 按已知区间里最早的一天算 (月份不知道时日也不知道)
  const knownMonth = match[2] ? Number(match[2]) : 0;
  const month = knownMonth || 1;
  const day = knownMonth && match[3] ? Number(match[3]) || 1 : 1;
  if (!Number.isFinite(year) || year < 1900 || year > asOf.getFullYear() + 1) return null;
  if (month < 1 || month > 12 || day < 1 || day > 31) return null;

  let age = asOf.getFullYear() - year;
  const hadBirthday =
    asOf.getMonth() + 1 > month || (asOf.getMonth() + 1 === month && asOf.getDate() >= day);
  if (!hadBirthday) age -= 1;
  return age >= 0 && age < 150 ? age : null;
}

export function parseDateLike(value: string | null | undefined): Date | null {
  if (!value) return null;
  const trimmed = value.trim();
  if (!trimmed) return null;
  const match = /^(\d{4})(?:[-/.](\d{1,2})(?:[-/.](\d{1,2}))?)?/.exec(trimmed);
  if (!match) return null;
  const year = Number(match[1]);
  const month = match[2] ? Number(match[2]) : 1;
  const day = match[3] ? Number(match[3]) : 1;
  if (!Number.isFinite(year) || month < 1 || month > 12 || day < 1 || day > 31) return null;
  const d = new Date(year, month - 1, day);
  return Number.isNaN(d.getTime()) ? null : d;
}

export function ageAtRelease(
  birthday: string | null | undefined,
  release: string | null | undefined,
): number | null {
  const asOf = parseDateLike(release);
  if (!asOf) return null;
  // 只有年份 / 年月时, 出演时的年龄差一岁以内算不准, 不显示
  if (birthdayPrecision(birthday) !== "day") return null;
  return ageFromBirthday(birthday, asOf);
}

type BirthdayT = TFunction<"metadata">;

/**
 * 生日展示: 完整日期 `1991-01-01(34岁)`; 只有年月 `1991 年 1 月(约 34 岁)` (英文 `1991/1 (about 34)`);
 * 只有年份 `1991 年(约 34 岁)` (英文 `1991 (about 34)`); 不显示 `-00` 的假月日.
 * 列表卡片、表格、详情页共用. `translate` 是 metadata 命名空间的 `t`.
 */
export function birthdayLabel(
  birthday: string | null | undefined,
  translate: BirthdayT,
  asOf: Date = new Date(),
): string | null {
  const text = birthday?.trim();
  if (!text) return null;
  const precision = birthdayPrecision(text);
  const age = ageFromBirthday(text, asOf);
  // 项目里用 00 表示「不知道」(1993-00-00 只知道年份, 1993-11-00 只知道年月): 显示成「年」/「年 月」, 年龄只能是「约」
  if (precision === "year" || precision === "month") {
    const year = text.slice(0, 4);
    const month = text.slice(5, 7);
    const date =
      precision === "year"
        ? translate("actors.birthdayYearOnly", { year })
        : translate("actors.birthdayYearMonth", { year, month, monthNumber: Number(month) });
    return age != null ? translate("actors.birthdayApproxAge", { date, age }) : date;
  }
  return age != null ? translate("actors.birthdayWithAge", { date: text, age }) : text;
}

/** 生日展示: `1991-01-01(34岁)`; 无年龄或无法算年龄则原样. */
export function formatBirthdayWithAge(
  birthday: string | null | undefined,
  ageSuffix: (age: number) => string,
  asOf: Date = new Date(),
): string | null {
  if (!birthday?.trim()) return null;
  const age = ageFromBirthday(birthday, asOf);
  if (age == null) return birthday.trim();
  return `${birthday.trim()}${ageSuffix(age)}`;
}
