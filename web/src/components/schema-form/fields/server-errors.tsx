import { createContext } from "react";

/** 服务端校验失败时逐字段的说明 (字段名 → 消息), 只用来显示, 不参与表单校验; 由 SchemaForm 提供. */
export const ServerErrorsContext = createContext<Record<string, string>>({});

/** 当前字段自己的服务端错误, 由 FieldRouter 提供, FieldChrome 在控件下方红字展示. 嵌套字段各自重置. */
export const FieldServerErrorContext = createContext<string | undefined>(undefined);
