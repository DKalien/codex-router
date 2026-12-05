import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const sandbox = mkdtempSync(path.join(os.tmpdir(), "codex-router-route-async-"));
process.env.MODEL_ROUTER_STATE_DIR = sandbox;
process.env.CODEX_HOME = path.join(sandbox, "codex-home");
process.env.PI_CODING_AGENT_DIR = path.join(sandbox, "pi");
const {
  GPT_ROUTE_PATH,
  readGptRouteSnapshot,
  setGptRoute,
} = await import("../src/gpt-route.mjs");
const { privateFileIsProtected } = await import("../src/file-security.mjs");
test.after(() => rmSync(sandbox, { recursive: true, force: true }));

function assertClean() {
  assert.equal(readdirSync(sandbox).some((name) => name.endsWith(".tmp") || name.endsWith(".lock")), false);
}

function routeCli(...args) {
  const script = fileURLToPath(new URL("../src/gpt-route.mjs", import.meta.url));
  return spawnSync(process.execPath, [script, ...args], { encoding: "utf8", windowsHide: true });
}

test("同路由重选保持原子写入、私有权限并更新 revision，ACL 等待不阻塞事件循环", async () => {
  await setGptRoute("official");
  const previous = readGptRouteSnapshot();
  let pulses = 0;
  const timer = setInterval(() => {
    pulses++;
    const current = readGptRouteSnapshot();
    assert.equal(current.route, "official");
    assert.equal(typeof current.revision, "string");
  }, 10);
  try {
    assert.equal(await setGptRoute("official"), "official");
  } finally {
    clearInterval(timer);
  }
  assert.notEqual(readGptRouteSnapshot().revision, previous.revision);
  assert.equal(privateFileIsProtected(GPT_ROUTE_PATH), true);
  if (process.platform === "win32") assert.ok(pulses >= 2, `事件循环仅推进 ${pulses} 次`);
  assertClean();
});

test("并发 expected 切换在锁内复核，旧 revision 只能提交一次", async () => {
  const expected = readGptRouteSnapshot();
  const results = await Promise.all([
    setGptRoute("official", { expected }),
    setGptRoute("official", { expected }),
  ]);
  assert.deepEqual(results.sort(), [false, "official"].sort());
  assertClean();
});

test("子代理状态只读，旧设置命令报退役且不改写旧文件", () => {
  const legacyPath = path.join(sandbox, "subagent-route.json");
  const legacyRoute = JSON.stringify({ version: 1, route: "wlb" });
  writeFileSync(legacyPath, legacyRoute);
  for (const args of [[], ["status"]]) {
    const result = routeCli("subagent", ...args);
    assert.equal(result.status, 0, result.stderr);
    assert.match(result.stdout, /official/);
    assert.match(result.stdout, /退役/);
  }
  for (const mode of ["official", "wlb", "supergpt", "auto"]) {
    const result = routeCli("subagent", mode);
    assert.equal(result.status, 2);
    assert.match(result.stderr, /退役/);
  }
  assert.equal(readFileSync(legacyPath, "utf8"), legacyRoute);
});

test("旧 Pi 路由命令报退役，不读取损坏的旧文件或误改 Codex 路由", () => {
  const legacyPath = path.join(sandbox, "pi-route.json");
  writeFileSync(legacyPath, "broken");
  const before = readGptRouteSnapshot();
  for (const args of [[], ["status"], ["official"], ["wlb"], ["supergpt"], ["auto"]]) {
    const result = routeCli("pi", ...args);
    assert.equal(result.status, 2);
    assert.match(result.stderr, /Pi 路由已退役/);
  }
  assert.equal(readFileSync(legacyPath, "utf8"), "broken");
  assert.deepEqual(readGptRouteSnapshot(), before);
});

test("异步 ACL 期间取消保留旧路由并清理临时文件", { skip: process.platform !== "win32" }, async () => {
  const previous = readFileSync(GPT_ROUTE_PATH, "utf8");
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 30);
  try {
    await assert.rejects(setGptRoute("official", { signal: controller.signal }), { name: "AbortError" });
  } finally {
    clearTimeout(timer);
  }
  assert.equal(readFileSync(GPT_ROUTE_PATH, "utf8"), previous);
  assertClean();
});

