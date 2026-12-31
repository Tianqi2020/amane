import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const state = vi.hoisted(() => ({
  testMode: false,
  confirmResult: true,
  confirm: vi.fn(),
  add: vi.fn(),
  cancel: vi.fn(),
}));

vi.mock("@/hooks/use-config", () => ({
  useConfig: () => ({ data: { test_mode: { enabled: state.testMode } } }),
}));
vi.mock("@/lib/confirm", () => ({
  confirm: (opts: unknown) => {
    state.confirm(opts);
    return Promise.resolve(state.confirmResult);
  },
}));
vi.mock("@/client/@tanstack/react-query.gen", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/client/@tanstack/react-query.gen")>()),
  addDownloadsMutation: () => ({ mutationFn: state.add }),
  cancelDownloadsMutation: () => ({ mutationFn: state.cancel }),
}));

import { useDownloadActions } from "@/components/downloads/use-download-actions";

function wrapper({ children }: { children: ReactNode }) {
  return <QueryClientProvider client={new QueryClient()}>{children}</QueryClientProvider>;
}

describe("加入 / 取消下载会写 JavLibrary 账号: 写之前先确认", () => {
  beforeEach(() => {
    state.testMode = false;
    state.confirmResult = true;
    state.confirm.mockReset();
    state.add.mockReset().mockResolvedValue({ results: [] });
    state.cancel.mockReset().mockResolvedValue({ results: [] });
  });

  it("测试模式关着: 也弹确认 (写真实账号), 确认后才写", async () => {
    const { result } = renderHook(() => useDownloadActions("series"), { wrapper });
    await act(async () => {
      await result.current.add(["ABC-001"]);
    });
    expect(state.confirm).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(state.add).toHaveBeenCalledTimes(1));
  });

  it("测试模式开着: 先弹确认, 确认后才写", async () => {
    state.testMode = true;
    const { result } = renderHook(() => useDownloadActions("series"), { wrapper });
    await act(async () => {
      await result.current.add(["ABC-001"]);
    });
    expect(state.confirm).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(state.add).toHaveBeenCalledTimes(1));
  });

  it("测试模式开着、用户不确认: 不写", async () => {
    state.testMode = true;
    state.confirmResult = false;
    const { result } = renderHook(() => useDownloadActions("series"), { wrapper });
    await act(async () => {
      await result.current.add(["ABC-001"]);
      await result.current.cancel(["ABC-001"]);
    });
    expect(state.confirm).toHaveBeenCalledTimes(2);
    expect(state.add).not.toHaveBeenCalled();
    expect(state.cancel).not.toHaveBeenCalled();
  });
});
