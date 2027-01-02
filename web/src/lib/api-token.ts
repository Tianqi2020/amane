/** API 会话管理 (信任模型见 docs/dev/config.md).

 * 鉴权经 HttpOnly `amane_token` cookie (SameSite=Lax, Path=/api): 登录门
 * 首次用输入框里的 token 以 Bearer 校验, 中间件在响应里下发 cookie, 之后
 * 所有请求 (hey-api / SSE / WS / `<img>` 子资源) 自动携带. token 不写入
 * localStorage, 不出现在任何 URL.
 */

import {
  getUiToken,
  refreshUiToken,
  UI_PAIRING_REQUIRED_EVENT,
  UI_STATE_HEADER,
  UI_TOKEN_HEADER,
} from "@/lib/ui-session";

/** 任何 API 请求 401 时触发; Root 监听后切换回登录门. */
export const AUTH_EXPIRED_EVENT = "amane:auth-expired";

/** (fork) 自动化浏览器 (`navigator.webdriver`) 发的请求带 `X-Amane-Automated`, 后端记成脚本操作.
 * 只在原来生效的那份 headers 上加一项, 不重建请求 (理由见 `apiFetch`).
 */
function markAutomated(
  input: Parameters<typeof fetch>[0],
  init?: RequestInit,
): RequestInit | undefined {
  if (!navigator.webdriver) return init;
  return withHeader(input, init, "X-Amane-Automated", "1");
}

function withHeader(
  input: Parameters<typeof fetch>[0],
  init: RequestInit | undefined,
  name: string,
  value: string,
): RequestInit | undefined {
  if (input instanceof Request && init?.headers == null) {
    input.headers.set(name, value);
    return init;
  }
  const headers = new Headers(init?.headers);
  headers.set(name, value);
  return { ...init, headers };
}

/** (fork) 写请求带上界面令牌; 因凭据被拒时重取令牌再发一次, 还不行就请用户配对. */
async function sendWithUiToken(
  input: Parameters<typeof fetch>[0],
  init?: RequestInit,
): Promise<Response> {
  const method = (init?.method ?? (input instanceof Request ? input.method : "GET")).toUpperCase();
  if (method === "GET" || method === "HEAD") return fetch(input, init);
  // 请求体只能读一次, 重发还要用: 先读成字节, 每次发一个带这份字节的请求.
  // 不能用 clone(): 复制过的请求体按流发送, 开发者工具与浏览器测试里看不到发了什么.
  const body = input instanceof Request ? await input.arrayBuffer() : undefined;
  const send = (sent: RequestInit | undefined) =>
    fetch(
      input instanceof Request ? new Request(input, { method: input.method, body }) : input,
      sent,
    );
  const token = getUiToken();
  const first = await send(token === null ? init : withHeader(input, init, UI_TOKEN_HEADER, token));
  if (first.status !== 403 || !first.headers.has(UI_STATE_HEADER)) return first;
  const fresh = await refreshUiToken();
  const second =
    fresh === null ? first : await send(withHeader(input, init, UI_TOKEN_HEADER, fresh));
  if (second.status === 403 && second.headers.has(UI_STATE_HEADER)) {
    window.dispatchEvent(new Event(UI_PAIRING_REQUIRED_EVENT));
  }
  return second;
}

/** API fetch 透传: 原样转发, 仅把 401 转成认证失效信号.
 *
 * 禁止在此包装里重建 headers (如 fetch(input, { headers })) — 传入单个
 * `Request` 时 init.headers 会整体替换请求头, 丢弃 Content-Type 等,
 * 后端 FastAPI strict_content_type 下 JSON body 解析会 422.
 */
export async function apiFetch(
  input: Parameters<typeof fetch>[0],
  init?: RequestInit,
): Promise<Response> {
  const sent = markAutomated(input, init); // (fork)
  const resp = await sendWithUiToken(input, sent); // (fork)
  if (resp.status === 401) {
    window.dispatchEvent(new Event(AUTH_EXPIRED_EVENT));
  }
  return resp;
}
