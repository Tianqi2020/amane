import { QueryClient } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import { getConnectionsQueryKey } from "@/client/@tanstack/react-query.gen";
import { handleControlSignal } from "@/lib/connection-signals";

describe("handleControlSignal", () => {
  it.each<[string, Record<string, unknown>, boolean, boolean]>([
    // [说明, 事件 data, 是控制事件, 刷新登录与连接状态页]
    ["login window succeeded", { type: "connections.changed" }, true, true],
    ["settings saved", { type: "config.updated" }, true, true],
    [
      "alert board changed: control event, not the connections page",
      { type: "system.alerts" },
      true,
      false,
    ],
    [
      "unknown control event is still kept out of the log list",
      { type: "something.new" },
      true,
      false,
    ],
    [
      "a real log line that carries a type field stays a log",
      { type: "scrape", message: "task completed" },
      false,
      false,
    ],
    ["a real log line with an empty message stays a log", { type: "x", message: "" }, false, false],
    ["plain log line without type", { level: "INFO", message: "hello" }, false, false],
    ["non-string type is not a control event", { type: 3 }, false, false],
    ["empty data", {}, false, false],
  ])("%s", (_name, data, isControl, refreshes) => {
    const client = new QueryClient();
    const spy = vi.spyOn(client, "invalidateQueries");
    expect(handleControlSignal(client, data)).toBe(isControl);
    if (refreshes) {
      expect(spy).toHaveBeenCalledWith({ queryKey: getConnectionsQueryKey() });
    } else {
      expect(spy).not.toHaveBeenCalled();
    }
  });
});
