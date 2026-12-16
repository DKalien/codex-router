import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

const stateDir = mkdtempSync(path.join(os.tmpdir(), "codex-router-hardening-"));
process.env.MODEL_ROUTER_STATE_DIR = stateDir;

const [{ waitForHealth }, { applyKeepAliveTimeouts, formatErrorChain }, usage] =
  await Promise.all([
    import("../src/health-probe.mjs"),
    import("../src/http-utils.mjs"),
    import("../src/usage-events.mjs"),
  ]);

test.after(() => rmSync(stateDir, { recursive: true, force: true }));

test("health probe drains an unneeded response body", async () => {
  let drained = false;
  await waitForHealth({
    label: "router",
    url: "http://127.0.0.1/health",
    fetchImpl: async () => ({
      ok: true,
      arrayBuffer: async () => {
        drained = true;
        return new ArrayBuffer(0);
      },
    }),
  });
  assert.equal(drained, true);
});

test("keep-alive settings outlast the client pool", async () => {
  const server = {};
  assert.equal(applyKeepAliveTimeouts(server), server);
  assert.equal(server.keepAliveTimeout, 120_000);
  assert.equal(server.headersTimeout, 125_000);
});

test("error cause chains remain bounded and include transport codes", () => {
  const error = new TypeError("fetch failed");
  error.code = "UND_ERR_SOCKET";
  error.cause = Object.assign(new Error("connect reset"), { code: "ECONNRESET" });
  assert.equal(
    formatErrorChain(error),
    "TypeError: fetch failed (UND_ERR_SOCKET) <- Error: connect reset (ECONNRESET)",
  );
  assert.equal(
    formatErrorChain(error, { messages: false }),
    "TypeError (UND_ERR_SOCKET) <- Error (ECONNRESET)",
  );
});

test("usage events preserve the stream-aborted marker", () => {
  usage.recordUsageEvent({
    model: "gpt-5.6-sol",
    provider: "openai",
    status: 502,
    durationMs: 12,
    streamAborted: true,
  });
  const [event] = usage.recentUsageEvents({ sinceMs: 60_000, limit: 1 });
  assert.equal(event.streamAborted, true);
});

test("用量事件只持久化允许的 Token 明细，旧记录不补零", () => {
  const base = { model: "gpt-meter-test", provider: "openai", inputTokens: 12, outputTokens: 5, totalTokens: 17 };
  usage.recordUsageEvent(base);
  usage.recordUsageEvent({ ...base, cachedInputTokens: 7, cacheWriteInputTokens: 0, reasoningOutputTokens: 4, unknown: "ignored" });
  const [old, current] = usage.recentUsageEvents().filter((e) => e.model === base.model);
  assert.equal(old.cachedInputTokens, undefined);
  assert.equal(current.cachedInputTokens, 7);
  assert.equal(current.cacheWriteInputTokens, 0);
  assert.equal(current.reasoningOutputTokens, 4);
  assert.equal(current.unknown, undefined);
});

test("速度白名单同时约束落盘与回读，缺失、自动、其他档位不会冒充已确认的标准", () => {
  const base = { model: "gpt-speed-test", provider: "openai", status: 200 };
  const cases = [
    [undefined, undefined, undefined, undefined],
    ["implicit", undefined, "standard", "implicit"],
    ["auto", "auto", "unknown", "unknown"],
    ["standard", undefined, "standard", "request"],
    ["fast", "auto", "fast", "request"],
    ["fast", "standard", "standard", "response"],
    ["standard", "fast", "fast", "response"],
    ["fast", "other", "unknown", "unknown"],
    ["never-save-tier", "never-save-tier", "unknown", "unknown"],
  ];
  for (const [requestedSpeed, responseSpeed] of cases) {
    usage.recordUsageEvent({ ...base, requestedSpeed, responseSpeed, speedSource: "never-save-tier", speed: "fast" });
  }
  const events = usage.recentUsageEvents().filter(e => e.model === base.model);
  assert.deepEqual(events.map(e => [e.speed, e.speedSource]), cases.map(row => row.slice(2)));
  const raw = readFileSync(usage.USAGE_EVENTS_PATH, "utf8");
  assert.ok(!raw.includes("never-save-tier"));
  assert.deepEqual(raw.trim().split("\n").map(line => JSON.parse(line)).filter(e => e.model === base.model), events);
});

test("首次观测、复用和再次未命中按线路及模型独立判断，不落盘会话键", () => {
  const base = { model: "gpt-stage-a", provider: "openai", inputTokens: 100, outputTokens: 10,
    totalTokens: 110, status: 200, contextKey: "example-context-for-metering", cachedInputTokens: 0 };
  for (const patch of [{ status: 502 }, {}, { cachedInputTokens: 95 }, {},
    { provider: "wlb-relay" }, { model: "gpt-stage-b" }, { contextKey: undefined },
    { contextKey: "previously-warm", cachedInputTokens: 50 }, { cachedInputTokens: undefined }]) {
    usage.recordUsageEvent({ ...base, ...patch });
  }
  const events = usage.recentUsageEvents().filter(e => e.model.startsWith("gpt-stage-"));
  assert.deepEqual(events.map(e => e.cacheStage),
    [undefined, "load", "reuse", "miss", "load", "load", undefined, "reuse", undefined]);
  assert.ok(!readFileSync(usage.USAGE_EVENTS_PATH, "utf8").includes(base.contextKey));
});