test("缺少 pwsh 时兼容 Windows PowerShell；两个 shell 均失败时保留旧状态", { skip: process.platform !== "win32" }, async () => {
  const pathKey = Object.keys(process.env).find((key) => key.toLowerCase() === "path") || "PATH";
  const savedPath = process.env[pathKey];
  try {
    process.env[pathKey] = path.join(process.env.SystemRoot, "System32", "WindowsPowerShell", "v1.0");
    await setGptRoute("official");
    const previous = readFileSync(GPT_ROUTE_PATH, "utf8");
    process.env[pathKey] = sandbox;
    await assert.rejects(setGptRoute("official"), /Failed to protect private file ACL/);
    assert.equal(readFileSync(GPT_ROUTE_PATH, "utf8"), previous);
  } finally {
    if (savedPath === undefined) delete process.env[pathKey];
    else process.env[pathKey] = savedPath;
  }
  assert.equal(privateFileIsProtected(GPT_ROUTE_PATH), true);
  assertClean();
});


test("主代理 auto 状态绑定 revision 并保持私有，子代理状态固定官方", async (t) => {
  t.mock.method(globalThis, "fetch", async () => Response.json({ service: "codex-router" }));
  const {
    writeAutoRouteStatus,
    readAutoRouteStatus,
    AUTO_ROUTE_STATUS_PATH,
  } = await import("../src/auto-route-state.mjs");
  const savedWlb = process.env.WLB_API_KEY;
  const savedSuper = process.env.SUPERGPT_API_KEY;
  process.env.WLB_API_KEY = "test-wlb-auto";
  delete process.env.SUPERGPT_API_KEY;
  writeFileSync(path.join(sandbox, "subagent-route.json"), "broken");
  writeFileSync(path.join(sandbox, "subagent-auto-route-status.json"), "broken");
  try {
    await assert.rejects(setGptRoute("auto"), /SuperGPT 未配置密钥/);
    process.env.SUPERGPT_API_KEY = "test-super-auto";
    const snapshot = {
      route: "official",
      checkedAt: new Date().toISOString(),
      degraded: false,
      wlb: { daily: { status: "valid", remaining: 0 }, weekly: { status: "valid", remaining: 5 }, available: false },
      gpt: { fiveHour: { status: "valid", remainingPercent: 70 }, weekly: { status: "missing" }, available: true },
      errors: [],
      authorization: "must-not-persist",
    };
    await setGptRoute("auto");
    const configured = readGptRouteSnapshot();
    await writeAutoRouteStatus(snapshot, configured);
    assert.equal(privateFileIsProtected(AUTO_ROUTE_STATUS_PATH), true);
    assert.equal(readAutoRouteStatus(configured).route, "official");
    assert.equal(readFileSync(AUTO_ROUTE_STATUS_PATH, "utf8").includes("must-not-persist"), false);
    const { collectStatus } = await import("../src/status.mjs");
    const status = await collectStatus();
    assert.equal(Object.hasOwn(status, "pi"), false);
    assert.equal(status.gptRoute.mode, "auto");
    assert.equal(status.gptRoute.effectiveMode, "official");
    assert.equal(status.gptRoute.auto.gpt.fiveHour.remainingPercent, 70);
    assert.deepEqual(status.subagentRoute, {
      mode: "official", effectiveMode: "official", readable: true, ready: true, retired: true,
    });
    await setGptRoute("auto");
    assert.equal(readAutoRouteStatus(readGptRouteSnapshot()), null, "old main revision must be hidden");
    const pending = await collectStatus();
    assert.equal(pending.gptRoute.effectiveMode, null);
    assert.equal(pending.gptRoute.auto.reason, "pending");
    assert.deepEqual(pending.subagentRoute, status.subagentRoute);
    await setGptRoute("official");
    assert.equal(readAutoRouteStatus(readGptRouteSnapshot()), null);
    assertClean();
  } finally {
    if (savedWlb === undefined) delete process.env.WLB_API_KEY; else process.env.WLB_API_KEY = savedWlb;
    if (savedSuper === undefined) delete process.env.SUPERGPT_API_KEY; else process.env.SUPERGPT_API_KEY = savedSuper;
  }
});
