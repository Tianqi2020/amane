// (fork) 助理没配置时的提示看得懂, 带去设置的链接.
import { render, screen } from "@testing-library/react";
import { MantineProvider } from "@mantine/core";
import { describe, expect, it, vi } from "vitest";
import { agentErrorMessage } from "@/components/agent/agent-error";
import i18n from "@/i18n";

const navigate = vi.fn();
vi.mock("@tanstack/react-router", () => ({ useNavigate: () => navigate }));

describe("agentErrorMessage", () => {
  it("没配置: 说明加去设置的链接", () => {
    render(
      <MantineProvider>
        {agentErrorMessage('HTTP 503: {"detail":"助理 Agent 未配置"}')}
      </MantineProvider>,
    );
    expect(screen.getByText(i18n.t("agent:notConfigured"))).toBeTruthy();
    screen.getByRole("button", { name: i18n.t("agent:toSettings") }).click();
    expect(navigate).toHaveBeenCalledWith({
      to: "/settings",
      search: { section: "accounts", block: "agentAccount", field: undefined },
    });
  });

  it("其它错误只显示说明, 认不出的原样", () => {
    expect(agentErrorMessage('HTTP 409: {"detail":"回合进行中"}')).toBe("回合进行中");
    expect(agentErrorMessage("network error")).toBe("network error");
  });
});
