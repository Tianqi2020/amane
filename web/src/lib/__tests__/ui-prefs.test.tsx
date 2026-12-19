import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { useLocalPref } from "@/lib/ui-prefs";

function Probe() {
  const [on, setOn] = useLocalPref("test.flag", false);
  return (
    <button onClick={() => setOn(!on)} data-testid="flag">
      {String(on)}
    </button>
  );
}

beforeEach(() => window.localStorage.clear());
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
});
