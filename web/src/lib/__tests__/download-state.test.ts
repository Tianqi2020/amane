import { describe, expect, it } from "vitest";
import type { DownloadBrief } from "@/client/types.gen";
import { downloadUi, workDownloadUi } from "@/components/downloads/download-state";

function brief(patch: Partial<DownloadBrief> = {}): DownloadBrief {
  return {
    status: "active",
    kind: "download",
    state: "pending",
    jl_state: "pending_add",
    ...patch,
  };
}

describe("downloadUi", () => {
  it("shows nothing for a film that already has a video", () => {
    const ui = downloadUi({
      number: "ABC-001",
      status: "owned",
      discarded: false,
      download: brief(),
    });
    expect(ui).toMatchObject({ badge: null, action: "none" });
  });

  it("offers Add for a missing or metadata-only film", () => {
    for (const status of ["missing", "metadata_only"] as const) {
      expect(
        downloadUi({ number: "ABC-001", status, discarded: false, download: null }),
      ).toMatchObject({
        badge: null,
        action: "add",
      });
    }
  });

  it("maps the three live states to badges and offers Cancel", () => {
    const states = [
      ["pending", "pending"],
      ["has_links", "has_links"],
      ["not_found", "not_found"],
    ] as const;
    for (const [state, badge] of states) {
      const ui = downloadUi({
        number: "ABC-001",
        status: "missing",
        discarded: false,
        download: brief({ state }),
      });
      expect(ui).toMatchObject({ badge, action: "cancel" });
    }
  });

  it("offers Download again for a discarded film without a second badge", () => {
    expect(
      downloadUi({ number: "ABC-001", status: "metadata_only", discarded: true, download: null }),
    ).toMatchObject({ badge: null, action: "redownload" });
  });

  it("greys out Download again when the discarded film is archived on 115", () => {
    const input = { number: "ABC-001", status: "metadata_only", discarded: true } as const;
    expect(downloadUi({ ...input, archived: true, download: null })).toMatchObject({
      badge: null,
      action: "archived",
    });
    // 已经在列表里的请求照旧可以取消
    expect(downloadUi({ ...input, archived: true, download: brief({}) }).action).toBe("cancel");
  });

  it("blocks adding a film that is only on 115 and not discarded", () => {
    const input = { number: "ABC-001", status: "metadata_only", discarded: false } as const;
    expect(downloadUi({ ...input, cloudOnly: true, download: null }).action).toBe("on_cloud");
  });

  it("shows the redownload badge while a redownload is active", () => {
    const ui = downloadUi({
      number: "ABC-001",
      status: "metadata_only",
      discarded: true,
      download: brief({ kind: "redownload", state: "has_links" }),
    });
    expect(ui).toMatchObject({ badge: "redownload", action: "cancel" });
  });

  it("treats canceled and done requests as no request", () => {
    for (const status of ["canceled", "done"] as const) {
      expect(
        downloadUi({
          number: "ABC-001",
          status: "missing",
          discarded: false,
          download: brief({ status }),
        }),
      ).toMatchObject({ badge: null, action: "add" });
    }
  });
});

describe("workDownloadUi", () => {
  const original = { number: "ABC-001", kind: "original", status: "missing" as const };
  const edition = {
    number: "ABC-001-V",
    kind: "edition",
    status: "missing" as const,
    edition_of: "ABC-001",
  };

  it("hides the button on a version card when the original is in the library", () => {
    const owned = { ...original, status: "owned" as const };
    const ui = workDownloadUi(edition, new Map([[owned.number, owned]]));
    expect(ui.action).toBe("none");
  });

  it("shows the original's download state on a version card when the original is missing", () => {
    const withRequest = { ...original, download: brief({ state: "has_links" }) };
    const ui = workDownloadUi(edition, new Map([[withRequest.number, withRequest]]));
    expect(ui).toMatchObject({ badge: "has_links", action: "cancel", target: "ABC-001" });
  });

  it("adds the original (not the version) when nothing is requested yet", () => {
    const ui = workDownloadUi(edition, new Map([[original.number, original]]));
    expect(ui).toMatchObject({ action: "add", target: "ABC-001" });
  });

  it("shows no button when the original is not in the catalog", () => {
    expect(workDownloadUi(edition, new Map()).action).toBe("none");
  });

  it("lets reissues, splits and compilations be added under their own number", () => {
    for (const kind of ["reissue", "split", "compilation"]) {
      const ui = workDownloadUi({ number: "XYZ-009", kind, status: "missing" }, new Map());
      expect(ui).toMatchObject({ action: "add", target: "XYZ-009" });
    }
  });
});
