import { type ChildProcess, spawn, spawnSync } from "node:child_process";
import {
  closeSync,
  cpSync,
  existsSync,
  mkdirSync,
  openSync,
  readFileSync,
  writeFileSync,
} from "node:fs";
import { createServer } from "node:net";
import path from "node:path";
import { fileURLToPath } from "node:url";

export const REPO_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../..");
const READY_TIMEOUT_MS = 90_000;
const STOP_TIMEOUT_MS = 10_000;

/** 每路测试一个后端: 数据目录是模板的副本, 测试改的数据不影响别的路. */
export interface Backend {
  baseURL: string;
  dataDir: string;
  stop(): Promise<void>;
}

/** 大片库测试另加的影片部数 (每晚跑), 不设时不加也不测, 见 e2e/bulk.spec.ts. */
export const BULK = Number(process.env.AMANE_E2E_BULK ?? "0");

/** 生成数据目录模板 (合成数据 + 配置 + 期望清单), 见 `scripts/e2e/seed.py`. */
export function seedTemplate(python: string, templateDir: string): void {
  const args = ["-m", "scripts.e2e.seed", "--data-dir", templateDir, "--bulk", String(BULK)];
  const result = spawnSync(python, args, { cwd: REPO_ROOT, stdio: "inherit" });
  if (result.status !== 0) throw new Error(`合成数据生成失败 (退出码 ${result.status})`);
}

/**
 * 项目虚拟环境里的解释器. 后端直接用它启动, 不经 `uv run` 转一层: 停止时信号要落在后端进程本身,
 * 测试中途被打断也不会留下没人管的子进程.
 */
export function resolvePython(): string {
  const result = spawnSync(
    "uv",
    ["run", "--no-sync", "python", "-c", "import sys; print(sys.executable)"],
    { cwd: REPO_ROOT, encoding: "utf8" },
  );
  const python = result.stdout.trim();
  if (result.status !== 0 || python === "") {
    throw new Error(`找不到项目的 Python 环境, 先执行 uv sync:\n${result.stderr}`);
  }
  return python;
}

async function freePort(): Promise<number> {
  return await new Promise((resolve, reject) => {
    const server = createServer();
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const address = server.address();
      server.close(() => {
        if (address !== null && typeof address === "object") resolve(address.port);
        else reject(new Error("拿不到空闲端口"));
      });
    });
  });
}

function logTail(logPath: string): string {
  return existsSync(logPath) ? readFileSync(logPath, "utf8").slice(-3000) : "(没有日志)";
}

async function waitReady(baseURL: string, child: ChildProcess, logPath: string): Promise<void> {
  const deadline = Date.now() + READY_TIMEOUT_MS;
  while (Date.now() < deadline) {
    if (child.exitCode !== null) {
      throw new Error(`后端提前退出 (退出码 ${child.exitCode}):\n${logTail(logPath)}`);
    }
    try {
      const response = await fetch(`${baseURL}/api/metadata?limit=1`);
      if (response.ok) return;
    } catch {
      // 还没开始监听.
    }
    await new Promise((resolve) => setTimeout(resolve, 250));
  }
  throw new Error(`等待后端就绪超时:\n${logTail(logPath)}`);
}

/** `empty`: 只带配置, 不带合成数据, 测刚装好、什么都没有时的界面. */
export async function startBackend(
  python: string,
  templateDir: string,
  dataDir: string,
  empty: boolean,
): Promise<Backend> {
  if (empty) {
    mkdirSync(dataDir, { recursive: true });
    cpSync(path.join(templateDir, "config.toml"), path.join(dataDir, "config.toml"));
  } else cpSync(templateDir, dataDir, { recursive: true });
  const mediaDir = path.join(dataDir, "media");
  mkdirSync(mediaDir, { recursive: true });
  // 弃置的等待上传文件夹与转码用的几个文件夹写的是模板目录下的绝对路径, 换成本后端自己的.
  for (const folder of ["archive", "transcode/fetched", "transcode/done", "transcode/replaced"]) {
    mkdirSync(path.join(dataDir, folder), { recursive: true });
  }
  const configPath = path.join(dataDir, "config.toml");
  const config = readFileSync(configPath, "utf8");
  writeFileSync(configPath, config.replaceAll(path.resolve(templateDir), path.resolve(dataDir)));
  const port = await freePort();
  const baseURL = `http://127.0.0.1:${port}`;
  const logPath = path.join(dataDir, "server.log");
  const log = openSync(logPath, "w");
  const child = spawn(python, ["-m", "amane.server"], {
    cwd: REPO_ROOT,
    env: {
      ...process.env,
      AMANE_DATA_DIR: dataDir,
      AMANE_LOG_DIR: path.join(dataDir, "logs"),
      AMANE_SAFE_DIRS: mediaDir,
      AMANE_TOKEN: "off",
      AMANE_HOST: "127.0.0.1",
      AMANE_PORT: String(port),
      // 浏览器测试的页面与接口请求都来自自动化浏览器: 让它按界面放行「标记 / 人工判定」类写接口.
      AMANE_E2E: "1",
    },
    stdio: ["ignore", log, log],
  });
  closeSync(log);
  try {
    await waitReady(baseURL, child, logPath);
  } catch (error) {
    child.kill("SIGKILL");
    throw error;
  }
  return {
    baseURL,
    dataDir,
    async stop() {
      if (child.exitCode !== null) return;
      const exited = new Promise<void>((resolve) => child.once("exit", () => resolve()));
      child.kill("SIGTERM");
      const timer = setTimeout(() => child.kill("SIGKILL"), STOP_TIMEOUT_MS);
      await exited;
      clearTimeout(timer);
    },
  };
}
