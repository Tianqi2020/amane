import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { useLocalSort } from "@/lib/table-sort";
import { useLocalEnumPref, useLocalPref, useVisitText } from "@/lib/ui-prefs";

function Probe() {
  const [on, setOn] = useLocalPref("test.flag", false);
  return (
    <button onClick={() => setOn(!on)} data-testid="flag">
      {String(on)}
    </button>
  );
}

const SCOPES = ["all", "ids", "rule"] as const;

function EnumProbe() {
  const [scope, setScope] = useLocalEnumPref("test.scope", SCOPES, "all");
  return (
    <button onClick={() => setScope("rule")} data-testid="scope">
      {scope}
    </button>
  );
}

beforeEach(() => {
  window.localStorage.clear();
  window.sessionStorage.clear();
});
afterEach(cleanup);

describe("ui-prefs: 个人偏好重新挂载后仍在", () => {
  it("设置后卸载再挂载, 状态还在; 回到默认值时清掉存储", async () => {
    const first = render(<Probe />);
    expect(screen.getByTestId("flag").textContent).toBe("false");
    await act(async () => screen.getByTestId("flag").click());
    expect(screen.getByTestId("flag").textContent).toBe("true");
    expect(window.localStorage.getItem("amane.pref.test.flag")).toBe("true");
    first.unmount();
    render(<Probe />);
    expect(screen.getByTestId("flag").textContent).toBe("true");
    await act(async () => screen.getByTestId("flag").click());
    expect(window.localStorage.getItem("amane.pref.test.flag")).toBeNull();
  });

  it("存储内容损坏时当作默认值", () => {
    window.localStorage.setItem("amane.pref.test.flag", "{oops");
    render(<Probe />);
    expect(screen.getByTestId("flag").textContent).toBe("false");
  });

  it("枚举偏好: 重新挂载后还在; 存的值不在名单里时回到默认", async () => {
    const first = render(<EnumProbe />);
    await act(async () => screen.getByTestId("scope").click());
    first.unmount();
    const second = render(<EnumProbe />);
    expect(screen.getByTestId("scope").textContent).toBe("rule");
    second.unmount();
    window.localStorage.setItem("amane.pref.test.scope", JSON.stringify("gone"));
    render(<EnumProbe />);
    expect(screen.getByTestId("scope").textContent).toBe("all");
  });
});

function VisitProbe() {
  const [text, setText] = useVisitText("test.search");
  return (
    <button onClick={() => setText("abc")} data-testid="text">
      {text}
    </button>
  );
}

describe("useVisitText: 刷新后还在, 离开后清空", () => {
  it("卸载 (离开这块界面) 后再进来是空的", async () => {
    const first = render(<VisitProbe />);
    await act(async () => screen.getByTestId("text").click());
    expect(screen.getByTestId("text").textContent).toBe("abc");
    first.unmount();
    render(<VisitProbe />);
    expect(screen.getByTestId("text").textContent).toBe("");
  });

  it("刷新 (没有卸载, 存储里还有) 后还在", async () => {
    render(<VisitProbe />);
    await act(async () => screen.getByTestId("text").click());
    const kept = window.sessionStorage.getItem("amane.pref.test.search");
    cleanup();
    window.sessionStorage.setItem("amane.pref.test.search", kept ?? "");
    render(<VisitProbe />);
    expect(screen.getByTestId("text").textContent).toBe("abc");
  });
});

const SORTABLE = ["name", "size"] as const;

function SortProbe() {
  const { sortBy, order, onSort } = useLocalSort("test.table", SORTABLE);
  return (
    <button onClick={() => onSort("size")} data-testid="sort">
      {`${sortBy ?? "-"} ${order ?? "-"}`}
    </button>
  );
}

describe("useLocalSort: 小表的排序下次打开沿用", () => {
  it("升序 → 降序 → 取消, 每一步重新挂载后都还在", async () => {
    for (const want of ["size asc", "size desc", "- -"]) {
      const { unmount } = render(<SortProbe />);
      await act(async () => screen.getByTestId("sort").click());
      expect(screen.getByTestId("sort").textContent).toBe(want);
      unmount();
      const again = render(<SortProbe />);
      expect(screen.getByTestId("sort").textContent).toBe(want);
      again.unmount();
    }
  });

  it.each(["gone:asc", ":", "size", "{"])("存的值不认得 (%s) → 列不在就不排", (raw) => {
    window.localStorage.setItem("amane.pref.sort.test.table", JSON.stringify(raw));
    render(<SortProbe />);
    expect(screen.getByTestId("sort").textContent).toBe(raw === "size" ? "size asc" : "- -");
  });
});
