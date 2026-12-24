/** (fork) 一个站有哪些登录信息与密钥字段. 与表单组件分开: 顶栏搜索的索引也用它, 不该连带加载整套表单. */
import { isHidden, isVisibleForKey, type ObjectJSONSchema } from "@/components/schema-form/schema";

export const SITE_CONFIG_PATH = "scraping.site_config";

const CREDENTIAL_FIELDS = [
  "api_token",
  "api_user",
  "login_username",
  "login_password",
  "cookie",
  "base_url",
] as const;

/** 这个站用得上的凭据字段, 按显示顺序. 用密钥访问的站不列 Cookie, 要填去「站点」页. */
export function siteCredentialKeys(entry: ObjectJSONSchema, site: string): string[] {
  const usable = CREDENTIAL_FIELDS.filter((key) => {
    const field = entry.properties?.[key];
    return (
      field !== undefined &&
      typeof field !== "boolean" &&
      !isHidden(field) &&
      isVisibleForKey(field, site)
    );
  });
  return usable.includes("api_token") ? usable.filter((key) => key !== "cookie") : usable;
}
