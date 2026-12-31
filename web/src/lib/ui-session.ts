// (fork, Q501) 界面专属凭据的前端一侧: 请求头令牌只放在内存里 (不进 cookie 和 localStorage: cookie 不分端口,
// 别的端口的网页读得到). 约定见 docs/dev/api.md「界面专属凭据」.

/** 写请求因为本浏览器没配对 (或配对失效) 被拒; 配对组件监听后弹框. */
export const UI_PAIRING_REQUIRED_EVENT = "amane:ui-pairing-required";
/** 别的浏览器申请配对 (后端经事件流通知), 已配对的界面弹输码框. */
export const UI_PAIR_REQUESTED_EVENT = "amane:ui-pair-requested";
/** 后端因界面凭据缺失或失效拒绝时带的响应头. */
export const UI_STATE_HEADER = "X-Amane-UI-Session";
export const UI_TOKEN_HEADER = "X-Amane-UI-Token";

let token: string | null = null;

export function setUiToken(value: string | null | undefined): void {
  token = value ?? null;
}

export function getUiToken(): string | null {
  return token;
}

/** 重取一次令牌 (重启、续期或另一个标签页刚配上之后内存里的可能是旧的); 没配对返回 null. */
export async function refreshUiToken(): Promise<string | null> {
  try {
    const resp = await fetch("/api/ui-session", { cache: "no-store" });
    if (!resp.ok) return null;
    const body = (await resp.json()) as { header_token?: string | null };
    setUiToken(body.header_token);
  } catch {
    return null;
  }
  return token;
}
