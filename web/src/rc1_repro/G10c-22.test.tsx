// RC1 G10c-22: 删除当前会话时没等删除成功就切走. 前提: 用户正看着列表里第二个会话, 删除请求失败
// (后端 500, 或回合进行中 409). 断言: 删除失败后仍停在这个会话上.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { notifications } from "@mantine/notifications";
import { expect, it, vi } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { AgentHome } from "@/components/agent/agent-home";
import i18n from "@/i18n";
import { ConfirmHost } from "@/lib/confirm";
import { renderAt } from "../lib/__tests__/route-harness";

globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};
Element.prototype.scrollTo ??= () => {};
// jsdom 没有 document.fonts, 自适应高度的输入框要用.
if (!("fonts" in document)) {
  Object.defineProperty(document, "fonts", { value: new EventTarget() });
}

const session = (id: number, title: string) => ({
  id,
  title,
  status: "active",
  thinking: null,
  created_at: "2026-12-01T00:00:00Z",
  updated_at: "2026-12-01T00:00:00Z",
});

const highlighted = (title: string) =>
  screen
    .getByText(title)
    .closest("[style*='border-radius']")
    ?.getAttribute("style")
    ?.includes("primary-color-light") === true;

it("stays on the current session when deleting it fails", async () => {
  const show = vi.spyOn(notifications, "show");
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: RequestInfo | URL, init?: RequestInit) => {
      const request = new Request(input, init);
      const path = new URL(request.url).pathname;
      const json = (body: unknown, status = 200) =>
        new Response(JSON.stringify(body), {
          status,
          headers: { "Content-Type": "application/json" },
        });
      if (request.method === "DELETE") return json({ detail: "删不掉" }, 500);
      if (path === "/api/agent/sessions") {
        return json({ items: [session(1, "会话一"), session(2, "会话二")], total: 2 });
      }
      return new Promise<Response>(() => {});
    }) as typeof fetch,
  });
  await renderAt(
    "/page",
    <QueryClientProvider client={new QueryClient()}>
      <AgentHome />
      <ConfirmHost />
    </QueryClientProvider>,
  );
  fireEvent.click(await screen.findByText("会话二"));
  await waitFor(() => expect(highlighted("会话二")).toBe(true));
  const menus = screen
    .getAllByRole("button", { name: i18n.t("agent:sessions") })
    .filter((button) => button.getAttribute("aria-haspopup") !== null);
  fireEvent.click(menus[1]);
  fireEvent.click(await screen.findByRole("menuitem", { name: i18n.t("agent:deleteSession") }));
  await act(async () => {
    fireEvent.click(await screen.findByRole("button", { name: i18n.t("common:actions.delete") }));
  });
  await waitFor(() => expect(show).toHaveBeenCalled());
  expect(highlighted("会话二")).toBe(true);
});
