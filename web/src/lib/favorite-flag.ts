// (fork) 片库与演员页的收藏按钮在地址里的取值.
import { z } from "zod";

/** `favorite=true` (路由按 JSON 解析成布尔); 也认字符串 "true", 其余一律当没按. */
export const favoriteFlagSchema = z
  .preprocess((value) => (value === "true" ? true : value), z.literal(true))
  .optional()
  .catch(undefined);
