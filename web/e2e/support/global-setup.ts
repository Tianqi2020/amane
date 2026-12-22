import { existsSync, mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";

import { REPO_ROOT, resolvePython, seedTemplate } from "./backend";

/**
 * 整轮测试只生成一次数据目录模板, 各路测试的后端各拷一份 (见 fixtures.ts).
 * 设置 AMANE_E2E_TEMPLATE 时复用已有模板, 本地反复跑时省掉十几秒的生成; AMANE_E2E_KEEP=1 时保留临时目录.
 */
export default function globalSetup(): () => void {
  if (!existsSync(path.join(REPO_ROOT, "web", "dist", "index.html"))) {
    throw new Error("缺少 web/dist: 先执行 just generate, 再在 web/ 下执行 pnpm exec vite build");
  }
  const python = resolvePython();
  const root = mkdtempSync(path.join(tmpdir(), "amane-e2e-"));
  const preset = process.env.AMANE_E2E_TEMPLATE;
  const template = preset !== undefined && preset !== "" ? preset : path.join(root, "template");
  if (template !== preset) seedTemplate(python, template);
  process.env.AMANE_E2E_ROOT = root;
  process.env.AMANE_E2E_TEMPLATE_DIR = template;
  process.env.AMANE_E2E_PYTHON = python;
  return () => {
    if (process.env.AMANE_E2E_KEEP !== "1") rmSync(root, { recursive: true, force: true });
  };
}
