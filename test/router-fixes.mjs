import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import { once } from "node:events";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import http from "node:http";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { createZstdCompress, gzipSync, zstdCompressSync, zstdDecompressSync } from "node:zlib";

import { ResponseUsageTransform } from "../src/response-usage.mjs";
import { readResponseTextLimited } from "../src/http-utils.mjs";
import { isUsageExhausted, sanitizeUpstreamText } from "../src/error-translation.mjs";
import { statusIsReady } from "../src/status.mjs";
import { fetchWithRetry } from "../src/upstream-retry.mjs";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const callerKey = "test-router-caller-capability-with-sufficient-length";

async function listen(server) {
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  return server.address().port;
}

async function close(server) {
  if (server.listening) await new Promise((resolve) => server.close(resolve));
}

async function unusedPort() {
  const server = http.createServer();
  const port = await listen(server);
  await close(server);
  return port;
}

function usageEvents(stateDir) {
  const file = path.join(stateDir, "usage-events.jsonl");
  if (!existsSync(file)) return [];
  return readFileSync(file, "utf8")
    .split("\n")
    .filter(Boolean)
    .map((line) => JSON.parse(line));
}

async function waitUntil(predicate, message, timeoutMs = 3_000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (await predicate()) return;
    await new Promise((resolve) => setTimeout(resolve, 25));
  }
  throw new Error(message);
}

async function startRouter(overrides = {}) {
  const routerPort = await unusedPort();
  const stateDir = mkdtempSync(path.join(os.tmpdir(), "codex-router-fixes-"));
  const router = spawn(process.execPath, [path.join(root, "src", "router.mjs")], {
    cwd: root,
    env: {
      ...process.env,
      CODEX_HOME: stateDir,
      MODEL_ROUTER_STATE_DIR: stateDir,
      CODEX_ROUTER_CALLER_KEY: callerKey,
      CODEX_ROUTER_PORT: String(routerPort),
      CODEX_ROUTER_QUIET: "1",
      NODE_USE_ENV_PROXY: "0",
      NO_PROXY: "127.0.0.1,localhost",
      ...overrides,
    },
    stdio: ["ignore", "ignore", "pipe"],
  });
  let stderr = "";
  const startup = new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error("router did not start")), 5_000);
    router.stderr.on("data", (chunk) => {
      stderr += chunk.toString("utf8");
      if (stderr.includes("[codex-router] listening")) {
        clearTimeout(timer);
        resolve();
      }
    });
    router.once("exit", (code) => {
      clearTimeout(timer);
      reject(new Error(`router exited during startup (${code})`));
    });
  });
  await startup;
  return {
    router,
    routerPort,
    stateDir,
    stderr: () => stderr,
    async close() {
      router.kill("SIGTERM");
      if (router.exitCode === null) await once(router, "exit");
      rmSync(stateDir, { recursive: true, force: true });
    },
  };
}

function writeCompatibilityRegistry(directory, compatibility) {
  const providers = ["wlb", "supergpt"].map((name) => ({
    ...JSON.parse(readFileSync(path.join(root, "config", name, `${name}.json`))).providers[0],
    compatibility,
  }));
  const registryPath = path.join(directory, "registry.json");
  writeFileSync(registryPath, JSON.stringify({ version: 1, providers, models: [] }));
  return registryPath;
}

test("Keyless 回环请求默认透明保留推理参数，严格上游可显式启用兼容剔除", async () => {
  const fixture = JSON.parse(readFileSync(path.join(root, "test/fixtures/responses-transparency.json")));
  const received = [];
  let strict = false;
  const upstream = http.createServer(async (request, response) => {
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    const body = JSON.parse(Buffer.concat(chunks));
    received.push({ url: request.url, headers: request.headers, body });
    const unsupported = ["reasoning", "reasoning_effort"].find((name) => Object.hasOwn(body, name));
    if (strict && unsupported) {
      response.writeHead(400, { "Content-Type": "application/json" });
      response.end(JSON.stringify({ error: { type: "invalid_request_error", code: "unsupported_parameter", param: unsupported, message: `Unsupported parameter ${unsupported}` } }));
      return;
    }
    const kind = new URL(request.url, "http://localhost").searchParams.get("reply");
    response.writeHead(200, { "Content-Type": kind.includes("sse") ? "text/event-stream" : "application/json" });
    response.end(kind === "summary"
      ? JSON.stringify({ status: "completed", output: [{ type: "message", content: [{ type: "output_text", text: "keyless fixture summary" }] }] })
      : fixture[kind]);
  });
  const port = await listen(upstream);
  const directory = mkdtempSync(path.join(os.tmpdir(), "codex-router-keyless-"));
  const registryPath = path.join(directory, "registry.json");
  const cases = [
    { endpoint: "responses", kind: "json_response" },
    { endpoint: "responses", kind: "sse_response" },
    { endpoint: "responses/compact", kind: "compact_response", compact: true },
    { endpoint: "responses", kind: "compact_sse_response", compact: true, trigger: true },
  ];
  try {
    // 同一严格 mock 在移除两个字段后接受请求，固定升级回归的适用条件。
    const legacy = { model: "fixture", input: [] };
    strict = true;
    const legacyResponse = await fetch(`http://127.0.0.1:${port}/v1/responses?reply=json_response`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(legacy),
    });
    assert.equal(legacyResponse.status, 200);
    await legacyResponse.arrayBuffer();
    for (const compatibility of [undefined, {}, { omitReasoningParameters: false }, { omitReasoningParameters: true }, { omitReasoningParameters: true, summarizeCompaction: true }]) {
      writeFileSync(registryPath, JSON.stringify({
        version: 1,
        providers: [{ id: "local-fixture", displayName: "Local Fixture", ownedBy: "fixture", kind: "openai-compatible", protocol: "openai-responses", keyless: true, baseUrl: `http://127.0.0.1:${port}/v1`, compatibility }],
        models: [{ slug: "local-fixture/model", provider: "local-fixture", upstreamModel: "fixture", gatewayModel: "local-fixture-model" }],
      }));
      const router = await startRouter({
        MODEL_ROUTER_REGISTRY: registryPath,
        CODEX_NATIVE_BASE_URL: `http://127.0.0.1:${port}/v1`,
        CODEX_ROUTER_SESSIONS_PATH: "", CODEX_ROUTER_SESSION_INDEX: "",
      });
      try {
        for (const rejectReasoning of [false, true]) {
          strict = rejectReasoning;
          for (const mode of cases) {
            const payload = { ...structuredClone(fixture.request), model: "local-fixture/model", reasoning_effort: "high", stream: mode.kind.includes("sse") };
            if (mode.trigger) payload.input.push({ type: "compaction_trigger" });
            const summary = compatibility?.summarizeCompaction && mode.compact;
            const kind = summary ? "summary" : mode.kind;
            const query = `?fixture=keyless&reply=${kind}`;
            const before = received.length;
            const response = await fetch(`http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/v1/${mode.endpoint}${query}`, {
              method: "POST", headers: { "Content-Type": "application/json", Authorization: "Bearer official-fixture", "ChatGPT-Account-Id": "private-fixture" },
              body: JSON.stringify(payload),
            });
            const text = await response.text();
            const omitted = compatibility?.omitReasoningParameters === true;
            assert.equal(response.status, strict && !omitted ? 400 : 200, text);
            assert.equal(received.length, before + 1, "参数拒绝不会触发重试或官方回退");
            const actual = received.at(-1);
            assert.equal(actual.url, `/v1/${summary ? "responses" : mode.endpoint}${query}`);
            assert.equal(actual.headers.authorization, "Bearer local");
            assert.equal(actual.headers["chatgpt-account-id"], undefined);
            const expected = { ...payload, model: "fixture" };
            if (omitted) {
              delete expected.reasoning;
              delete expected.reasoning_effort;
            }
            if (summary) {
              expected.stream = true;
              expected.tools = [];
              delete expected.previous_response_id;
              expected.input = payload.input.filter((item) => item.type !== "compaction_trigger");
              assert.match(actual.body.input.at(-1).content[0].text, /CONTEXT CHECKPOINT COMPACTION/);
              assert.deepEqual(actual.body.input.slice(0, -1), expected.input);
              expected.input = actual.body.input;
            }
            assert.deepEqual(actual.body, expected);
            if (response.status === 400) assert.equal(JSON.parse(text).error.code, "unsupported_parameter");
            else if (summary) {
              const expectedSummary = mode.trigger
                ? "kcr1:" + Buffer.from("keyless fixture summary").toString("base64")
                : "keyless fixture summary";
              assert.ok(text.includes(expectedSummary));
            }
            else assert.equal(text, fixture[kind], "成功的 JSON/SSE/原生 compact 响应保持原字节");
          }
        }
        if (compatibility?.omitReasoningParameters) {
          strict = false;
          const native = { model: "gpt-keyless-fixture", input: "fixture", reasoning: { effort: "high" }, reasoning_effort: "high" };
          const response = await fetch(`http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/v1/responses?reply=json_response`, {
            method: "POST", headers: { "Content-Type": "application/json", Authorization: "Bearer official-fixture" }, body: JSON.stringify(native),
          });
          assert.equal(response.status, 200, await response.text());
          assert.deepEqual(received.at(-1).body, native, "官方路径保持两个推理参数");
          assert.equal(received.at(-1).headers.authorization, "Bearer official-fixture");
        }
        const hasMigrationNotice = router.stderr().includes("keyless reasoning migration");
        assert.equal(hasMigrationNotice, compatibility?.omitReasoningParameters === undefined);
        if (hasMigrationNotice) assert.equal(router.stderr().match(/keyless reasoning migration/g).length, 1);
      } finally { await router.close(); }
    }
  } finally { await close(upstream); rmSync(directory, { recursive: true, force: true }); }
});

test("透明转发 A/B：两家供应商的普通与原生压缩请求保持 JSON 语义及响应字节", async () => {
  const fixture = JSON.parse(readFileSync(path.join(root, "test/fixtures/responses-transparency.json")));
  const received = [];
  let responseKind = "json_response";
  const upstream = http.createServer(async (request, response) => {
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    received.push({ url: request.url, headers: request.headers, body: JSON.parse(Buffer.concat(chunks)) });
    response.writeHead(200, {
      "Content-Type": responseKind.includes("sse") ? "text/event-stream" : "application/json",
      "X-Fixture-Response": "preserved",
    });
    const bytes = Buffer.from(fixture[responseKind]);
    for (let offset = 0; offset < bytes.length; offset += 3) response.write(bytes.subarray(offset, offset + 3));
    response.end();
  });
  const port = await listen(upstream);
  const directory = mkdtempSync(path.join(os.tmpdir(), "codex-router-transparency-"));
  const router = await startRouter({
    MODEL_ROUTER_REGISTRY: writeCompatibilityRegistry(directory),
    WLB_BASE_URL: `http://127.0.0.1:${port}/v1`, WLB_API_KEY: "test-wlb-key",
    SUPERGPT_BASE_URL: `http://127.0.0.1:${port}/v1`, SUPERGPT_API_KEY: "test-supergpt-key",
    CODEX_ROUTER_SESSIONS_PATH: "", CODEX_ROUTER_SESSION_INDEX: "",
  });
  try {
    for (const provider of ["wlb", "supergpt"]) {
      writeFileSync(path.join(router.stateDir, "gpt-route.json"), JSON.stringify({ version: 1, route: provider }));
      for (const kind of ["json_response", "sse_response", "compact_response", "compact_sse_response"]) {
        responseKind = kind;
        const payload = structuredClone(fixture.request);
        payload.instructions = "public fixture ".repeat(500);
        payload.stream = kind.includes("sse");
        if (kind === "compact_sse_response") payload.input.push({ type: "compaction_trigger" });
        const endpoint = kind === "compact_response" ? "responses/compact" : "responses";
        const suffix = `${endpoint}?fixture=one%20two&repeat=a&repeat=b`;
        const protocolHeaders = {
          Accept: payload.stream ? "text/event-stream" : "application/json",
          "OpenAI-Beta": "responses=fixture", "User-Agent": "fixture-client/1",
          "X-Client-Request-Id": "fixture-request", "Idempotency-Key": "fixture-idempotency",
        };
        const direct = await fetch(`http://127.0.0.1:${port}/v1/${suffix}`, {
          method: "POST",
          headers: { "Content-Type": "application/json", Authorization: `Bearer test-${provider}-key`, ...protocolHeaders },
          body: JSON.stringify(payload),
        });
        const expectedResponse = Buffer.from(await direct.arrayBuffer());
        const directRequest = received.at(-1);
        const routed = await fetch(`http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/v1/${suffix}`, {
          method: "POST",
          headers: {
            "Content-Type": "application/json", Authorization: "Bearer test-official-key",
            "ChatGPT-Account-Id": "private-account-fixture", Cookie: "private-cookie-fixture",
            "OpenAI-Organization": "private-organization-fixture", "OpenAI-Project": "private-project-fixture",
            "X-Codex-Installation-Id": "private-installation-fixture",
            ...protocolHeaders,
          },
          body: JSON.stringify(payload),
        });
        const actualResponse = Buffer.from(await routed.arrayBuffer());
        const actual = received.at(-1);
        const label = `${provider}/${kind}`;
        assert.equal(routed.status, 200, `${label}: ${actualResponse}`);
        assert.equal(actual.url, directRequest.url, label);
        assert.deepEqual(actual.body, directRequest.body, label);
        for (const name of ["authorization", ...Object.keys(protocolHeaders).map((key) => key.toLowerCase())]) {
          assert.equal(actual.headers[name], directRequest.headers[name], `${label}/${name}`);
        }
        for (const name of ["chatgpt-account-id", "cookie", "openai-organization", "openai-project", "x-codex-installation-id", "x-openai-subagent"]) {
          assert.equal(actual.headers[name], undefined, `${label}/${name}`);
        }
        assert.deepEqual(actualResponse, expectedResponse, label);
        assert.equal(routed.headers.get("x-fixture-response"), "preserved");
      }
    }
  } finally {
    await router.close();
    await close(upstream);
    rmSync(directory, { recursive: true, force: true });
  }
});

test("透明转发：未知压缩历史保持原样，Router 自产摘要按标记恢复", async () => {
  const received = [];
  const upstream = http.createServer(async (request, response) => {
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    received.push(JSON.parse(Buffer.concat(chunks)));
    response.writeHead(200, { "Content-Type": "application/json" });
    response.end(JSON.stringify({ output: [{ type: "message", content: [{ type: "output_text", text: "summary" }] }] }));
  });
  const port = await listen(upstream);
  const router = await startRouter({
    WLB_BASE_URL: `http://127.0.0.1:${port}`, WLB_API_KEY: "test-wlb-key",
    SUPERGPT_BASE_URL: `http://127.0.0.1:${port}`, SUPERGPT_API_KEY: "test-supergpt-key",
  });
  const unknown = { type: "compaction", encrypted_content: "supplier-opaque-fixture", extra: true };
  const own = { type: "compaction", encrypted_content: "kcr1:" + Buffer.from("saved fixture summary").toString("base64") };
  const emptyMessage = { type: "message", role: "assistant", content: [{ type: "output_text", text: "  " }] };
  try {
    for (const provider of ["wlb", "supergpt"]) {
      writeFileSync(path.join(router.stateDir, "gpt-route.json"), JSON.stringify({ version: 1, route: provider }));
      for (const endpoint of ["responses", "responses/compact"]) {
        const response = await fetch(`http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/v1/${endpoint}`, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ model: "gpt-fixture", input: [unknown, own, emptyMessage] }),
        });
        assert.equal(response.status, 200, await response.text());
        const input = received.at(-1).input;
        assert.deepEqual(input[0], unknown);
        assert.match(input[1].content[0].text, /saved fixture summary/);
        assert.deepEqual(input[2], emptyMessage);
      }
    }
  } finally { await router.close(); await close(upstream); }
});

test("跨供应商连续历史：工具关联、reasoning、官方子代理与自产摘要回放", async () => {
  const received = [];
  const nativeReasoning = {
    type: "reasoning", encrypted_content: "gAAAAABpublic-native-shape-fixture", summary: [],
    content: [{ type: "reasoning_text", text: "public output-only fixture" }],
  };
  const call = { type: "function_call", call_id: "call_public", name: "read_fixture", arguments: "{}" };
  const wlbOutput = [
    { type: "reasoning", encrypted_content: "public-wlb-plaintext-fixture", summary: [] },
    { type: "message", role: "assistant", content: [{ type: "output_text", text: "public WLB reply" }] },
  ];
  const summary = "Public checkpoint: fixture code is CEDAR.";
  const upstream = (provider) => http.createServer(async (request, response) => {
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    const body = JSON.parse(Buffer.concat(chunks));
    received.push({ provider, body, authorization: request.headers.authorization });
    const unknownCompaction = body.input.some((item) => item.type === "compaction");
    const nativeOrphan = provider === "official" && body.input.some((item) =>
      item.type === "function_call_output" && !item.call_id);
    response.writeHead(unknownCompaction || nativeOrphan ? 400 : 200, { "Content-Type": "application/json" });
    if (unknownCompaction || nativeOrphan) {
      response.end(JSON.stringify({ error: { type: "fixture_rejection", code: "fixture_history_rejected", message: "Public fixture history rejected." } }));
      return;
    }
    const summarizing = body.input.at(-1)?.content?.[0]?.text?.includes("CONTEXT CHECKPOINT COMPACTION");
    const output = summarizing
      ? [{ type: "message", role: "assistant", content: [{ type: "output_text", text: summary }] }]
      : provider === "official" ? [nativeReasoning, call] : wlbOutput;
    response.end(JSON.stringify({ status: "completed", output }));
  });
  const official = upstream("official");
  const wlb = upstream("wlb");
  const supergpt = upstream("supergpt");
  const officialPort = await listen(official);
  const wlbPort = await listen(wlb);
  const supergptPort = await listen(supergpt);
  const router = await startRouter({
    CODEX_NATIVE_BASE_URL: `http://127.0.0.1:${officialPort}`,
    WLB_BASE_URL: `http://127.0.0.1:${wlbPort}`, WLB_API_KEY: "test-wlb-key",
    SUPERGPT_BASE_URL: `http://127.0.0.1:${supergptPort}`, SUPERGPT_API_KEY: "test-supergpt-key",
    CODEX_ROUTER_SESSIONS_PATH: "", CODEX_ROUTER_SESSION_INDEX: "",
  });
  const setMain = (provider) => writeFileSync(path.join(router.stateDir, "gpt-route.json"), JSON.stringify({ version: 1, route: provider }));
  const send = async (provider, input, subagent = false) => {
    const before = received.length;
    const response = await fetch(`http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/v1/responses`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json", Authorization: "Bearer test-official-key",
        ...(subagent ? { "X-OpenAI-Subagent": "true" } : {}),
      },
      body: JSON.stringify({ model: "gpt-fixture", stream: false, store: false, input }),
    });
    const payload = await response.json();
    assert.equal(received.length, before + 1, "one upstream request, without fallback or relay");
    assert.equal(received.at(-1).provider, provider);
    assert.equal(received.at(-1).authorization, `Bearer test-${provider}-key`);
    return { status: response.status, payload };
  };
  const user = { type: "message", role: "user", content: [{ type: "input_text", text: "Public fixture code is CEDAR." }] };
  const paired = { type: "function_call_output", call_id: "call_public", output: "public tool result" };
  const orphan = { type: "function_call_output", namespace: "agent", name: "snapshot", output: "public snapshot" };
  const folded = { type: "message", role: "user", content: [{ type: "input_text", text: "[孤立工具结果：agent.snapshot]\npublic snapshot" }] };
  try {
    const first = await send("official", [user]);
    assert.equal(first.status, 200);
    const history = [user, ...first.payload.output, paired, orphan];
    setMain("wlb");
    const second = await send("wlb", history);
    assert.equal(second.status, 200);
    assert.deepEqual(received.at(-1).body.input, [user, nativeReasoning, call, paired, folded]);
    history.push(...second.payload.output);
    const routedHistory = [user, nativeReasoning, call, paired, folded, ...second.payload.output];
    assert.equal((await send("wlb", history)).status, 200);
    assert.deepEqual(received.at(-1).body.input, routedHistory);

    setMain("supergpt");
    assert.equal((await send("supergpt", history)).status, 200);
    assert.deepEqual(received.at(-1).body.input, routedHistory);
    writeFileSync(path.join(router.stateDir, "subagent-route.json"), JSON.stringify({ version: 1, route: "wlb" }));
    assert.equal((await send("official", history, true)).status, 400, "the official upstream validates the orphan");
    assert.equal(JSON.parse(readFileSync(path.join(router.stateDir, "gpt-route.json"))).route, "supergpt");

    setMain("official");
    assert.equal((await send("official", history)).status, 400, "official path preserves the orphan for upstream validation");
    const { content, ...replayableShape } = nativeReasoning;
    const nativeHistory = [user, replayableShape, call, paired, orphan, second.payload.output[1]];
    assert.deepEqual(received.at(-1).body.input, nativeHistory);
    assert.equal((await send("official", history.filter((item) => item !== orphan))).status, 200);
    assert.deepEqual(received.at(-1).body.input, nativeHistory.filter((item) => item !== orphan));

    setMain("wlb");
    const compact = await send("wlb", [...history, { type: "compaction_trigger" }]);
    assert.equal(compact.status, 200);
    assert.equal(received.at(-1).body.stream, true);
    assert.deepEqual(received.at(-1).body.tools, []);
    assert.deepEqual(received.at(-1).body.input.slice(0, -1), routedHistory);
    assert.match(compact.payload.output[0].encrypted_content, /^kcr1:/);
    assert.equal(Buffer.from(compact.payload.output[0].encrypted_content.slice(5), "base64").toString("utf8"), summary);
    const replay = [...compact.payload.output, user];
    let restored;
    for (const provider of ["wlb", "supergpt", "official"]) {
      setMain(provider);
      assert.equal((await send(provider, replay)).status, 200);
      const actual = received.at(-1).body.input;
      assert.equal(actual[0].type, "message");
      assert.equal(actual[0].role, "user");
      assert.ok(actual[0].content[0].text.endsWith(summary));
      assert.deepEqual(actual[1], user);
      if (restored) assert.deepEqual(actual, restored);
      restored = actual;
    }
    const unknown = { type: "compaction", encrypted_content: "public-unknown-opaque-fixture" };
    for (const provider of ["supergpt", "official"]) {
      setMain(provider);
      const rejected = await send(provider, [unknown, user]);
      assert.equal(rejected.status, 400);
      assert.deepEqual(received.at(-1).body.input, [unknown, user]);
      assert.ok(rejected.payload.error);
      assert.equal(rejected.payload.output, undefined);
    }
  } finally {
    await router.close();
    await Promise.all([close(official), close(wlb), close(supergpt)]);
  }
});

test("重试安全：输出后、取消、预算耗尽及非重试状态停止，允许重试保持请求不变", async () => {
  const init = { method: "POST", body: Buffer.from('{"input":"public fixture"}') };
  for (const scenario of [
    { name: "recover", statuses: [503, 200], expected: 2 },
    { name: "retry-limit", statuses: [502, 502, 502], expected: 3 },
    { name: "already-relayed", statuses: [503], canRetry: false, expected: 1 },
    { name: "budget", statuses: [504], elapsed: 101, expected: 1 },
    { name: "rate-limit", statuses: [429], expected: 1 },
    { name: "origin-error", statuses: [500], expected: 1 },
  ]) {
    let attempts = 0;
    let canceled = 0;
    let clockReads = 0;
    const result = await fetchWithRetry("http://127.0.0.1/public-fixture", init, {
      retries: 2, backoffMs: 0, budgetMs: 100,
      now: () => clockReads++ === 0 ? 0 : (scenario.elapsed ?? 0),
      canRetry: () => scenario.canRetry !== false,
      fetchImpl: async (target, actual) => {
        assert.equal(target, "http://127.0.0.1/public-fixture");
        assert.strictEqual(actual, init);
        assert.equal(actual.body.toString(), '{"input":"public fixture"}');
        return { status: scenario.statuses[attempts++], body: { cancel: async () => { canceled++; } } };
      },
    });
    assert.equal(attempts, scenario.expected, scenario.name);
    assert.equal(result.retries, attempts - 1, scenario.name);
    assert.equal(result.response.status, scenario.statuses.at(-1), scenario.name);
    assert.equal(canceled, attempts - 1, scenario.name);
  }
  const controller = new AbortController();
  let attempts = 0;
  await assert.rejects(fetchWithRetry("http://127.0.0.1/public-fixture", init, {
    retries: 2, backoffMs: 0, budgetMs: 100, now: () => 0, signal: controller.signal,
    fetchImpl: async () => { attempts++; return new Response(null, { status: 503 }); },
    sleepImpl: async () => { controller.abort(); },
  }), { name: "AbortError" });
  assert.equal(attempts, 1);
});

test("透明转发：兼容项独立启停，错误保留结构并脱敏，零用量补偿需显式开启", async () => {
  const fixture = JSON.parse(readFileSync(path.join(root, "test/fixtures/responses-transparency.json")));
  const received = [];
  let fail = false;
  const secret = "sk-public-fixture-secret-123456";
  const upstream = http.createServer(async (request, response) => {
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    const body = JSON.parse(Buffer.concat(chunks));
    received.push({ url: request.url, body });
    response.writeHead(fail ? 422 : 200, { "Content-Type": "application/json", "Retry-After": "7" });
    if (fail) {
      response.end(JSON.stringify({ error: {
        type: "fixture_error", code: "fixture_code", param: "future_field", extra: { preserved: true },
        message: `fixture rejected; Authorization: Bearer ${secret}`,
      }, future_error_field: true, upstream_note: request.headers.authorization.slice(7) }).replaceAll("test-", "\\u0074est-"));
    } else if (body.input.at(-1)?.content?.[0]?.text?.includes("CONTEXT CHECKPOINT COMPACTION")) {
      response.end(JSON.stringify({ status: "completed", output: [{ type: "message", content: [{ type: "output_text", text: "fixture summary" }] }] }));
    } else response.end(fixture.json_response);
  });
  const port = await listen(upstream);
  const directory = mkdtempSync(path.join(os.tmpdir(), "codex-router-compatibility-"));
  const flags = ["orphanToolOutputs", "omitClientMetadata", "summarizeCompaction", "estimateZeroInputTokens", "translateErrors", "omitReasoningParameters"];
  const disabled = Object.fromEntries(flags.map((name) => [name, false]));
  try {
    for (const flag of [...flags, "disabled", "estimate-kill-switch"]) {
      const compatibility = flag === "disabled" ? disabled : { [flag === "estimate-kill-switch" ? "estimateZeroInputTokens" : flag]: true };
      const router = await startRouter({
        MODEL_ROUTER_REGISTRY: writeCompatibilityRegistry(directory, compatibility),
        WLB_BASE_URL: `http://127.0.0.1:${port}/v1`, WLB_API_KEY: "test-wlb-key",
        SUPERGPT_BASE_URL: `http://127.0.0.1:${port}/v1`, SUPERGPT_API_KEY: "test-supergpt-key",
        CODEX_ROUTER_ZERO_INPUT_ESTIMATE: flag === "estimate-kill-switch" ? "0" : "1",
      });
      try {
        assert.equal(router.stderr().includes("keyless reasoning migration"), false);
        for (const provider of ["wlb", "supergpt"]) {
          writeFileSync(path.join(router.stateDir, "gpt-route.json"), JSON.stringify({ version: 1, route: provider }));
          const payload = structuredClone(fixture.request);
          payload.reasoning_effort = "high";
          payload.instructions = "public fixture ".repeat(500);
          const send = (endpoint = "responses") => fetch(`http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/v1/${endpoint}?fixture=compatibility`, {
            method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
          });
          fail = false;
          const normal = await send();
          assert.equal(normal.status, 200);
          const result = await normal.json();
          const expected = structuredClone(payload);
          if (compatibility.orphanToolOutputs) {
            expected.input[6] = { type: "message", role: "user", content: [{ type: "input_text", text: '[孤立工具结果：agent.snapshot]\n{"text":"public fixture"}' }] };
          }
          if (compatibility.omitClientMetadata) delete expected.client_metadata;
          if (compatibility.omitReasoningParameters) {
            delete expected.reasoning;
            delete expected.reasoning_effort;
          }
          assert.deepEqual(received.at(-1).body, expected, `${provider}/${flag}`);
          assert.equal(result.usage.input_tokens > 0, flag === "estimateZeroInputTokens", flag);

          if (compatibility.summarizeCompaction) {
            const compact = await send("responses/compact");
            assert.equal(compact.status, 200, await compact.text());
            assert.equal(received.at(-1).url, "/v1/responses?fixture=compatibility");
            assert.equal(received.at(-1).body.stream, true);
            assert.deepEqual(received.at(-1).body.client_metadata, payload.client_metadata);
            assert.equal(received.at(-1).body.previous_response_id, undefined);
          }

          fail = true;
          const failed = await send();
          const errorText = await failed.text();
          const error = JSON.parse(errorText);
          assert.equal(failed.status, 422);
          assert.equal(failed.headers.get("retry-after"), "7");
          assert.equal(errorText.includes(secret), false);
          assert.equal(errorText.includes(`test-${provider}-key`), false);
          assert.equal(router.stderr().includes(secret), false);
          if (compatibility.translateErrors) assert.equal(error.error.code, "422");
          else {
            assert.equal(error.error.type, "fixture_error");
            assert.equal(error.error.code, "fixture_code");
            assert.equal(error.error.param, "future_field");
            assert.deepEqual(error.error.extra, { preserved: true });
            assert.equal(error.future_error_field, true);
            assert.equal(error.upstream_note, "[REDACTED]");
          }
        }
      } finally { await router.close(); }
    }
  } finally { await close(upstream); rmSync(directory, { recursive: true, force: true }); }
});

test("透明转发：原生 compact 拒绝失败、不完整、空和超限结果", async () => {
  let body = "{}";
  const upstream = http.createServer(async (request, response) => {
    for await (const _ of request) {}
    response.writeHead(200, { "Content-Type": "application/json" });
    response.end(body);
  });
  const port = await listen(upstream);
  const directory = mkdtempSync(path.join(os.tmpdir(), "codex-router-native-compact-"));
  const router = await startRouter({
    MODEL_ROUTER_REGISTRY: writeCompatibilityRegistry(directory),
    WLB_BASE_URL: `http://127.0.0.1:${port}`, WLB_API_KEY: "test-wlb-key",
  });
  writeFileSync(path.join(router.stateDir, "gpt-route.json"), JSON.stringify({ version: 1, route: "wlb" }));
  const output = [{ type: "compaction", encrypted_content: "fixture-ciphertext" }];
  try {
    for (const endpoint of ["responses/compact", "responses"]) {
      for (const invalid of [
        "{}", "not JSON", '{"output":[]}',
        JSON.stringify({ status: "failed", output }), JSON.stringify({ status: "incomplete", output }),
        JSON.stringify({ output: [{ type: "compaction", encrypted_content: " " }] }),
        '{"error":{"message":"Bearer sk-public-native-compact-secret-123456"}}',
        'event: response.failed\ndata: {"type":"response.failed","response":{"status":"failed"}}\n\n',
      ]) {
        body = invalid;
        const response = await fetch(`http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/${endpoint}`, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ model: "gpt-fixture", input: endpoint === "responses" ? [{ type: "compaction_trigger" }] : [] }),
        });
        const text = await response.text();
        assert.equal(response.status, 502, invalid);
        const result = JSON.parse(text);
        assert.ok(result.error);
        assert.equal(result.output, undefined);
        assert.equal(text.includes("sk-public-native-compact-secret-123456"), false);
      }
    }
    body = "x".repeat(33 * 1024 * 1024);
    const oversized = await fetch(`http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/responses/compact`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ model: "gpt-fixture", input: [] }),
    });
    assert.equal(oversized.status, 502);
    assert.equal((await oversized.json()).output, undefined);
  } finally { await router.close(); await close(upstream); rmSync(directory, { recursive: true, force: true }); }
});

test("原生 v2：分片多行 SSE 保持原字节，失败终态不会交付压缩历史", async () => {
  const output = [{ type: "compaction", encrypted_content: "public-v2-fixture" }];
  const completed = `event: response.completed\r\ndata: {"type":"response.completed",\r\ndata: "response":${JSON.stringify({ status: "completed", output })}}\r\n\r\n`;
  const lateError = `event: error\ndata: ${JSON.stringify({ type: "error", error: { type: "fixture_error", message: "test-wlb-key" } })}\n\n`;
  let bytes;
  const received = [];
  const upstream = http.createServer(async (request, response) => {
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    received.push({ url: request.url, body: JSON.parse(Buffer.concat(chunks)) });
    response.writeHead(200, { "Content-Type": "text/event-stream" });
    for (let offset = 0; offset < bytes.length; offset += 7) {
      response.write(bytes.subarray(offset, offset + 7));
      await new Promise((resolve) => setImmediate(resolve));
    }
    response.end();
  });
  const port = await listen(upstream);
  const directory = mkdtempSync(path.join(os.tmpdir(), "codex-router-v2-sse-"));
  const router = await startRouter({
    MODEL_ROUTER_REGISTRY: writeCompatibilityRegistry(directory, { summarizeCompaction: false }),
    WLB_BASE_URL: `http://127.0.0.1:${port}`, WLB_API_KEY: "test-wlb-key",
    CODEX_ROUTER_NATIVE_RETRIES: "0", CODEX_NATIVE_BASE_URL: "http://127.0.0.1:1",
    CODEX_ROUTER_SESSIONS_PATH: "", CODEX_ROUTER_SESSION_INDEX: "",
  });
  writeFileSync(path.join(router.stateDir, "gpt-route.json"), JSON.stringify({ version: 1, route: "wlb" }));
  const payload = { model: "gpt-v2-fixture", input: [{ role: "user", content: "公开合成事实" }, { type: "compaction_trigger" }], stream: true, store: false, max_output_tokens: 64 };
  try {
    const cases = [
      { name: "success", body: `: 公开合成注释\r\n\r\n${completed}data: [DONE]\n\n`, status: 200 },
      { name: "progress-and-duplicate-completed", body: 'data: {"type":"response.created","response":{"status":"in_progress"}}\n\ndata: {"type":"response.in_progress","response":{"status":"in_progress"}}\n\ndata: {"type":"response.compaction.compacting"}\n\n' + completed + completed, status: 200 },
      { name: "completed-then-error", body: completed + lateError, status: 502 },
      { name: "failed", body: `data: ${JSON.stringify({ type: "response.failed", response: { status: "failed", output } })}\n\n`, status: 502 },
      { name: "incomplete", body: `data: ${JSON.stringify({ type: "response.incomplete", response: { status: "incomplete", output } })}\n\n`, status: 502 },
      { name: "empty", body: 'data: {"type":"response.completed","response":{"status":"completed","output":[]}}\n\n', status: 502 },
    ];
    for (const type of ["response.failed", "response.incomplete", "response.cancelled"]) {
      // 终态事件类型本身即代表失败，缺少 status 也不能被后续成功覆盖。
      const failed = `data: ${JSON.stringify({ type, response: { output } })}\n\n`;
      cases.push({ name: `${type}-then-completed`, body: failed + completed, status: 502 });
      cases.push({ name: `completed-then-${type}`, body: completed + failed, status: 502 });
    }
    for (const status of ["failed", "incomplete", "cancelled", "in_progress"]) {
      const invalid = `data: ${JSON.stringify({ type: "response.completed", response: { status, output } })}\n\n`;
      cases.push({ name: `${status}-then-completed`, body: invalid + completed, status: 502 });
      cases.push({ name: `completed-then-${status}`, body: completed + invalid, status: 502 });
    }
    const headerFailures = [
      { name: "event-error", body: '\uFEFFevent:error\r\ndata: {"message":"test-wlb-key"}\r\n\r\n' },
      { name: "event-error-invalid-json", body: 'event: error\ndata: not JSON test-wlb-key\n\n' },
      { name: "event-error-without-data", body: 'event: error\n\n' },
      { name: "event-error-data-completed", body: `event: error\ndata: ${JSON.stringify({ type: "response.completed", response: { status: "completed", output } })}\n\n` },
      { name: "event-completed-data-error", body: 'event: response.completed\ndata: {"type":"error","message":"test-wlb-key"}\n\n' },
    ];
    for (const type of ["response.failed", "response.incomplete", "response.cancelled"]) {
      headerFailures.push({ name: `event-${type}`, body: `event:${type}\rdata: ${JSON.stringify({ response: { output } })}\r\r` });
    }
    for (const failed of headerFailures) {
      cases.push({ name: `${failed.name}-then-completed`, body: failed.body + completed, status: 502 });
      cases.push({ name: `completed-then-${failed.name}`, body: completed + failed.body, status: 502 });
    }
    cases.push({
      name: "event-only-progress-and-completed",
      body: '\uFEFFevent:response.created\r\ndata: {"response":{"status":"in_progress"}}\r\n\r\nevent: response.compaction.compacting\ndata: {}\n\n' +
        `event: response.completed\r\ndata: {"response":\r\ndata: ${JSON.stringify({ status: "completed", output })}}\r\n\r\n`,
      status: 200,
    });
    for (const scenario of cases) {
      bytes = Buffer.from(scenario.body);
      const before = received.length;
      const response = await fetch(`http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/v1/responses?fixture=native-v2`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
      });
      const actual = Buffer.from(await response.arrayBuffer());
      assert.equal(response.status, scenario.status, scenario.name);
      assert.equal(received.length, before + 1, "失败不会重试或发起回放");
      assert.equal(received.at(-1).url, "/responses?fixture=native-v2");
      assert.deepEqual(received.at(-1).body, payload);
      if (scenario.status === 200) assert.deepEqual(actual, bytes);
      else {
        const result = JSON.parse(actual);
        assert.ok(result.error, scenario.name);
        assert.equal(result.output, undefined);
        assert.equal(actual.includes(Buffer.from("public-v2-fixture")), false);
        assert.equal(actual.includes(Buffer.from("test-wlb-key")), false);
      }
    }
  } finally { await router.close(); await close(upstream); rmSync(directory, { recursive: true, force: true }); }
});

test("原生 v2：独立验证 32 MiB 响应和 8 MiB SSE 事件边界", async () => {
  const output = [{ type: "compaction", encrypted_content: "public-v2-fixture" }];
  const completed = `data: ${JSON.stringify({ type: "response.completed", response: { status: "completed", output } })}\n\n`;
  let bytes;
  let contentType;
  let requests = 0;
  const upstream = http.createServer(async (request, response) => {
    for await (const _ of request) {}
    requests += 1;
    response.writeHead(200, { "Content-Type": contentType });
    response.end(bytes);
  });
  const port = await listen(upstream);
  const directory = mkdtempSync(path.join(os.tmpdir(), "codex-router-v2-bounds-"));
  const router = await startRouter({
    MODEL_ROUTER_REGISTRY: writeCompatibilityRegistry(directory, { summarizeCompaction: false }),
    WLB_BASE_URL: `http://127.0.0.1:${port}`, WLB_API_KEY: "test-wlb-key",
    CODEX_ROUTER_NATIVE_RETRIES: "0", CODEX_NATIVE_BASE_URL: "http://127.0.0.1:1",
    CODEX_ROUTER_SESSIONS_PATH: "", CODEX_ROUTER_SESSION_INDEX: "",
  });
  writeFileSync(path.join(router.stateDir, "gpt-route.json"), JSON.stringify({ version: 1, route: "wlb" }));
  try {
    for (const limit of ["response", "event"]) {
      contentType = limit === "response" ? "application/json" : "text/event-stream";
      // 合法成功尾部保证拒绝来自限读，超大 SSE 注释之后也不能恢复交付历史。
      bytes = limit === "response"
        ? Buffer.concat([Buffer.alloc(32 * 1024 * 1024 + 1, 0x20), Buffer.from(JSON.stringify({ status: "completed", output }))])
        : Buffer.concat([Buffer.from(": "), Buffer.alloc(8 * 1024 * 1024, 0x78), Buffer.from("\n\n" + completed)]);
      const before = requests;
      const response = await fetch(`http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/responses`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ model: "gpt-v2-fixture", input: [{ type: "compaction_trigger" }], stream: true, store: false }),
      });
      const result = await response.json();
      assert.equal(response.status, 502, limit);
      assert.ok(result.error, limit);
      assert.equal(result.output, undefined);
      assert.equal(requests, before + 1, "超限不会重试或发起回放");
    }
  } finally { await router.close(); await close(upstream); rmSync(directory, { recursive: true, force: true }); }
});

test("原生 v2：error 后的 completed 不得覆盖先前失败并交付压缩历史", async () => {
  const output = [{ type: "compaction", encrypted_content: "public-v2-fixture" }];
  const error = 'event: error\ndata: {"type":"error","error":{"type":"fixture_error","message":"public failure"}}\n\n';
  const completed = `event: response.completed\ndata: ${JSON.stringify({ type: "response.completed", response: { status: "completed", output } })}\n\n`;
  const upstream = http.createServer(async (request, response) => {
    for await (const _ of request) {}
    response.writeHead(200, { "Content-Type": "text/event-stream" });
    response.end(error + completed);
  });
  const port = await listen(upstream);
  const directory = mkdtempSync(path.join(os.tmpdir(), "codex-router-v2-terminal-error-"));
  const router = await startRouter({
    MODEL_ROUTER_REGISTRY: writeCompatibilityRegistry(directory, { summarizeCompaction: false }),
    WLB_BASE_URL: `http://127.0.0.1:${port}`, WLB_API_KEY: "test-wlb-key",
    CODEX_ROUTER_NATIVE_RETRIES: "0", CODEX_NATIVE_BASE_URL: "http://127.0.0.1:1",
    CODEX_ROUTER_SESSIONS_PATH: "", CODEX_ROUTER_SESSION_INDEX: "",
  });
  writeFileSync(path.join(router.stateDir, "gpt-route.json"), JSON.stringify({ version: 1, route: "wlb" }));
  try {
    const response = await fetch(`http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/responses`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ model: "gpt-v2-fixture", input: [{ type: "compaction_trigger" }], stream: true, store: false }),
    });
    const text = await response.text();
    assert.equal(response.status, 502, "上游已报告 error，后续 completed 不能解除失败状态");
    assert.equal(JSON.parse(text).output, undefined);
    assert.equal(text.includes("public-v2-fixture"), false);
  } finally { await router.close(); await close(upstream); rmSync(directory, { recursive: true, force: true }); }
});

test("压缩 SSE：摘要的失败状态不可被完成覆盖，正常完成保留替换历史", async () => {
  const summary = "public completed summary";
  const output = [{ type: "message", role: "assistant", content: [{ type: "output_text", text: summary }] }];
  const error = { type: "fixture_error", code: "fixture_failure", message: "test-summary-key" };
  const completed = `data: ${JSON.stringify({ type: "response.completed", response: { status: "completed", output } })}\n\n`;
  const errorEvent = `data: ${JSON.stringify({ type: "error", error })}\n\n`;
  let body;
  let contentType;
  const received = [];
  const upstream = http.createServer(async (request, response) => {
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    received.push(JSON.parse(Buffer.concat(chunks)));
    response.writeHead(200, { "Content-Type": contentType });
    response.end(body);
  });
  const port = await listen(upstream);
  const directory = mkdtempSync(path.join(os.tmpdir(), "codex-router-summary-terminal-"));
  const router = await startRouter({
    MODEL_ROUTER_REGISTRY: writeCompatibilityRegistry(directory, { summarizeCompaction: true }),
    SUPERGPT_BASE_URL: `http://127.0.0.1:${port}`, SUPERGPT_API_KEY: "test-summary-key",
    CODEX_ROUTER_NATIVE_RETRIES: "0", CODEX_NATIVE_BASE_URL: "http://127.0.0.1:1",
    CODEX_ROUTER_SESSIONS_PATH: "", CODEX_ROUTER_SESSION_INDEX: "",
  });
  writeFileSync(path.join(router.stateDir, "gpt-route.json"), JSON.stringify({ version: 1, route: "supergpt" }));
  try {
    const cases = [
      { name: "progress-and-completed", body: 'data: {"type":"response.created","response":{"status":"in_progress"}}\n\n: keepalive\n\ndata: {"type":"response.compaction.compacting"}\n\n' + completed + completed, status: 200 },
      { name: "error-then-completed", body: errorEvent + completed, status: 502, error: true },
      { name: "completed-then-error", body: completed + errorEvent, status: 502, error: true },
      { name: "nested-error-then-completed", body: `data: ${JSON.stringify({ type: "response.completed", response: { status: "completed", error, output } })}\n\n` + completed, status: 502, error: true },
      { name: "json-error", body: JSON.stringify({ error, output }), status: 502, error: true, json: true },
      { name: "json-success", body: JSON.stringify({ status: "completed", output }), status: 200, json: true },
    ];
    for (const status of ["failed", "incomplete", "cancelled"]) {
      const failed = `data: ${JSON.stringify({ type: `response.${status}`, response: { status, output } })}\n\n`;
      cases.push({ name: `${status}-then-completed`, body: failed + completed, status: 502 });
      cases.push({ name: `completed-then-${status}`, body: completed + failed, status: 502 });
    }
    const headerFailures = [
      { name: "event-error", body: '\uFEFFevent:error\r\ndata: {"message":"test-summary-key"}\r\n\r\n' },
      { name: "event-error-invalid-json", body: 'event: error\ndata: not JSON test-summary-key\n\n' },
      { name: "event-error-data-completed", body: `event: error\ndata: ${JSON.stringify({ type: "response.completed", response: { status: "completed", output } })}\n\n` },
      { name: "event-completed-data-error", body: `event: response.completed\ndata: ${JSON.stringify({ type: "error", error })}\n\n` },
    ];
    for (const type of ["response.failed", "response.incomplete", "response.cancelled"]) {
      headerFailures.push({ name: `event-${type}`, body: `event:${type}\rdata: ${JSON.stringify({ response: { output } })}\r\r` });
    }
    for (const failed of headerFailures) {
      cases.push({ name: `${failed.name}-then-completed`, body: failed.body + completed, status: 502 });
      cases.push({ name: `completed-then-${failed.name}`, body: completed + failed.body, status: 502 });
    }
    cases.push({
      name: "event-only-progress-and-completed",
      body: '\uFEFFevent:response.created\r\ndata: {"response":{"status":"in_progress"}}\r\n\r\nevent: response.in_progress\ndata: {}\n\n' +
        `event: response.completed\r\ndata: {"response":\r\ndata: ${JSON.stringify({ status: "completed", output })}}\r\n\r\n`,
      status: 200,
    });
    for (const v2 of [false, true]) {
      for (const scenario of cases) {
        body = scenario.body;
        contentType = scenario.json ? "application/json" : "text/event-stream";
        const input = [{ role: "user", content: "public fixture" }];
        if (v2) input.push({ type: "compaction_trigger" });
        const before = received.length;
        const response = await fetch(`http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/responses${v2 ? "" : "/compact"}`, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ model: "gpt-summary-fixture", stream: false, store: false, input }),
        });
        const text = await response.text();
        const label = `${v2 ? "v2" : "v1"}/${scenario.name}`;
        assert.equal(response.status, scenario.status, label);
        assert.equal(received.length, before + 1, "摘要失败不会重试或回放");
        assert.equal(received.at(-1).stream, true);
        assert.equal(received.at(-1).input.some((item) => item.type === "compaction_trigger"), false);
        assert.equal(text.includes("test-summary-key"), false, label);
        assert.equal(router.stderr().includes("test-summary-key"), false, label);
        if (scenario.status === 200) {
          assert.ok(text.includes(v2 ? "kcr1:" + Buffer.from(summary).toString("base64") : summary), label);
        } else {
          const result = JSON.parse(text);
          assert.ok(result.error, label);
          assert.equal(result.output, undefined, label);
          assert.equal(text.includes(summary), false, label);
          assert.equal(text.includes("kcr1:"), false, label);
          if (scenario.error) {
            assert.equal(result.error.type, error.type, label);
            assert.equal(result.error.code, error.code, label);
          }
        }
      }
    }
  } finally { await router.close(); await close(upstream); rmSync(directory, { recursive: true, force: true }); }
});

test("透明转发：注册表验证兼容项名称与 boolean 类型", () => {
  const directory = mkdtempSync(path.join(os.tmpdir(), "codex-router-compatibility-schema-"));
  try {
    for (const [compatibility, valid] of [
      [undefined, true], [{}, true], [{ orphanToolOutputs: true, translateErrors: false }, true],
      [{ relayAgentPayloads: true }, true], [{ relayAgentPayloads: false }, true], [{ relayAgentPayloads: "true" }, false],
      [{ omitReasoningParameters: true }, true], [{ omitReasoningParameters: false }, true],
      [null, false], [[], false], [true, false], [{ orphanToolOutputs: "true" }, false],
      [{ omitReasoningParameters: "true" }, false], [{ omitReasoningParameters: null }, false], [{ omitReasoningParameters: 1 }, false],
      [{ estimateZeroInputTokens: 1 }, false], [{ unknownFlag: true }, false],
    ]) {
      const registryPath = writeCompatibilityRegistry(directory, compatibility);
      const check = "import { PROVIDERS } from './src/model-registry.mjs'; for (const p of PROVIDERS.values()) if (Object.hasOwn(p.compatibility ?? {}, 'relayAgentPayloads')) throw Error('retired flag still present')";
      const result = spawnSync(process.execPath, ["--input-type=module", "-e", check], {
        cwd: root, encoding: "utf8", windowsHide: true,
        env: { ...process.env, MODEL_ROUTER_REGISTRY: registryPath },
      });
      assert.equal(result.status, valid ? 0 : 1, JSON.stringify(compatibility));
      if (!valid) assert.match(result.stderr, /compatibility/);
    }
  } finally { rmSync(directory, { recursive: true, force: true }); }
});

test("原生 GPT 子代理固定官方，主代理路由、模型目录和错误边界保持不变", async () => {
  const received = [];
  const receivedUrls = [];
  const catalog = { models: [{ slug: "gpt-new-model", context_window: 123456, future_capability: true }] };
  const upstream = (provider) => http.createServer(async (request, response) => {
    if (request.method === "GET") {
      received.push({ provider, url: request.url, authorization: request.headers.authorization });
      response.writeHead(200, { "Content-Type": "application/json" });
      response.end(JSON.stringify(catalog));
      return;
    }
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    const body = JSON.parse(Buffer.concat(chunks).toString("utf8"));
    receivedUrls.push(request.url);
    received.push({ provider, model: body.model, authorization: request.headers.authorization });
    if (provider === "wlb" && body.model === "gpt-unsupported") {
      response.writeHead(404, { "Content-Type": "application/json" });
      response.end(JSON.stringify({ error: { message: "Model not supported" } }));
      return;
    }
    response.writeHead(200, { "Content-Type": "application/json" });
    response.end(JSON.stringify({
      output: [{ type: "message", role: "assistant", content: [{ type: "output_text", text: "摘要" }] }],
      usage: { input_tokens: 5, output_tokens: 2 },
    }));
  });
  const official = upstream("official");
  const wlb = upstream("wlb");
  const officialPort = await listen(official);
  const wlbPort = await listen(wlb);
  const router = await startRouter({
    CODEX_NATIVE_BASE_URL: `http://127.0.0.1:${officialPort}`,
    WLB_BASE_URL: `http://127.0.0.1:${wlbPort}`,
    WLB_API_KEY: "test-wlb-key",
    CODEX_ROUTER_SESSIONS_PATH: "",
    CODEX_ROUTER_SESSION_INDEX: "",
  });
  const cli = (...args) => {
    const extraEnv = args.at(-1) && typeof args.at(-1) === "object" ? args.pop() : {};
    return spawnSync(process.execPath, [path.join(root, "src/gpt-route.mjs"), ...args], {
      encoding: "utf8",
      env: { ...process.env, CODEX_HOME: router.stateDir, MODEL_ROUTER_STATE_DIR: router.stateDir, WLB_API_KEY: "test-wlb-key", ...extraEnv },
    });
  };
  const request = async (model, endpoint = "responses", headers = {}, input = [{ role: "user", content: "你好" }]) => {
    const response = await fetch(`http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/v1/${endpoint}`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: "Bearer test-official-key", ...headers },
      body: JSON.stringify({ model, input, stream: false }),
    });
    return { status: response.status, body: await response.json() };
  };
  try {
    assert.match(cli("status").stdout, /official/);
    assert.equal((await request("gpt-5.6-sol")).status, 200);
    assert.equal(received.at(-1).provider, "official");
    assert.equal(received.at(-1).authorization, "Bearer test-official-key");
    assert.equal(cli("wlb", { WLB_API_KEY: "" }).status, 1);
    assert.match(cli("status").stdout, /official/);
    const switched = cli("wlb");
    assert.equal(switched.status, 0, switched.stderr);
    const models = await fetch(`http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/v1/models?client_version=test`, {
      headers: { Authorization: "Bearer test-official-key" },
    });
    assert.equal(models.status, 200);
    assert.deepEqual(await models.json(), catalog);
    assert.deepEqual(received.at(-1), { provider: "official", url: "/models?client_version=test", authorization: "Bearer test-official-key" });
    for (const model of ["gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna", "gpt-6-astra", "gpt-new-model"]) {
      assert.equal((await request(model)).status, 200);
      assert.deepEqual(received.at(-1), { provider: "wlb", model, authorization: "Bearer test-wlb-key" });
    }
    assert.equal((await request("gpt-new-model", "responses/compact")).status, 200);
    assert.equal(received.at(-1).provider, "wlb");
    assert.equal(received.at(-1).model, "gpt-new-model");
    const legacyPath = path.join(router.stateDir, "subagent-route.json");
    const legacyState = JSON.stringify({ version: 1, route: "wlb", revision: "legacy-fixture" });
    writeFileSync(legacyPath, legacyState);
    const childStatus = cli("subagent", "status");
    assert.equal(childStatus.status, 0, childStatus.stderr);
    assert.match(childStatus.stdout, /official/);
    for (const choice of ["official", "wlb", "supergpt", "auto"]) {
      const result = cli("subagent", choice);
      assert.notEqual(result.status, 0);
      assert.match(result.stderr, /退役|retired/i);
    }
    assert.equal(readFileSync(legacyPath, "utf8"), legacyState);
    assert.equal((await request("gpt-new-model", "responses", { "x-openai-subagent": "true" })).status, 200);
    assert.equal(received.at(-1).provider, "official");
    const compactV2Input = [{ role: "user", content: "你好" }, { type: "compaction_trigger" }];
    const endpoints = [["responses", undefined], ["responses/compact", undefined], ["responses", compactV2Input]];
    const parentId = "00000000-0000-4000-8000-000000000001";
    const childId = "00000000-0000-4000-8000-000000000002";
    const markers = [
      { "x-openai-subagent": "true" },
      { "x-openai-subagent": "reviewer" },
      { "x-codex-parent-thread-id": parentId },
      { "x-openai-subagent": "false", "x-codex-parent-thread-id": parentId },
    ];
    for (const [endpoint, input] of endpoints) {
      assert.equal((await request("gpt-new-model", endpoint, {}, input)).status, 200);
      assert.deepEqual(received.at(-1), { provider: "wlb", model: "gpt-new-model", authorization: "Bearer test-wlb-key" });
      for (const marker of markers) {
        assert.equal((await request("gpt-new-model", endpoint, marker, input)).status, 200);
        assert.deepEqual(received.at(-1), { provider: "official", model: "gpt-new-model", authorization: "Bearer test-official-key" });
        assert.equal(receivedUrls.at(-1), `/${endpoint}`);
      }
    }
    for (const headers of [
      { "x-openai-subagent": "" },
      { "x-openai-subagent": " false " },
      { "x-openai-subagent": "0" },
      { "x-openai-subagent": "FALSE", "x-codex-parent-thread-id": "invalid" },
    ]) {
      assert.equal((await request("gpt-new-model", "responses", headers, [{ role: "user", content: "subagent thread_spawn" }])).status, 200);
      assert.equal(received.at(-1).provider, "wlb");
    }
    const beforeUnknownEndpoint = received.length;
    assert.equal((await request("gpt-new-model", "responses/compact/v2", markers[0])).status, 404);
    assert.equal(received.length, beforeUnknownEndpoint);
    const rolloutHeaders = { "thread-id": childId };
    // 同一线程先缺文件，再出现空/未写完首行，最后才写入可识别的子代理元数据。
    assert.equal((await request("gpt-new-model", "responses", rolloutHeaders)).status, 200);
    assert.equal(received.at(-1).provider, "wlb");
    const sessionsPath = path.join(router.stateDir, "sessions");
    mkdirSync(sessionsPath, { recursive: true });
    const rolloutPath = path.join(sessionsPath, `rollout-test-${childId}.jsonl`);
    for (const partial of ["", '{"payload":']) {
      writeFileSync(rolloutPath, partial);
      assert.equal((await request("gpt-new-model", "responses", rolloutHeaders)).status, 200);
      assert.equal(received.at(-1).provider, "wlb");
    }
    writeFileSync(rolloutPath, `${JSON.stringify({ type: "session_meta", payload: { id: childId, source: { subagent: { thread_spawn: { parent_thread_id: parentId } } } } })}\n`);
    for (const [endpoint, input] of endpoints) {
      assert.equal((await request("gpt-new-model", endpoint, rolloutHeaders, input)).status, 200);
      assert.deepEqual(received.at(-1), { provider: "official", model: "gpt-new-model", authorization: "Bearer test-official-key" });
    }
    assert.equal((await request("gpt-new-model", "responses", { ...rolloutHeaders, "x-openai-subagent": "0" })).status, 200);
    assert.equal(received.at(-1).provider, "official");
    const beforeUnsupported = received.length;
    assert.equal((await request("gpt-unsupported")).status, 404);
    assert.equal(received.length, beforeUnsupported + 1);
    assert.equal(received.at(-1).provider, "wlb");
    const beforeFailure = received.length;
    writeFileSync(path.join(router.stateDir, "gpt-route.json"), "broken");
    assert.equal((await request("gpt-5.6-sol")).status, 503);
    assert.equal(received.length, beforeFailure);
    for (const marker of [...markers, rolloutHeaders]) {
      assert.equal((await request("gpt-5.6-sol", "responses", marker)).status, 200);
      assert.deepEqual(received.at(-1), { provider: "official", model: "gpt-5.6-sol", authorization: "Bearer test-official-key" });
    }
    assert.equal(cli("official").status, 0);
    assert.equal((await request("gpt-unregistered")).status, 200);
    assert.equal(received.at(-1).provider, "official");
    assert.equal((await request("wlb-relay/gpt-5.6-sol")).status, 200);
    assert.equal(received.at(-1).provider, "wlb");
    const beforeExplicitChild = received.length;
    const explicitChild = await request("wlb-relay/gpt-5.6-sol", "responses", markers[0]);
    assert.equal(explicitChild.status, 409);
    assert.equal(explicitChild.body.error.type, "official_route_required");
    assert.equal(received.length, beforeExplicitChild);
    assert.equal(cli("invalid").status, 2);
    assert.notEqual(cli("subagent", "invalid").status, 0);
    assert.match(cli("status").stdout, /official/);
  } finally {
    await router.close();
    await close(official);
    await close(wlb);
  }
});

test("退役的 Pi 入口先校验本地身份，所有方法与子路径均在本地返回 410", async () => {
  let upstreamCalls = 0;
  const upstream = http.createServer((request, response) => {
    upstreamCalls++;
    request.resume();
    response.writeHead(500);
    response.end();
  });
  const base = `http://127.0.0.1:${await listen(upstream)}`;
  const router = await startRouter({
    CODEX_NATIVE_BASE_URL: base, PI_NATIVE_BASE_URL: base, CODEX_ROUTER_GPT_USAGE_URL: base + "/quota",
    WLB_BASE_URL: base, WLB_API_KEY: "test-wlb-key", SUPERGPT_BASE_URL: base, SUPERGPT_API_KEY: "test-supergpt-key",
  });
  try {
    writeFileSync(path.join(router.stateDir, "pi-route.json"), JSON.stringify({ version: 1, route: "wlb" }));
    writeFileSync(path.join(router.stateDir, "gpt-route.json"), JSON.stringify({ version: 1, route: "auto" }));
    const origin = `http://127.0.0.1:${router.routerPort}`;
    const auth = `${origin}/_codex-router/${callerKey}`;
    for (const [method, endpoint] of [
      ["GET", "/pi"], ["GET", "/pi/"], ["GET", "/pi/health"], ["GET", "/pi/v1/health"],
      ["GET", "/pi/models"], ["GET", "/pi/v1/models?client_version=fixture"],
      ["POST", "/pi/responses"], ["POST", "/pi/v1/responses"], ["POST", "/pi/responses/compact"], ["POST", "/pi/v1/responses/compact"],
      ["POST", "/pi/v1/images/generations"], ["POST", "/pi/v1/alpha/search"],
      ["POST", "/pi/unrecognized"], ["OPTIONS", "/pi/v1/responses"], ["DELETE", "/pi/unrecognized"],
    ]) {
      const result = await fetch(auth + endpoint, {
        method, headers: { Authorization: "Bearer fixture-token", "Content-Type": "application/json" },
        body: method === "POST" ? JSON.stringify({ model: "gpt-fixture", input: "fixture" }) : undefined,
      });
      assert.equal(result.status, 410, `${method} ${endpoint}`);
      assert.equal((await result.json()).error.type, "pi_route_retired");
    }
    for (const url of [origin + "/pi/v1/models", origin + "/_codex-router/wrong-key/pi/health"]) {
      const result = await fetch(url);
      assert.equal(result.status, 401);
      assert.equal((await result.json()).error.type, "authentication_error");
    }
    assert.equal((await fetch(auth + "/pi-test")).status, 404, "only the exact Pi namespace is retired");
    assert.equal(upstreamCalls, 0);
    assert.equal(existsSync(path.join(router.stateDir, "auto-route-status.json")), false);
  } finally {
    await router.close();
    await close(upstream);
  }
});

test("zstd 请求解压覆盖官方及第三方入口，并提前拒绝超大帧", async () => {
  const received = [];
  const upstream = http.createServer(async (request, response) => {
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    received.push(JSON.parse(Buffer.concat(chunks).toString("utf8")));
    response.writeHead(200, { "Content-Type": "application/json" });
    response.end(JSON.stringify({ output: [], usage: { input_tokens: 1, output_tokens: 0 } }));
  });
  const port = await listen(upstream);
  const router = await startRouter({
    CODEX_NATIVE_BASE_URL: `http://127.0.0.1:${port}`,
    WLB_BASE_URL: `http://127.0.0.1:${port}`,
    WLB_API_KEY: "test-wlb-key",
    MODEL_ROUTER_MAX_DECODED_BODY_BYTES: "1024",
  });
  const send = async (endpoint, body, encoding = "zstd") => {
    const response = await fetch(`http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/v1/${endpoint}`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "Content-Encoding": encoding, Authorization: "Bearer test-official" },
      body,
    });
    await response.arrayBuffer();
    return response.status;
  };
  try {
    for (const [endpoint, model] of [["responses", "gpt-5.6-sol"], ["responses", "wlb-relay/gpt-5.6-sol"], ["alpha/search", "gpt-5.6-sol"]]) {
      const payload = Buffer.from(JSON.stringify({ model, input: "你好", stream: false }));
      assert.equal(await send(endpoint, zstdCompressSync(payload)), 200);
      assert.equal(received.at(-1).input, "你好");
      assert.equal(await send(endpoint, gzipSync(zstdCompressSync(payload)), "zstd, gzip"), 200);
      // 只有帧头，没有可解码数据：413 证明在原生解码器报 400 前检查了尺寸。
      const oversizedHeader = Buffer.from([0x28, 0xb5, 0x2f, 0xfd, 0xa0, 0, 8, 0, 0]);
      const before = received.length;
      assert.equal(await send(endpoint, oversizedHeader), 413);
      assert.equal(await send(endpoint, Buffer.from("bad zstd")), 400);
      assert.equal(received.length, before);
    }
    assert.equal(await send("responses", zstdCompressSync(Buffer.alloc(2048, 65))), 413);
    // 流式编码不声明输出尺寸，仍必须由解码器的 maxOutputLength 拒绝。
    const encoder = createZstdCompress();
    encoder.end(Buffer.alloc(2048, 65));
    const chunks = [];
    for await (const chunk of encoder) chunks.push(chunk);
    const unknownSize = Buffer.concat(chunks);
    assert.equal(unknownSize[4] & 0xe0, 0);
    assert.equal(await send("responses", unknownSize), 413);
  } finally {
    await router.close();
    await close(upstream);
  }
});

test("孤立工具结果在第三方普通及压缩请求折算为可读历史，官方和合法工具结果保持原样", async () => {
  const received = [];
  const upstream = http.createServer(async (request, response) => {
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    received.push(JSON.parse(Buffer.concat(chunks).toString("utf8")));
    response.writeHead(200, { "Content-Type": "application/json" });
    response.end(JSON.stringify({ output: [{ type: "message", role: "assistant", content: [{ type: "output_text", text: "摘要" }] }] }));
  });
  const port = await listen(upstream);
  const router = await startRouter({ CODEX_NATIVE_BASE_URL: `http://127.0.0.1:${port}`, WLB_BASE_URL: `http://127.0.0.1:${port}`, WLB_API_KEY: "test-wlb-key" });
  const orphan = { type: "function_call_output", namespace: "codex_app", name: "read_thread", output: { text: "保留结果" } };
  const agentOrphan = { type: "function_call_output", namespace: "agent", name: "codex_apps_open_page", output: "{\"page_id\":null}" };
  const untouched = [
    { ...orphan, call_id: "existing-call" },
  ];
  const input = [
    orphan,
    { ...orphan, call_id: "", output: "字符串结果" },
    agentOrphan,
    { ...orphan, namespace: "other" },
    { type: "function_call_output", output: "无名称" },
    { type: "function_call_output", namespace: "codex_app", name: "read_thread" },
    ...untouched,
  ];
  try {
    for (const model of ["gpt-5.6-sol", "wlb-relay/gpt-5.6-sol"]) {
      for (const endpoint of ["responses", "responses/compact"]) {
        const response = await fetch(`http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/v1/${endpoint}`, {
          method: "POST", headers: { "Content-Type": "application/json", Authorization: "Bearer test-official" },
          body: JSON.stringify({ model, input, stream: false }),
        });
        assert.equal(response.status, 200, await response.text());
        const actual = received.at(-1).input;
        if (model.startsWith("gpt-")) assert.deepEqual(actual, input);
        else {
          const texts = actual.slice(0, 6).map((item) => {
            assert.equal(item.type, "message");
            assert.equal(item.role, "user");
            return item.content[0].text;
          });
          assert.match(texts[0], /codex_app\.read_thread/);
          assert.ok(texts[0].endsWith(JSON.stringify(orphan.output)));
          assert.ok(texts[1].endsWith("字符串结果"));
          assert.match(texts[2], /agent\.codex_apps_open_page/);
          assert.ok(texts[2].endsWith(agentOrphan.output));
          assert.match(texts[3], /other\.read_thread/);
          assert.ok(texts[4].endsWith("无名称"));
          assert.match(texts[5], /codex_app\.read_thread/);
          assert.ok(!texts[5].includes("\n"), "缺少输出的孤立结果不伪造输出");
          assert.deepEqual(actual.slice(6, 6 + untouched.length), untouched);
        }
      }
    }
  } finally {
    await router.close();
    await close(upstream);
  }
});

test("无 content-type 的 SSE 仍能统计 Token 并原样透传", async () => {
  const body =
    'event: response.completed\ndata: {"type":"response.completed","response":{"usage":{"input_tokens":7,"output_tokens":3}}}\n\n';
  const transform = new ResponseUsageTransform("");
  const output = [];
  transform.on("data", (chunk) => output.push(chunk));
  transform.end(Buffer.from(body));
  await once(transform, "end");

  assert.equal(Buffer.concat(output).toString("utf8"), body);
  assert.deepEqual(transform.tokenUsage(), {
    inputTokens: 7,
    outputTokens: 3,
    totalTokens: 10,
  });
  assert.equal(transform.completedResponseObserved(), true);
});

test("原生 GPT-5.6 删除旧 prompt_cache_retention 并保留 prompt_cache_options", async () => {
  let upstreamBody;
  const native = http.createServer(async (request, response) => {
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    upstreamBody = JSON.parse(Buffer.concat(chunks).toString("utf8"));
    response.writeHead(200, { "Content-Type": "application/json" });
    response.end('{"output":[]}');
  });
  const nativePort = await listen(native);
  const router = await startRouter({
    CODEX_NATIVE_BASE_URL: `http://127.0.0.1:${nativePort}/backend-api/codex`,
  });

  try {
    const response = await fetch(
      `http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/v1/responses`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          model: "gpt-5.6-sol",
          input: "cache compatibility",
          prompt_cache_retention: "24h",
          prompt_cache_options: { retention: "24h" },
          stream: false,
        }),
      },
    );
    assert.equal(response.status, 200, await response.text());
    assert.equal(upstreamBody.prompt_cache_retention, undefined);
    assert.deepEqual(upstreamBody.prompt_cache_options, { retention: "24h" });
  } finally {
    await router.close();
    await close(native);
  }
});

test("native 丢弃不可回放 reasoning 并保留合法 reasoning 和普通消息", async () => {
  let upstreamBody;
  const native = http.createServer(async (request, response) => {
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    upstreamBody = JSON.parse(Buffer.concat(chunks).toString("utf8"));
    response.writeHead(200, { "Content-Type": "application/json" });
    response.end('{"output":[]}');
  });
  const nativePort = await listen(native);
  const router = await startRouter({
    CODEX_NATIVE_BASE_URL: `http://127.0.0.1:${nativePort}/backend-api/codex`,
  });
  const opaqueEncryptedContent = "gAAAAABnative-opaque";

  try {
    const response = await fetch(
      `http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/v1/responses`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          model: "gpt-5.6-sol",
          input: [
            {
              type: "reasoning",
              id: "rs_third",
              summary: [],
              content: [{ type: "reasoning_text", text: "third-party reasoning" }],
              encrypted_content: null,
            },
            { type: "reasoning", id: "rs_missing", summary: [] },
            {
              type: "reasoning",
              id: "rs_plain",
              summary: [],
              encrypted_content: "plaintext-token",
            },
            {
              type: "reasoning",
              id: "rs_native",
              summary: [{ type: "summary_text", text: "Native summary" }],
              content: [{ type: "reasoning_text", text: "output-only content" }],
              encrypted_content: opaqueEncryptedContent,
            },
            {
              type: "message",
              role: "user",
              content: [{ type: "input_text", text: "ordinary user message" }],
            },
          ],
          stream: false,
        }),
      },
    );
    assert.equal(response.status, 200, await response.text());
    assert.deepEqual(upstreamBody.input, [
      {
        type: "reasoning",
        id: "rs_native",
        summary: [{ type: "summary_text", text: "Native summary" }],
        encrypted_content: opaqueEncryptedContent,
      },
      {
        type: "message",
        role: "user",
        content: [{ type: "input_text", text: "ordinary user message" }],
      },
    ]);
  } finally {
    await router.close();
    await close(native);
  }
});

function cancelNativeTurnAfterMarker(port, body, marker) {
  return new Promise((resolve) => {
    const request = http.request(
      {
        host: "127.0.0.1",
        port,
        path: `/_codex-router/${callerKey}/v1/responses`,
        method: "POST",
        headers: { "Content-Type": "application/json" },
      },
      (response) => {
        let received = "";
        response.setEncoding("utf8");
        response.on("data", (chunk) => {
          received += chunk;
          if (received.includes(marker)) {
            request.destroy();
            resolve(received);
          }
        });
      },
    );
    request.once("error", () => resolve(""));
    request.end(JSON.stringify(body));
  });
}

test("速度计量按官方请求和第三方回报分组，保留独立档位，透传不写入私有值", async () => {
  const inputs = [];
  let reply;
  const upstream = http.createServer(async (req, res) => {
    const parts = [];
    for await (const part of req) parts.push(part);
    const raw = Buffer.concat(parts);
    const body = JSON.parse(req.headers["content-encoding"] === "zstd" ? zstdDecompressSync(raw) : raw);
    inputs.push(body.service_tier);
    res.writeHead(200);
    res.write(reply.slice(0, 2));
    res.end(reply.slice(2));
  });
  const port = await listen(upstream);
  const url = `http://127.0.0.1:${port}`;
  const router = await startRouter({
    CODEX_NATIVE_BASE_URL: url, WLB_BASE_URL: url, SUPERGPT_BASE_URL: url,
    WLB_API_KEY: "test-wlb-key", SUPERGPT_API_KEY: "test-supergpt-key",
  });
  try {
    const state = path.join(router.stateDir, "gpt-route.json");
    for (const route of ["official", "wlb", "supergpt"]) {
      writeFileSync(state, JSON.stringify({ version: 1, route }));
      const official = route === "official";
      for (const [kind, request, actual, expected, source] of [
        ["json", "priority", "default", official ? "fast" : "standard", official ? "request" : "response"],
        ["sse", "default", "fast", official ? "standard" : "fast", official ? "request" : "response"],
        ["json", undefined, undefined, "standard", "implicit"],
        ["json", "auto", undefined, "unknown", "unknown"],
        ["sse", "private-probe", "secret-return-value", "unknown", "unknown"],
        ["compact", "fast", undefined, "fast", "request"],
        ["v2", "priority", "default", official ? "fast" : "standard", official ? "request" : "response"],
      ]) {
        const payload = {
          service_tier: actual, usage: { input_tokens: 15, output_tokens: 3, input_tokens_details: { cached_tokens: 9 } },
          output: [{ type: "message", role: "assistant", content: [{ type: "output_text", text: "summary" }] }],
        };
        const sse = ["sse", "v2"].includes(kind);
        reply = sse ? 'data: ' + JSON.stringify({ type: "response.completed", response: payload }) + '\n\n' : JSON.stringify(payload);
        const result = await fetch(`http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/responses${kind === "compact" ? "/compact" : ""}`, {
          method: "POST", headers: { "Content-Type": "application/json", Authorization: "Bearer test-official-key" },
          body: JSON.stringify({ model: "gpt-6.3-astra", service_tier: request, stream: sse,
            input: kind === "v2" ? [{ type: "compaction_trigger" }] : [] }),
        });
        const content = await result.text();
        assert.equal(result.status, 200, content);
        if (route === "official" || ["json", "sse"].includes(kind)) assert.equal(content, reply);
        assert.equal(inputs.at(-1), request);
        await waitUntil(() => usageEvents(router.stateDir).length >= inputs.length, "缺少用量");
        const events = usageEvents(router.stateDir);
        assert.equal(events.length, inputs.length);
        const event = events.at(-1);
        assert.deepEqual([event.provider, event.speed, event.speedSource, event.totalTokens, event.cachedInputTokens],
          [route === "official" ? "openai" : route + "-relay", expected, source, 18, 9], route + "/" + kind);
        if (request === "priority") assert.equal(event.requestedSpeed, "fast");
        if (actual === "default") assert.equal(event.responseSpeed, "standard");
        if (actual === "fast") assert.equal(event.responseSpeed, "fast");
        assert.doesNotMatch(JSON.stringify(event), /private-probe|secret-return-value|summary/);
      }
    }
  } finally { await router.close(); await close(upstream); }
});

test("native 在 response.completed 后断开仍按上游状态和用量成功计量", async () => {
  const native = http.createServer((_request, response) => {
    response.writeHead(200);
    response.write(
      [
        "event: response.completed",
        `data: ${JSON.stringify({
          type: "response.completed",
          response: { service_tier: "priority", usage: { input_tokens: 40, output_tokens: 4, total_tokens: 44,
            input_tokens_details: { cached_tokens: 0 } } },
        })}`,
        "",
        "",
      ].join("\n"),
    );
  });
  const nativePort = await listen(native);
  const router = await startRouter({
    CODEX_NATIVE_BASE_URL: `http://127.0.0.1:${nativePort}/backend-api/codex`,
    CODEX_ROUTER_NATIVE_RETRIES: "0",
  });

  try {
    await cancelNativeTurnAfterMarker(
      router.routerPort,
      { model: "gpt-5.6-sol", input: "complete", stream: true, prompt_cache_key: "unit-test-context" },
      '"type":"response.completed"',
    );
    await waitUntil(() => usageEvents(router.stateDir).length > 0, "未记录 native 用量");
    const event = usageEvents(router.stateDir).at(-1);
    assert.equal(event.provider, "openai");
    assert.equal(event.status, 200);
    assert.equal(event.inputTokens, 40);
    assert.equal(event.outputTokens, 4);
    assert.equal(event.cacheStage, "load");
    assert.equal(event.responseSpeed, "fast");
    assert.equal(event.speed, "standard");
    assert.equal(event.speedSource, "implicit");
    assert.ok(!JSON.stringify(event).includes("unit-test-context"));
  } finally {
    await router.close();
    await close(native);
  }
});

test("native 在 response.completed 前断开仍计量为 0", async () => {
  const native = http.createServer((_request, response) => {
    response.writeHead(200, { "Content-Type": "text/event-stream" });
    response.write(
      'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"partial"}\n\n',
    );
  });
  const nativePort = await listen(native);
  const router = await startRouter({
    CODEX_NATIVE_BASE_URL: `http://127.0.0.1:${nativePort}/backend-api/codex`,
    CODEX_ROUTER_NATIVE_RETRIES: "0",
  });

  try {
    await cancelNativeTurnAfterMarker(
      router.routerPort,
      { model: "gpt-5.6-sol", input: "cancel", stream: true, service_tier: "priority" },
      "partial",
    );
    await waitUntil(() => usageEvents(router.stateDir).length > 0, "未记录 native 用量");
    assert.equal(usageEvents(router.stateDir).at(-1).status, 0);
    assert.equal(usageEvents(router.stateDir).at(-1).speed, "fast");
  } finally {
    await router.close();
    await close(native);
  }
});

test("独立 Web Search 请求只转发给原生后端", async () => {
  const requests = [];
  const native = http.createServer(async (request, response) => {
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    requests.push({
      url: request.url,
      authorization: request.headers.authorization,
      body: JSON.parse(Buffer.concat(chunks).toString("utf8")),
    });
    response.writeHead(200, { "Content-Type": "application/json" });
    response.end('{"output":"search result"}');
  });
  const nativePort = await listen(native);
  const routerPort = await unusedPort();
  const stateDir = mkdtempSync(path.join(os.tmpdir(), "codex-router-fixes-"));
  const router = spawn(process.execPath, [path.join(root, "src", "router.mjs")], {
    cwd: root,
    env: {
      ...process.env,
      CODEX_HOME: stateDir,
      MODEL_ROUTER_STATE_DIR: stateDir,
      CODEX_ROUTER_CALLER_KEY: callerKey,
      CODEX_ROUTER_PORT: String(routerPort),
      CODEX_NATIVE_BASE_URL: `http://127.0.0.1:${nativePort}/backend-api/codex`,
      CODEX_ROUTER_QUIET: "1",
      NODE_USE_ENV_PROXY: "0",
      NO_PROXY: "127.0.0.1,localhost",
    },
    stdio: ["ignore", "ignore", "pipe"],
  });

  try {
    const [startup] = await once(router.stderr, "data", {
      signal: AbortSignal.timeout(5_000),
    });
    assert.match(startup.toString("utf8"), /\[codex-router\] listening/);

    const unauthenticated = await fetch(
      `http://127.0.0.1:${routerPort}/_codex-router/${callerKey}/v1/alpha/search?source=test`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          model: "gpt-5.6-sol",
          commands: { search_query: [{ q: "should not reach upstream" }] },
        }),
      },
    );
    assert.equal(unauthenticated.status, 401);
    assert.deepEqual(await unauthenticated.json(), {
      error: {
        type: "native_session_required",
        message: "This native OpenAI route requires an active ChatGPT/Codex session.",
      },
    });
    assert.deepEqual(requests, []);

    const unauthenticatedImage = await fetch(
      `http://127.0.0.1:${routerPort}/_codex-router/${callerKey}/v1/images/generations`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ prompt: "should not reach upstream" }),
      },
    );
    assert.equal(unauthenticatedImage.status, 401);
    assert.deepEqual(await unauthenticatedImage.json(), {
      error: {
        type: "native_session_required",
        message: "This native OpenAI route requires an active ChatGPT/Codex session.",
      },
    });
    assert.deepEqual(requests, []);

    const response = await fetch(
      `http://127.0.0.1:${routerPort}/_codex-router/${callerKey}/v1/alpha/search?source=test`,
      {
        method: "POST",
        headers: {
          Authorization: "Bearer native-test-token",
          "Content-Type": "application/json",
        },
        body: JSON.stringify({
          model: "gpt-5.6-sol",
          commands: { search_query: [{ q: "OpenAI news" }] },
        }),
      },
    );

    assert.equal(response.status, 200);
    assert.deepEqual(await response.json(), { output: "search result" });
    assert.deepEqual(requests, [
      {
        url: "/backend-api/codex/alpha/search?source=test",
        authorization: "Bearer native-test-token",
        body: {
          model: "gpt-5.6-sol",
          commands: { search_query: [{ q: "OpenAI news" }] },
        },
      },
    ]);
  } finally {
    router.kill("SIGTERM");
    if (router.exitCode === null) await once(router, "exit");
    await close(native);
    rmSync(stateDir, { recursive: true, force: true });
  }
});

test("原生协作历史只经过官方，第三方显式模型或旧别名在本地拒绝", async () => {
  const seen = [];
  let status = 200;
  const upstream = http.createServer(async (request, response) => {
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    const bytes = Buffer.concat(chunks);
    seen.push({
      method: request.method, url: request.url, authorization: request.headers.authorization,
      body: bytes.length ? JSON.parse(bytes) : null,
    });
    response.writeHead(status, { "Content-Type": "application/json" });
    response.end(JSON.stringify(status === 200 ? { output: [] } : { error: { code: "usage_limit_reached" } }));
  });
  const base = `http://127.0.0.1:${await listen(upstream)}`;
  const router = await startRouter({
    CODEX_NATIVE_BASE_URL: base + "/official", CODEX_ROUTER_GPT_USAGE_URL: base + "/quota",
    WLB_BASE_URL: base + "/wlb", WLB_API_KEY: "test-wlb-key",
    SUPERGPT_BASE_URL: base + "/supergpt", SUPERGPT_API_KEY: "test-supergpt-key",
    CODEX_ROUTER_NATIVE_RETRIES: "0",
  });
  const part = { type: "encrypted_content", encrypted_content: "gAAAAAfixtureOnly" };
  const label = { type: "input_text", text: "Message Type: MESSAGE\nPayload:" };
  const agent = { type: "agent_message", content: [label, part] };
  const legacy = { type: "agent_message", content: [label, { type: "encrypted_content", encrypted_content: "synthetic legacy plaintext" }] };
  const toolResult = { type: "function_call_output", call_id: "fixture", output: [part] };
  const send = async (model, endpoint, input, headers = {}) => {
    const response = await fetch(`http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/v1/${endpoint}`, {
      method: "POST", headers: { "Content-Type": "application/json", Authorization: "Bearer official-fixture", ...headers },
      body: JSON.stringify({ model, stream: false, input }),
    });
    return { status: response.status, body: await response.json() };
  };
  const state = (file, value) => writeFileSync(path.join(router.stateDir, file), value);
  try {
    state("native-aliases.json", JSON.stringify({ version: 1, aliases: { "fixture-alias": "wlb-relay/gpt-5.6-sol" } }));
    state("subagent-route.json", JSON.stringify({ version: 1, route: "auto" }));
    state("subagent-auto-route-status.json", JSON.stringify({ mode: "auto", effectiveMode: "supergpt" }));
    for (const main of ["auto", "supergpt", "broken"]) {
      state("gpt-route.json", main === "broken" ? "broken" : JSON.stringify({ version: 1, route: main }));
      for (const [endpoint, input, headers] of [
        ["responses", [agent, legacy]],
        ["responses/compact", [legacy]],
        ["responses", [toolResult, { type: "compaction_trigger" }]],
        ["responses", [part]],
        ["responses", [{ type: "agent_message", encrypted_content: "opaque-field-fixture" }]],
        ["responses", [], { "x-openai-subagent": "true" }],
      ]) {
        const before = seen.length;
        assert.equal((await send("gpt-fixture", endpoint, input, headers)).status, 200);
        assert.deepEqual(seen.slice(before), [{
          method: "POST", url: `/official/${endpoint}`, authorization: "Bearer official-fixture",
          body: { model: "gpt-fixture", stream: false, input },
        }], "one original official request, no quota check or additional model call");
      }
    }
    for (const model of ["wlb-relay/gpt-5.6-sol", "fixture-alias"]) {
      for (const [endpoint, input] of [
        ["responses", [agent]], ["responses/compact", [legacy]], ["responses", [agent, { type: "compaction_trigger" }]],
      ]) {
        const before = seen.length;
        const result = await send(model, endpoint, input);
        assert.equal(result.status, 409);
        assert.equal(result.body.error.type, "official_route_required");
        assert.equal(seen.length, before, "rejection is local");
      }
    }
    state("gpt-route.json", JSON.stringify({ version: 1, route: "auto" }));
    status = 429;
    const before = seen.length;
    const exhausted = await send("gpt-fixture", "responses", [agent]);
    assert.equal(exhausted.status, 429);
    assert.equal(exhausted.body.error.code, "usage_limit_reached");
    assert.deepEqual(seen.slice(before).map((entry) => entry.url), ["/official/responses"]);
    assert.equal(existsSync(path.join(router.stateDir, "auto-route-status.json")), false);
  } finally {
    await router.close();
    await close(upstream);
  }
});

test("上游错误读取达到上限后会取消余流", async () => {
  let cancelReason;
  const response = new Response(
    new ReadableStream({
      start(controller) {
        controller.enqueue(new TextEncoder().encode("x".repeat(128)));
      },
      cancel(reason) {
        cancelReason = reason;
      },
    }),
  );

  const output = await readResponseTextLimited(response, 32);
  assert.equal(Buffer.byteLength(output), 32);
  assert.match(cancelReason, /limit reached/);
});

test("带空格的 quoted secret 脱敏后仍是合法 JSON", () => {
  const sanitized = sanitizeUpstreamText(
    JSON.stringify({ password: "abc 123", token: "xyz 789", error: "sk-abc123" }),
  );
  assert.deepEqual(JSON.parse(sanitized), {
    password: "[REDACTED]",
    token: "[REDACTED]",
    error: "[REDACTED]",
  });
});

test("status 只接受精确目录、配置和 provider 状态", () => {
  const status = {
    health: { ok: true },
    config: { managed: true, catalogConfigured: true },
    catalog: { readable: true, exact: true },
    providers: { selection: {} },
  };
  assert.equal(statusIsReady(status, true), true);
  assert.equal(statusIsReady({ ...status, catalog: { readable: true, exact: false } }, true), false);
  assert.equal(
    statusIsReady({ ...status, providers: { selection: { degraded: "invalid state" } } }, true),
    false,
  );
  assert.equal(statusIsReady(status, false), false);
});

test("请求日志会脱敏 HTTP 与 WebSocket caller capability", async () => {
  const router = await startRouter({ CODEX_ROUTER_REQUEST_LOG: "1" });
  let socket;
  try {
    const response = await fetch(
      `http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/v1/models`,
    );
    assert.equal(response.status, 401);
    await response.arrayBuffer();

    socket = net.createConnection({ host: "127.0.0.1", port: router.routerPort });
    await once(socket, "connect");
    socket.write(
      `GET /_codex-router/${callerKey}/v1/realtime HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n\r\n`,
    );
    socket.resume();
    await once(socket, "close");
    for (let attempt = 0; attempt < 20 && !router.stderr().includes("WS upgrade"); attempt += 1) {
      await new Promise((resolve) => setTimeout(resolve, 25));
    }
    const logs = router.stderr();
    assert.equal(logs.includes(callerKey), false);
    assert.match(logs, /\[REDACTED\]/);
    assert.match(logs, /WS upgrade .*\[REDACTED\]/);
  } finally {
    socket?.destroy();
    await router.close();
  }
});

test("上游巨型错误只读取有界内容并脱敏", async () => {
  const secret = "super-secret-upstream-token";
  const body = JSON.stringify({
    error: {
      message: `Bearer ${secret}; token=${secret}; insufficient_quota\u0001`,
    },
  }) + "x".repeat(200_000);
  const upstream = http.createServer((_request, response) => {
    response.writeHead(401, { "Content-Type": "application/json" });
    response.end(body);
  });
  const upstreamPort = await listen(upstream);
  const router = await startRouter({ WLB_BASE_URL: `http://127.0.0.1:${upstreamPort}`, WLB_API_KEY: "test-wlb-key" });
  try {
    const response = await fetch(
      `http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/v1/responses`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          model: "wlb-relay/gpt-5.6-sol",
          input: "test",
          stream: false,
        }),
      },
    );
    const output = await response.text();
    assert.equal(response.status, 401);
    assert.match(output, /billing_error/);
    assert.equal(output.includes(secret), false);
    assert.equal(output.includes("x".repeat(1_000)), false);
    assert.equal(output.includes("\u0001"), false);
    assert.ok(output.length < 2_000);
  } finally {
    await router.close();
    await close(upstream);
  }
});

test("静默 SSE 在 idle timeout 后发送 terminal error", async () => {
  const upstream = http.createServer((_request, response) => {
    response.writeHead(200);
    response.flushHeaders();
  });
  const upstreamPort = await listen(upstream);
  const router = await startRouter({
    WLB_BASE_URL: `http://127.0.0.1:${upstreamPort}`, WLB_API_KEY: "test-wlb-key",
    CODEX_ROUTER_STREAM_IDLE_TIMEOUT_MS: "100",
  });
  try {
    const response = await fetch(
      `http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/v1/responses`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          model: "wlb-relay/gpt-5.6-sol",
          input: "test",
          stream: true,
        }),
      },
    );
    const output = await response.text();
    assert.equal(response.status, 200);
    assert.match(response.headers.get("content-type"), /text\/event-stream/);
    assert.match(output, /local_router_stream_failed/);
    assert.match(output, /event: error/);
  } finally {
    await router.close();
    await close(upstream);
  }
});

test("非 SSE 在首字节 idle timeout 后返回 504 JSON", async () => {
  const upstream = http.createServer((_request, response) => {
    response.writeHead(200, { "Content-Type": "application/json" });
    response.flushHeaders();
  });
  const upstreamPort = await listen(upstream);
  const router = await startRouter({
    WLB_BASE_URL: `http://127.0.0.1:${upstreamPort}`, WLB_API_KEY: "test-wlb-key",
    CODEX_ROUTER_STREAM_IDLE_TIMEOUT_MS: "100",
  });
  try {
    const response = await fetch(
      `http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/v1/responses`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          model: "wlb-relay/gpt-5.6-sol",
          input: "test",
          stream: false,
        }),
      },
    );
    assert.equal(response.status, 504);
    assert.deepEqual(await response.json(), {
      error: {
        type: "local_router_stream_failed",
        message: "The upstream response stream stopped producing data.",
      },
    });
  } finally {
    await router.close();
    await close(upstream);
  }
});

test("持续 SSE chunk 会重置 idle timeout", async () => {
  const upstream = http.createServer((_request, response) => {
    response.writeHead(200, { "Content-Type": "text/event-stream" });
    let count = 0;
    const timer = setInterval(() => {
      response.write(`data: ${count++}\n\n`);
      if (count === 5) {
        clearInterval(timer);
        response.end();
      }
    }, 75);
  });
  const upstreamPort = await listen(upstream);
  const router = await startRouter({
    WLB_BASE_URL: `http://127.0.0.1:${upstreamPort}`, WLB_API_KEY: "test-wlb-key",
    CODEX_ROUTER_STREAM_IDLE_TIMEOUT_MS: "300",
  });
  try {
    const response = await fetch(
      `http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/v1/responses`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          model: "wlb-relay/gpt-5.6-sol",
          input: "test",
          stream: true,
        }),
      },
    );
    const output = await response.text();
    assert.equal(response.status, 200);
    assert.match(output, /data: 0/);
    assert.match(output, /data: 4/);
    assert.equal(output.includes("local_router_stream_failed"), false);
  } finally {
    await router.close();
    await close(upstream);
  }
});


test("WLB 明确额度耗尽在输出前持久化官方并等待，原生身份和压缩协议保持完整", async () => {
  const received = [];
  let rejection = { status: 403, error: { message: "当前拼车 Key 每日额度已经用完，请等待次日额度重置" } };
  let officialStatus = 200;
  let sabotage;
  const official = http.createServer(async (request, response) => {
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    let bytes = Buffer.concat(chunks);
    if (request.headers["content-encoding"] === "zstd") bytes = zstdDecompressSync(bytes);
    received.push({ provider: "official", url: request.url, headers: request.headers, body: JSON.parse(bytes.toString()), at: Date.now() });
    response.writeHead(officialStatus, { "Content-Type": "application/json" });
    response.end(JSON.stringify(officialStatus === 200 ? { output: [], usage: { input_tokens: 7, output_tokens: 2 } } : { error: { message: "official failure" } }));
  });
  const wlb = http.createServer(async (request, response) => {
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    received.push({ provider: "wlb", body: JSON.parse(Buffer.concat(chunks).toString()), headers: request.headers, at: Date.now() });
    sabotage?.();
    if (rejection.stream) {
      response.writeHead(200, { "Content-Type": "text/event-stream" });
      response.write('data: {"type":"response.created"}\n\n');
      response.end(`data: ${JSON.stringify({ type: "error", error: { message: "额度已用完" } })}\n\n`);
      return;
    }
    response.writeHead(rejection.status, { "Content-Type": rejection.text ? "text/plain" : "application/json" });
    response.end(rejection.text || JSON.stringify({ error: rejection.error }));
  });
  const officialPort = await listen(official);
  const wlbPort = await listen(wlb);
  const router = await startRouter({ CODEX_NATIVE_BASE_URL: `http://127.0.0.1:${officialPort}`, WLB_BASE_URL: `http://127.0.0.1:${wlbPort}`, WLB_API_KEY: "test-wlb-key", CODEX_ROUTER_WLB_FALLBACK_DELAY_MS: "80", CODEX_ROUTER_NATIVE_RETRIES: "0" });
  const statePath = path.join(router.stateDir, "gpt-route.json");
  const reset = () => writeFileSync(statePath, JSON.stringify({ version: 1, route: "wlb" }));
  const payload = { model: "gpt-5.6-sol", stream: false, client_metadata: { retained: true }, prompt_cache_retention: "24h", previous_response_id: "old", tools: [{ type: "function", name: "test", parameters: {} }], input: [{ role: "user", content: "hello" }, { type: "reasoning", encrypted_content: "other-provider", content: [] }] };
  const send = async (endpoint = "/responses", body = payload, headers = {}, signal) => {
    const result = await fetch(`http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}${endpoint}`, {
      method: "POST", headers: { "Content-Type": "application/json", Authorization: "Bearer original-official", "chatgpt-account-id": "original-account", ...headers }, body: JSON.stringify(body), signal,
    });
    return { status: result.status, body: await result.json() };
  };
  try {
    for (const endpoint of ["/responses", "/v1/responses", "/responses/compact", "/v1/responses/compact"]) {
      reset();
      const before = received.length;
      assert.equal((await send(endpoint)).status, 200);
      const [rejected, retried] = received.slice(before);
      assert.equal(rejected.provider, "wlb");
      assert.equal(rejected.headers.authorization, "Bearer test-wlb-key");
      assert.equal(retried.provider, "official");
      assert.equal(retried.url, endpoint.replace(/^\/v1/, ""));
      assert.ok(retried.at - rejected.at >= 65, "fallback must wait");
      assert.equal(retried.headers.authorization, "Bearer original-official");
      assert.equal(retried.headers["chatgpt-account-id"], "original-account");
      assert.deepEqual(retried.body.tools, payload.tools);
      assert.deepEqual(retried.body.client_metadata, payload.client_metadata);
      assert.equal(retried.body.model, payload.model);
      assert.equal(retried.body.prompt_cache_retention, undefined);
      assert.equal(retried.body.input.length, 1);
      assert.equal(retried.body.previous_response_id, endpoint.endsWith("compact") ? "old" : undefined);
      assert.equal(JSON.parse(readFileSync(statePath)).route, "official");
      assert.equal((await send()).status, 200);
      assert.equal(received.at(-1).provider, "official");
    }
    for (const endpoint of ["/responses", "/v1/responses"]) {
      reset();
      rejection = { status: 403, error: { message: "当前拼车 Key 每日额度已经用完，请等待次日额度重置" } };
      const input = [...payload.input, { type: "compaction_trigger" }];
      const before = received.length;
      assert.equal((await send(endpoint, { ...payload, input })).status, 200);
      assert.equal(received.length - before, 2, "one summary rejection and one original official request");
      assert.deepEqual(received.at(-1).body.input.at(-1), { type: "compaction_trigger" });
      assert.deepEqual(received.at(-1).body.tools, payload.tools);
    }
    reset();
    rejection = { status: 403, text: "日限额额度已用完" };
    assert.equal((await send("/responses/compact")).status, 200);
    assert.equal(received.at(-1).provider, "official");
    reset();
    rejection = { status: 403, error: { message: "quota exhausted; upgrade your plan" } };
    assert.equal((await send("/responses", { ...payload, input: [{ role: "user", content: "large history ".repeat(3000) }] })).status, 200);
    assert.equal(received.at(-1).headers["content-encoding"], "zstd");
    assert.equal(received.at(-1).body.input[0].content, "large history ".repeat(3000));
    reset();
    rejection = { stream: true };
    const beforeStream = received.length;
    const streamResponse = await fetch(`http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/responses`, {
      method: "POST", headers: { "Content-Type": "application/json", Authorization: "Bearer original-official" }, body: JSON.stringify({ ...payload, stream: true }),
    });
    assert.equal(streamResponse.status, 200);
    assert.match(await streamResponse.text(), /额度已用完/);
    assert.equal(received.length - beforeStream, 1);
    assert.equal(JSON.parse(readFileSync(statePath)).route, "wlb");
    for (const error of [
      { status: 403, error: { message: "invalid API key" } },
      { status: 429, error: { type: "rate_limit_error", message: "too many requests" } },
      { status: 429, error: { type: "resource_exhausted", message: "rate limit" } },
      { status: 429, error: { code: "quota_exceeded", message: "Per-minute request quota exceeded. Retry in 60 seconds." } },
      { status: 429, error: { type: "rate_limit_error", message: "Request quota exceeded, retry after 10 seconds." } },
      { status: 429, error: { type: "rate_limit_error", message: "Your daily usage limit is 1000 requests, try again later." } },
      { status: 404, error: { message: "quota exhausted model not found" } },
      { status: 403, error: { type: "insufficient_quota", message: "Your plan does not include API access" } },
    ]) {
      reset(); rejection = error;
      const before = received.length;
      assert.equal((await send()).status, error.status);
      assert.equal(received.length - before, 1);
      assert.equal(JSON.parse(readFileSync(statePath)).route, "wlb");
    }
    rejection = { status: 403, error: { message: "额度已用完" } };
    for (const headers of [{ Authorization: "" }, { "x-openai-subagent": "true" }]) {
      reset();
      const before = received.length;
      await send("/responses", payload, headers);
      assert.equal(received.length - before, 1);
      assert.equal(JSON.parse(readFileSync(statePath)).route, "wlb");
    }
    reset();
    const beforeExplicit = received.length;
    assert.equal((await send("/responses", { ...payload, model: "wlb-relay/gpt-5.6-sol" })).status, 403);
    assert.equal(received.length - beforeExplicit, 1);
    assert.equal(JSON.parse(readFileSync(statePath)).route, "wlb");
    reset(); officialStatus = 403;
    const beforeOfficialError = received.length;
    assert.deepEqual(await send(), { status: 403, body: { error: { message: "official failure" } } });
    assert.equal(received.length - beforeOfficialError, 2);
    officialStatus = 200;
    reset();
    sabotage = () => writeFileSync(statePath, "broken");
    const beforeBroken = received.length;
    assert.equal((await send()).status, 503);
    assert.equal(received.length - beforeBroken, 1);
    sabotage = undefined;
    reset();
    mkdirSync(`${statePath}.${router.router.pid}.tmp`);
    const beforeWriteFailure = received.length;
    assert.equal((await send()).status, 503);
    assert.equal(received.length - beforeWriteFailure, 1);
    assert.equal(JSON.parse(readFileSync(statePath)).route, "wlb");
    rmSync(`${statePath}.${router.router.pid}.tmp`, { recursive: true });
    reset();
    const abort = new AbortController();
    const beforeAbort = received.length;
    const pending = send("/responses", payload, {}, abort.signal);
    await waitUntil(() => JSON.parse(readFileSync(statePath)).route === "official", "fallback did not save state");
    abort.abort();
    await assert.rejects(pending, { name: "AbortError" });
    await new Promise((resolve) => setTimeout(resolve, 120));
    assert.equal(received.length - beforeAbort, 1);
    const events = usageEvents(router.stateDir);
    assert.ok(events.some((event) => event.provider === "wlb-relay" && event.status === 403));
    assert.ok(events.some((event) => event.provider === "openai" && event.inputTokens === 7));
  } finally {
    await router.close();
    await close(official);
    await close(wlb);
  }
});


test("自动切换只识别明确额度耗尽，套餐营销和普通 resource_exhausted 不触发", () => {
  for (const message of ["日限额额度已用完", "当前拼车 Key 每日额度已经用完，请等待次日额度重置", "日额度已耗尽", "每日额度已用尽", "quota exhausted; upgrade your plan", "余额不足"]) {
    assert.equal(isUsageExhausted(403, JSON.stringify({ error: { message } })), true);
  }
  for (const message of ["upgrade your plan", "purchase extra usage", "Your plan does not include API access; quota exhausted", "too many requests"]) {
    assert.equal(isUsageExhausted(429, JSON.stringify({ error: { message, type: "resource_exhausted" } })), false);
  }
  assert.equal(isUsageExhausted(429, JSON.stringify({ error: { code: "insufficient_quota", message: "limit" } })), true);
  assert.equal(isUsageExhausted(503, "额度已用完"), false);
});


test("WLB 自动切换区分临时请求配额和账单硬额度，并保留升级建议后的真实额度错误", () => {
  const cases = [
    [{ code: "quota_exceeded", message: "Per-minute request quota exceeded. Retry in 60 seconds." }, false],
    [{ type: "rate_limit_error", message: "Request quota exceeded, retry after 10 seconds." }, false],
    [{ type: "rate_limit_error", message: "Your daily usage limit is 1000 requests, try again later." }, false],
    [{ code: "quota_exceeded", message: "limit" }, false],
    [{ code: "quota_exhausted", message: "Token quota exhausted" }, false],
    [{ message: "Quota exhausted for requests this hour" }, false],
    [{ message: "usage limit reached" }, false],
    [{ message: "reached your daily limit" }, false],
    [{ code: "insufficient_quota", message: "You exceeded your current quota. Upgrade to Pro plan." }, true],
    [{ code: "billing_hard_limit_reached", message: "Upgrade to Pro plan." }, true],
    [{ message: "Your plan does not include API access", code: "insufficient_quota" }, false],
    [{ message: "余额不足，请升级套餐" }, true],
  ];
  for (const [error, expected] of cases) {
    assert.equal(isUsageExhausted(429, JSON.stringify({ error })), expected, JSON.stringify(error));
  }
});


test("SuperGPT 原名路由隔离凭据，支持 JSON/SSE/压缩，子代理和模型目录保留官方", async () => {
  const received = [];
  const catalog = { models: [{ slug: "gpt-future", future_capability: true }] };
  const sse = 'event: response.completed\ndata: {"type":"response.completed","response":{"usage":{"input_tokens":4,"output_tokens":2}}}\n\n';
  // 压缩摘要现在固定走流式，测试上游必须给出带摘要的完成事件。
  const compactSse = 'event: response.completed\ndata: {"type":"response.completed","response":{"status":"completed","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"摘要"}]}]}}\n\n';
  const upstream = (provider) => http.createServer(async (request, response) => {
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    const body = chunks.length ? JSON.parse(Buffer.concat(chunks).toString()) : undefined;
    received.push({ provider, url: request.url, headers: request.headers, body });
    if (request.method === "GET") {
      response.writeHead(200, { "Content-Type": "application/json" });
      response.end(JSON.stringify(catalog));
    } else if (body.model === "gpt-no-quota") {
      response.writeHead(429, { "Content-Type": "application/json" });
      response.end(JSON.stringify({ error: { code: "insufficient_quota", message: "Insufficient balance" } }));
    } else if (body.model === "gpt-unsupported") {
      response.writeHead(404, { "Content-Type": "application/json" });
      response.end(JSON.stringify({ error: { message: "Model not supported" } }));
    } else if (body.stream) {
      const compaction = JSON.stringify(body.input?.at(-1)?.content ?? "").includes("CONTEXT CHECKPOINT COMPACTION");
      response.writeHead(200, { "Content-Type": "text/event-stream" });
      response.end(compaction ? compactSse : sse);
    } else {
      response.writeHead(200, { "Content-Type": "application/json" });
      response.end(JSON.stringify({ output: [{ type: "message", role: "assistant", content: [{ type: "output_text", text: "摘要" }] }] }));
    }
  });
  const official = upstream("official");
  const supergpt = upstream("supergpt");
  const officialPort = await listen(official);
  const supergptPort = await listen(supergpt);
  const router = await startRouter({
    CODEX_NATIVE_BASE_URL: `http://127.0.0.1:${officialPort}`,
    SUPERGPT_BASE_URL: `http://127.0.0.1:${supergptPort}/v1/`,
    SUPERGPT_API_KEY: "test-supergpt-key",
    CODEX_ROUTER_SESSIONS_PATH: "", CODEX_ROUTER_SESSION_INDEX: "",
  });
  const statePath = path.join(router.stateDir, "gpt-route.json");
  const selectionPath = path.join(router.stateDir, "enabled-providers.json");
  const cli = (command, extraEnv = {}) => spawnSync(process.execPath, [path.join(root, "src/gpt-route.mjs"), command], {
    encoding: "utf8", env: { ...process.env, CODEX_HOME: router.stateDir, MODEL_ROUTER_STATE_DIR: router.stateDir, SUPERGPT_API_KEY: "test-supergpt-key", ...extraEnv },
  });
  const send = (model, { endpoint = "responses", stream = false, headers = {}, input = [{ role: "user", content: "你好" }] } = {}) => fetch(
    `http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/v1/${endpoint}`, {
      method: "POST", headers: { "Content-Type": "application/json", Authorization: "Bearer test-official-key", "ChatGPT-Account-Id": "private-account", Cookie: "private-session", ...headers },
      body: JSON.stringify({ model, input, stream }),
    },
  );
  try {
    const missingKey = cli("supergpt", { SUPERGPT_API_KEY: "" });
    assert.equal(missingKey.status, 1);
    assert.match(missingKey.stderr, /SuperGPT 未配置密钥/);
    assert.equal(existsSync(statePath), false);
    writeFileSync(selectionPath, JSON.stringify({ version: 1, providers: ["wlb-relay"] }));
    assert.match(cli("supergpt").stderr, /SuperGPT 尚未启用/);
    assert.equal(existsSync(statePath), false);
    writeFileSync(selectionPath, JSON.stringify({ version: 1, providers: ["supergpt-relay"] }));
    const switched = cli("supergpt");
    assert.equal(switched.status, 0, switched.stderr);
    const before = readFileSync(statePath, "utf8");
    assert.match(cli("status").stdout, /SuperGPT \(supergpt\)/);
    assert.equal(readFileSync(statePath, "utf8"), before);
    for (const model of ["gpt-5.6-sol", "gpt-6.1-sol", "gpt-future"]) {
      const response = await send(model);
      assert.equal(response.status, 200);
      await response.json();
      const last = received.at(-1);
      assert.equal(last.provider, "supergpt");
      assert.equal(last.url, "/v1/responses");
      assert.equal(last.body.model, model);
      assert.equal(last.headers.authorization, "Bearer test-supergpt-key");
      assert.equal(last.headers["chatgpt-account-id"], undefined);
      assert.equal(last.headers.cookie, undefined);
    }
    const streamed = await send("gpt-future", { stream: true });
    assert.equal(streamed.status, 200);
    assert.equal(await streamed.text(), sse);
    for (const options of [{ endpoint: "responses/compact" }, { input: [{ role: "user", content: "你好" }, { type: "compaction_trigger" }] }]) {
      const compact = await send("gpt-future", options);
      assert.equal(compact.status, 200);
      await compact.json();
      assert.equal(received.at(-1).provider, "supergpt");
      assert.equal(received.at(-1).url, "/v1/responses");
      assert.equal(received.at(-1).body.model, "gpt-future");
    }
    const child = await send("gpt-future", { headers: { "x-openai-subagent": "true" } });
    assert.equal(child.status, 200);
    await child.json();
    assert.equal(received.at(-1).provider, "official");
    assert.equal(received.at(-1).headers.authorization, "Bearer test-official-key");
    for (const endpoint of ["models", "v1/models"]) {
      const models = await fetch(`http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/${endpoint}?client_version=supergpt-test`, { headers: { Authorization: "Bearer test-official-key" } });
      assert.deepEqual(await models.json(), catalog);
      assert.equal(received.at(-1).provider, "official");
      assert.equal(received.at(-1).url, "/models?client_version=supergpt-test");
    }
    for (const [model, status] of [["gpt-no-quota", 429], ["gpt-unsupported", 404]]) {
      const count = received.length;
      const response = await send(model);
      assert.equal(response.status, status);
      await response.json();
      assert.equal(received.length, count + 1);
      assert.equal(readFileSync(statePath, "utf8"), before);
    }
    writeFileSync(selectionPath, JSON.stringify({ version: 1, providers: [] }));
    const disabled = await send("gpt-future");
    assert.equal(disabled.status, 409);
    assert.equal((await disabled.json()).error.type, "provider_not_enabled");
    assert.equal(cli("official").status, 0);
  } finally {
    await router.close();
    await close(official);
    await close(supergpt);
  }
});


test("审计：失败或空摘要不能替换压缩历史", async () => {
  let result;
  const upstream = http.createServer(async (request, response) => {
    for await (const _ of request) {}
    response.writeHead(200, { "Content-Type": "application/json" });
    response.end(JSON.stringify(result));
  });
  const port = await listen(upstream);
  const router = await startRouter({ SUPERGPT_BASE_URL: `http://127.0.0.1:${port}`, SUPERGPT_API_KEY: "test-key" });
  writeFileSync(path.join(router.stateDir, "gpt-route.json"), JSON.stringify({ version: 1, route: "supergpt" }));
  try {
    const original = [{ role: "user", content: "continue" }, { type: "function_call_output", call_id: "call_test", output: "critical intermediate result" }];
    for (const failed of [
      { status: "failed", error: { message: "failure" }, output: [] },
      { status: "incomplete", output_text: "partial summary" },
      { status: "in_progress", output_text: "unfinished summary" },
      { status: "completed", output: [] },
      { status: "completed", output_text: "   " },
      { error: { message: "failure without status" } },
    ]) {
      result = failed;
      for (const v2 of [false, true]) {
        const response = await fetch(`http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/responses${v2 ? "" : "/compact"}`, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ model: "gpt-test", stream: false, input: v2 ? [...original, { type: "compaction_trigger" }] : original }),
        });
        assert.equal(response.status, 502, JSON.stringify(failed));
        const body = await response.json();
        assert.ok(body.error);
        assert.equal(body.output, undefined, "failed compaction must not supply replacement history");
      }
    }
    result = { output_text: "valid summary" };
    const valid = await fetch(`http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/responses/compact`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ model: "gpt-test", input: original }),
    });
    assert.equal(valid.status, 200, "providers omitting status remain compatible");
    assert.match(JSON.stringify(await valid.json()), /valid summary/);
  } finally { await router.close(); await close(upstream); }
});

test("审计：SSE 压缩响应不会解析崩溃，错误体脱敏透传", async () => {
  let contentType = "application/json";
  let body = "{}";
  const upstream = http.createServer(async (request, response) => {
    for await (const _ of request) {}
    response.writeHead(200, { "Content-Type": contentType });
    response.end(body);
  });
  const port = await listen(upstream);
  const router = await startRouter({ SUPERGPT_BASE_URL: `http://127.0.0.1:${port}`, SUPERGPT_API_KEY: "test-key" });
  writeFileSync(path.join(router.stateDir, "gpt-route.json"), JSON.stringify({ version: 1, route: "supergpt" }));
  const send = () => fetch(`http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/responses/compact`, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ model: "gpt-test", input: [{ role: "user", content: "continue" }] }),
  });
  try {
    contentType = "text/event-stream";
    body = 'event: error\ndata: {"error":{"code":"server_error","message":"upstream unavailable"},"type":"error"}\n\n';
    const failed = await send();
    assert.equal(failed.status, 502);
    const failedBody = await failed.json();
    assert.equal(failedBody.error.type, "server_error");
    assert.match(failedBody.error.message, /upstream unavailable/);
    assert.equal(failedBody.output, undefined, "failed compaction must not supply replacement history");

    body = 'event: response.completed\ndata: {"type":"response.completed","response":{"status":"completed","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"sse summary"}]}]}}\n\n';
    const completed = await send();
    assert.equal(completed.status, 200);
    assert.match(JSON.stringify(await completed.json()), /sse summary/);
  } finally { await router.close(); await close(upstream); }
});

test("审计：第三方压缩始终以流式请求摘要", async () => {
  const requests = [];
  // SuperGPT 对 stream=false 返回 HTTP 200 + SSE 错误事件，无论请求大小；
  // 只有流式请求才会真正生成摘要。压缩摘要必须走流式。
  const upstream = http.createServer(async (request, response) => {
    let raw = "";
    for await (const chunk of request) raw += chunk;
    const parsed = JSON.parse(raw);
    requests.push(parsed);
    response.writeHead(200, { "Content-Type": "text/event-stream" });
    if (parsed.stream !== true) {
      response.end('event: error\ndata: {"error":{"code":"server_error","message":"The request could not be completed. Please try again later."},"type":"error"}\n\n');
      return;
    }
    response.end('event: response.completed\ndata: {"type":"response.completed","response":{"status":"completed","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"streamed summary"}]}]}}\n\n');
  });
  const port = await listen(upstream);
  const router = await startRouter({ SUPERGPT_BASE_URL: `http://127.0.0.1:${port}`, SUPERGPT_API_KEY: "test-key" });
  writeFileSync(path.join(router.stateDir, "gpt-route.json"), JSON.stringify({ version: 1, route: "supergpt" }));
  const send = (endpoint, body) => fetch(`http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/${endpoint}`, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  try {
    const input = [{ role: "user", content: "continue" }];
    const compact = await send("responses/compact", { model: "gpt-test", stream: false, input });
    assert.equal(compact.status, 200);
    assert.match(JSON.stringify(await compact.json()), /streamed summary/);
    assert.equal(requests.at(-1).stream, true, "non-streaming caller must still summarize over SSE");
    assert.equal(requests.at(-1).input.at(-1).content[0].text.includes("CONTEXT CHECKPOINT COMPACTION"), true);

    const triggered = await send("responses", { model: "gpt-test", stream: true, input: [...input, { type: "compaction_trigger" }] });
    assert.equal(triggered.status, 200);
    await triggered.text();
    assert.equal(requests.at(-1).stream, true);
    assert.equal(requests.at(-1).input.some((item) => item?.type === "compaction_trigger"), false);
  } finally { await router.close(); await close(upstream); }
});

test("审计：压缩错误和普通错误一致脱敏并保留 Retry-After", async () => {
  const secret = "sk-audit-placeholder-00000000000000000000";
  const upstream = http.createServer(async (request, response) => {
    for await (const _ of request) {}
    response.writeHead(429, { "Content-Type": "application/json", "Retry-After": "11" });
    response.end(JSON.stringify({ error: { message: `rate limit; Authorization: Bearer ${secret}`, api_key: secret } }));
  });
  const port = await listen(upstream);
  const router = await startRouter({ SUPERGPT_BASE_URL: `http://127.0.0.1:${port}`, SUPERGPT_API_KEY: "test-key" });
  writeFileSync(path.join(router.stateDir, "gpt-route.json"), JSON.stringify({ version: 1, route: "supergpt" }));
  try {
    for (const mode of ["normal", "compact", "v2"]) {
      const input = [{ role: "user", content: "test" }, ...(mode === "v2" ? [{ type: "compaction_trigger" }] : [])];
      const response = await fetch(`http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/responses${mode === "compact" ? "/compact" : ""}`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ model: "gpt-test", input, stream: false }),
      });
      const body = await response.text();
      assert.equal(response.status, 429);
      assert.equal(body.includes(secret), false, mode);
      assert.equal(response.headers.get("retry-after"), "11", mode);
      assert.ok(JSON.parse(body).error);
    }
  } finally { await router.close(); await close(upstream); }
});

test("审计：旧 WLB 请求不能覆盖之后的手动切换或同路由重选", async () => {
  let rejectWlb;
  let officialRequests = 0;
  const wlb = http.createServer(async (request, response) => {
    for await (const _ of request) {}
    rejectWlb = () => { response.writeHead(429, { "Content-Type": "application/json" }); response.end(JSON.stringify({ error: { code: "insufficient_quota", message: "quota exhausted" } })); };
  });
  const official = http.createServer((request, response) => {
    assert.equal(request.headers.authorization, "Bearer test-official");
    assert.equal(request.headers["chatgpt-account-id"], "test-account");
    officialRequests += 1; request.resume(); response.writeHead(200, { "Content-Type": "application/json" }); response.end('{"output":[]}');
  });
  const wlbPort = await listen(wlb);
  const officialPort = await listen(official);
  const router = await startRouter({ WLB_BASE_URL: `http://127.0.0.1:${wlbPort}`, WLB_API_KEY: "test-wlb-key", SUPERGPT_API_KEY: "test-supergpt-key", CODEX_NATIVE_BASE_URL: `http://127.0.0.1:${officialPort}`, CODEX_ROUTER_WLB_FALLBACK_DELAY_MS: "0" });
  const statePath = path.join(router.stateDir, "gpt-route.json");
  const cli = (route) => {
    const result = spawnSync(process.execPath, [path.join(root, "src/gpt-route.mjs"), route], { encoding: "utf8", windowsHide: true, env: { ...process.env, CODEX_HOME: router.stateDir, MODEL_ROUTER_STATE_DIR: router.stateDir, WLB_API_KEY: "test-wlb-key", SUPERGPT_API_KEY: "test-supergpt-key" } });
    assert.equal(result.status, 0, result.stderr);
  };
  try {
    for (const mode of ["normal", "compact", "v2"]) {
      const endpoint = mode === "compact" ? "responses/compact" : "responses";
      for (const choice of ["supergpt", "wlb", "official"]) {
        cli("wlb"); rejectWlb = undefined;
        const beforeOfficial = officialRequests;
        const pending = fetch(`http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/${endpoint}`, {
          method: "POST", headers: { "Content-Type": "application/json", Authorization: "Bearer test-official", "chatgpt-account-id": "test-account" },
          body: JSON.stringify({ model: "gpt-test", input: mode === "v2" ? [{ type: "compaction_trigger" }] : [], stream: false }),
        });
        await waitUntil(() => rejectWlb, "WLB did not receive the request");
        cli(choice);
        const chosenState = readFileSync(statePath, "utf8");
        rejectWlb();
        const response = await pending;
        await response.text();
        assert.equal(readFileSync(statePath, "utf8"), chosenState, `old ${mode} overwrote ${choice}`);
        assert.equal(response.status, choice === "official" ? 200 : 429, `${mode}: ${choice}`);
        assert.equal(officialRequests - beforeOfficial, choice === "official" ? 1 : 0, `${mode}: ${choice}`);
      }
    }
  } finally { await router.close(); await close(wlb); await close(official); }
});

test("审计：错误体和压缩读取遵循闲置超时", async () => {
  const upstream = http.createServer(async (request, response) => {
    const chunks = []; for await (const chunk of request) chunks.push(chunk);
    const payload = JSON.parse(Buffer.concat(chunks));
    response.writeHead(payload.model === "gpt-error" ? 400 : 200, { "Content-Type": "application/json" });
    response.write('{"partial":');
  });
  const port = await listen(upstream);
  const router = await startRouter({ SUPERGPT_BASE_URL: `http://127.0.0.1:${port}`, SUPERGPT_API_KEY: "test-key", CODEX_ROUTER_STREAM_IDLE_TIMEOUT_MS: "35" });
  writeFileSync(path.join(router.stateDir, "gpt-route.json"), JSON.stringify({ version: 1, route: "supergpt" }));
  try {
    for (const [model, endpoint] of [["gpt-error", "responses"], ["gpt-ok", "responses/compact"]]) {
      const response = await fetch(`http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/${endpoint}`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ model, input: [] }), signal: AbortSignal.timeout(1500),
      });
      assert.equal(response.status, 504);
      assert.ok((await response.json()).error);
    }
  } finally { await router.close(); upstream.closeAllConnections(); await close(upstream); }
});


test("审计：Lite 拒绝已退役的非 Responses 协议", () => {
  const directory = mkdtempSync(path.join(os.tmpdir(), "codex-router-protocol-"));
  const registryPath = path.join(directory, "registry.json");
  const provider = JSON.parse(readFileSync(path.join(root, "config/supergpt/supergpt.json"))).providers[0];
  try {
    for (const protocol of [undefined, "openai", "anthropic", "openai-responses"]) {
      writeFileSync(registryPath, JSON.stringify({ version: 1, providers: [{ ...provider, protocol }], models: [] }));
      const result = spawnSync(process.execPath, ["--input-type=module", "-e", "await import('./src/model-registry.mjs')"], {
        cwd: root, encoding: "utf8", windowsHide: true,
        env: { ...process.env, MODEL_ROUTER_REGISTRY: registryPath },
      });
      assert.equal(result.status, protocol === "openai-responses" ? 0 : 1, String(protocol));
      if (protocol !== "openai-responses") assert.match(result.stderr, /openai-responses/);
    }
  } finally { rmSync(directory, { recursive: true, force: true }); }
});


test("WLB 自动回退默认立即重发且继续保存官方路由", async () => {
  const received = [];
  const official = http.createServer((request, response) => {
    received.push("official"); request.resume();
    response.writeHead(200, { "Content-Type": "application/json" });
    response.end(JSON.stringify({ output: [] }));
  });
  const wlb = http.createServer((request, response) => {
    received.push("wlb"); request.resume();
    response.writeHead(429, { "Content-Type": "application/json" });
    response.end(JSON.stringify({ error: { code: "insufficient_quota", message: "quota exhausted" } }));
  });
  const officialPort = await listen(official);
  const wlbPort = await listen(wlb);
  const router = await startRouter({
    CODEX_NATIVE_BASE_URL: `http://127.0.0.1:${officialPort}`,
    WLB_BASE_URL: `http://127.0.0.1:${wlbPort}`,
    WLB_API_KEY: "test-wlb-key",
    CODEX_ROUTER_WLB_FALLBACK_DELAY_MS: undefined,
  });
  const statePath = path.join(router.stateDir, "gpt-route.json");
  writeFileSync(statePath, JSON.stringify({ version: 1, route: "wlb" }));
  try {
    const response = await fetch(`http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/responses`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: "Bearer test-official" },
      body: JSON.stringify({ model: "gpt-test", input: [], stream: false }),
    });
    assert.equal(response.status, 200);
    await response.json();
    assert.deepEqual(received, ["wlb", "official"]);
    assert.equal(JSON.parse(readFileSync(statePath)).route, "official");
    assert.match(router.stderr(), /route=official wait-ms=0(?:\r?\n|$)/);
  } finally { await router.close(); await close(wlb); await close(official); }
});


test("auto 主代理按额度阈值恢复优先级，普通和两种压缩完整降级且保持身份隔离", async () => {
  const seen = [];
  let daily = 10;
  let weekly = 20;
  let fiveHour = 80;
  let gptWeekly = 80;
  let reject = new Set();
  let wlbStatus = 403;
  let wlbMessage = "每日额度已经用完";
  let sse = false;
  let holdWlb = false;
  let releaseWlb;
  let wlbArrived = false;
  let nativeError;
  const upstream = (provider) => http.createServer(async (request, response) => {
    if (request.method === "GET") {
      if (provider === "wlb") {
        assert.equal(request.headers.authorization, "Bearer test-wlb-key");
        assert.equal(request.headers["chatgpt-account-id"], undefined);
        response.end(JSON.stringify({ rate_limits: [{ window: "1d", remaining: daily }, { window: "7d", remaining: weekly }] }));
      } else {
        assert.equal(request.headers.authorization, "Bearer auto-official");
        assert.equal(request.headers["chatgpt-account-id"], "auto-account");
        response.end(JSON.stringify({ rate_limit: { ...(fiveHour === null ? {} : { primary_window: { used_percent: 100 - fiveHour } }), secondary_window: { used_percent: 100 - gptWeekly } } }));
      }
      return;
    }
    const chunks = []; for await (const chunk of request) chunks.push(chunk);
    let bytes = Buffer.concat(chunks);
    if (request.headers["content-encoding"] === "zstd") bytes = zstdDecompressSync(bytes);
    const body = JSON.parse(bytes);
    seen.push({ provider, url: request.url, body });
    assert.equal(request.headers.authorization, provider === "official" ? "Bearer auto-official" : `Bearer test-${provider}-key`);
    assert.equal(request.headers["chatgpt-account-id"], provider === "official" ? "auto-account" : undefined);
    if (provider !== "official") assert.equal(request.url, "/responses");
    if (provider === "wlb" && holdWlb) {
      await new Promise((resolve) => { releaseWlb = resolve; wlbArrived = true; });
    }
    if (provider === "official" && nativeError) {
      response.writeHead(429, { "Content-Type": "application/octet-stream", "Retry-After": "9", "X-Original-Error": "native" });
      response.end(nativeError);
      return;
    }
    if (sse && provider === "wlb") {
      response.writeHead(200, { "Content-Type": "text/event-stream" });
      response.end('data: {"type":"error","error":{"message":"额度已用完"}}\n\n');
      return;
    }
    if (reject.has(provider)) {
      response.writeHead(provider === "wlb" ? wlbStatus : 429, { "Content-Type": "application/json", "Retry-After": "7", "X-Original-Error": "retained" });
      response.end(JSON.stringify({ error: provider === "official" ? { code: "usage_limit_reached", message: "usage limit" } : { message: wlbMessage } }));
      return;
    }
    response.writeHead(200, { "Content-Type": "application/json" });
    response.end(JSON.stringify({ service_tier: "default", output: [{ type: "message", role: "assistant", content: [{ type: "output_text", text: "摘要" }] }], usage: { input_tokens: 3, output_tokens: 2 } }));
  });
  const servers = [upstream("wlb"), upstream("official"), upstream("supergpt")];
  const ports = await Promise.all(servers.map(listen));
  const router = await startRouter({ WLB_BASE_URL: `http://127.0.0.1:${ports[0]}`, WLB_API_KEY: "test-wlb-key", CODEX_NATIVE_BASE_URL: `http://127.0.0.1:${ports[1]}`, CODEX_ROUTER_GPT_USAGE_URL: `http://127.0.0.1:${ports[1]}/usage`, SUPERGPT_BASE_URL: `http://127.0.0.1:${ports[2]}`, SUPERGPT_API_KEY: "test-supergpt-key", CODEX_ROUTER_AUTO_REFRESH_MS: "0" });
  const statePath = path.join(router.stateDir, "gpt-route.json");
  const configured = JSON.stringify({ version: 1, route: "auto", revision: "test-auto-revision" });
  writeFileSync(statePath, configured);
  const send = async (mode = "normal", extraHeaders = {}, model = "gpt-auto-test") => {
    const result = await fetch(`http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/responses${mode === "compact" ? "/compact" : ""}`, {
      method: "POST", headers: { "Content-Type": "application/json", Authorization: "Bearer auto-official", "chatgpt-account-id": "auto-account", ...extraHeaders },
      body: JSON.stringify({ model, service_tier: "priority", stream: false, client_metadata: { retained: true }, previous_response_id: "foreign-provider-response", tools: [{ type: "function", name: "original", parameters: {} }], input: [{ role: "user", content: "原始上下文" }, { type: "message", role: "assistant", content: [{ type: "output_text", text: "历史输出" }] }, ...(mode === "v2" ? [{ type: "compaction_trigger" }] : [])] }),
    });
    return { status: result.status, headers: result.headers, body: await result.text() };
  };
  try {
    for (const [d, w, five, week, expected] of [
      [10, 20, 80, 80, "wlb"], [0, 20, 80, 80, "official"],
      [0, 20, 80, 5, "supergpt"], [0, 20, 80, 4, "supergpt"], [0, 20, 80, 0, "supergpt"],
      [0, 20, 80, 6, "official"], [0, 20, 10, 5, "supergpt"],
      [0, 20, 80, 5, "supergpt"], [0, 20, 10, 6, "supergpt"], [0, 20, 11, 6, "official"],
      [10, 0, 5, 80, "supergpt"], [0, 20, null, 2, "supergpt"],
      [0, 20, null, 5, "supergpt"], [0, 20, null, 6, "official"], [10, 20, 80, 80, "wlb"],
    ]) {
      daily = d; weekly = w; fiveHour = five; gptWeekly = week;
      const before = seen.length;
      assert.equal((await send()).status, 200);
      assert.deepEqual(seen.slice(before).map((item) => item.provider), [expected]);
      const status = JSON.parse(readFileSync(path.join(router.stateDir, "auto-route-status.json"), "utf8"));
      assert.equal(status.snapshot.route, expected);
      assert.equal(status.configuredRevision, "test-auto-revision");
      assert.equal(JSON.stringify(status).includes("auto-official"), false);
      assert.equal(readFileSync(statePath, "utf8"), configured);
    }
    reject = new Set(["wlb", "official"]);
    for (const mode of ["normal", "compact", "v2"]) {
      const before = seen.length;
      await waitUntil(() => usageEvents(router.stateDir).length === before, "初始用量尚未落盘");
      assert.equal((await send(mode)).status, 200, mode);
      const attempts = seen.slice(before);
      assert.deepEqual(attempts.map((item) => item.provider), ["wlb", "official", "supergpt"], mode);
      assert.ok(attempts.every(item => item.body.service_tier === "priority"));
      await waitUntil(() => usageEvents(router.stateDir).length >= before + 3, "降级用量尚未落盘");
      assert.deepEqual(usageEvents(router.stateDir).slice(before).map(e =>
        [e.provider, e.status, e.requestedSpeed, e.speed, e.speedSource]), [
        ["wlb-relay", 403, "fast", "fast", "request"],
        ["openai", 429, "fast", "fast", "request"],
        ["supergpt-relay", 200, "fast", "standard", "response"],
      ], mode);
      assert.deepEqual(attempts[1].body.client_metadata, { retained: true });
      assert.equal(attempts[0].body.previous_response_id, undefined);
      assert.equal(attempts[1].body.previous_response_id, undefined);
      assert.equal(attempts[2].body.previous_response_id, undefined);
      assert.equal(attempts[1].body.input[0].content, "原始上下文");
      assert.equal(attempts[1].body.input[1].content[0].text, "历史输出");
      assert.equal(attempts[1].body.tools[0].name, "original");
      if (mode === "v2") assert.equal(attempts[1].body.input.at(-1).type, "compaction_trigger");
      assert.equal(readFileSync(statePath, "utf8"), configured);
    }
    reject = new Set(["wlb"]); wlbMessage = "too many requests";
    for (const status of [401, 429]) {
      wlbStatus = status;
      for (const mode of ["normal", "compact", "v2"]) {
        const before = seen.length;
        const result = await send(mode);
        assert.equal(result.status, status);
        assert.equal(result.headers.get("retry-after"), "7");
        assert.deepEqual(seen.slice(before).map((item) => item.provider), ["wlb"]);
      }
    }
    reject = new Set(); sse = true;
    const beforeSse = seen.length;
    assert.equal((await send()).status, 200);
    assert.deepEqual(seen.slice(beforeSse).map((item) => item.provider), ["wlb"]);
    sse = false;
    const beforeSubagent = seen.length;
    assert.equal((await send("normal", { "x-openai-subagent": "true" })).status, 200);
    assert.equal((await send("normal", {}, "codex-auto-review")).status, 200);
    assert.deepEqual(seen.slice(beforeSubagent).map((item) => item.provider), ["official", "official"]);
    reject = new Set(["wlb"]); wlbStatus = 403; wlbMessage = "额度已用完"; holdWlb = true;
    for (const mode of ["normal", "compact", "v2"]) {
      for (const choice of ["official", "wlb", "supergpt"]) {
        writeFileSync(statePath, configured); wlbArrived = false;
        const before = seen.length;
        const pending = send(mode);
        await waitUntil(() => wlbArrived, "auto WLB did not receive request");
        const chosen = JSON.stringify({ version: 1, route: choice, revision: `manual-${mode}-${choice}` });
        writeFileSync(statePath, chosen);
        releaseWlb();
        const result = await pending;
        assert.equal(result.status, choice === "official" ? 200 : 403, `${mode}: ${choice}`);
        assert.deepEqual(seen.slice(before).map((item) => item.provider), choice === "official" ? ["wlb", "official"] : ["wlb"]);
        assert.equal(readFileSync(statePath, "utf8"), chosen);
      }
    }
    writeFileSync(statePath, configured); wlbArrived = false;
    const abort = new AbortController();
    const beforeCancel = seen.length;
    const canceled = fetch(`http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/responses`, {
      method: "POST", headers: { "Content-Type": "application/json", Authorization: "Bearer auto-official", "chatgpt-account-id": "auto-account" },
      body: JSON.stringify({ model: "gpt-auto-test", input: [] }), signal: abort.signal,
    });
    await waitUntil(() => wlbArrived, "auto cancel request did not reach WLB");
    abort.abort();
    await assert.rejects(canceled, { name: "AbortError" });
    releaseWlb(); holdWlb = false;
    await new Promise((resolve) => setTimeout(resolve, 80));
    assert.deepEqual(seen.slice(beforeCancel).map((item) => item.provider), ["wlb"]);
    daily = 0; nativeError = Buffer.from([0xff, 0xfe, 0x00, 0x41]);
    const beforeNativeError = seen.length;
    const nativeResponse = await fetch(`http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/responses`, {
      method: "POST", headers: { "Content-Type": "application/json", Authorization: "Bearer auto-official", "chatgpt-account-id": "auto-account" },
      body: JSON.stringify({ model: "gpt-auto-test", input: [] }),
    });
    assert.equal(nativeResponse.status, 429);
    assert.equal(nativeResponse.headers.get("retry-after"), "9");
    assert.equal(nativeResponse.headers.get("x-original-error"), "native");
    assert.deepEqual(Buffer.from(await nativeResponse.arrayBuffer()), nativeError);
    assert.deepEqual(seen.slice(beforeNativeError).map((item) => item.provider), ["official"]);
    // 自动模式官方错误限读 64 KiB；超限明确失败，不能误判并发送到下一档。
    nativeError = Buffer.alloc(64 * 1024 + 1, 0x41);
    const beforeOversize = seen.length;
    assert.equal((await send()).status, 502);
    assert.deepEqual(seen.slice(beforeOversize).map((item) => item.provider), ["official"]);
    const events = usageEvents(router.stateDir);
    assert.ok(events.some((event) => event.provider === "openai" && event.status === 429));
    assert.ok(events.some((event) => event.provider === "supergpt-relay" && event.status === 200));
  } finally { await router.close(); await Promise.all(servers.map(close)); }
});

test("输入项 ID 归一化：非 OpenAI 前缀的 id 转发前被移除，合规 id 与未知类型保持原样", async () => {
  const received = [];
  const upstream = http.createServer(async (request, response) => {
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    received.push(JSON.parse(Buffer.concat(chunks)));
    response.writeHead(200, { "Content-Type": "application/json" });
    response.end(JSON.stringify({
      status: "completed",
      output: [{ type: "message", role: "assistant", content: [{ type: "output_text", text: "fixture" }] }],
      usage: { input_tokens: 1, output_tokens: 1, total_tokens: 2 },
    }));
  });
  const port = await listen(upstream);
  const directory = mkdtempSync(path.join(os.tmpdir(), "codex-router-item-ids-"));
  const input = [
    { type: "message", id: "item_c76a99704f2cb7c2ba496512", role: "user", content: [{ type: "input_text", text: "fixture" }] },
    { type: "message", id: "msg_fixture", role: "assistant", content: [{ type: "output_text", text: "kept" }] },
    { type: "reasoning", id: "item_rs_fixture", encrypted_content: "gAAAAAfixture", summary: [] },
    { type: "function_call", id: "item_fc_fixture", call_id: "call_fixture", name: "read_fixture", arguments: "{}" },
    { type: "future_input_item", id: "item_unknown", value: { preserve: true } },
  ];
  const expected = [
    { type: "message", role: "user", content: [{ type: "input_text", text: "fixture" }] },
    { type: "message", id: "msg_fixture", role: "assistant", content: [{ type: "output_text", text: "kept" }] },
    { type: "reasoning", encrypted_content: "gAAAAAfixture", summary: [] },
    { type: "function_call", call_id: "call_fixture", name: "read_fixture", arguments: "{}" },
    { type: "future_input_item", id: "item_unknown", value: { preserve: true } },
  ];
  try {
    for (const native of [false, true]) {
      const router = await startRouter({
        MODEL_ROUTER_REGISTRY: writeCompatibilityRegistry(directory),
        WLB_BASE_URL: `http://127.0.0.1:${port}/v1`, WLB_API_KEY: "test-wlb-key",
        SUPERGPT_BASE_URL: `http://127.0.0.1:${port}/v1`, SUPERGPT_API_KEY: "test-supergpt-key",
        CODEX_NATIVE_BASE_URL: `http://127.0.0.1:${port}/v1`,
        CODEX_ROUTER_SESSIONS_PATH: "", CODEX_ROUTER_SESSION_INDEX: "",
      });
      try {
        if (!native) writeFileSync(path.join(router.stateDir, "gpt-route.json"), JSON.stringify({ version: 1, route: "wlb" }));
        const before = received.length;
        const response = await fetch(`http://127.0.0.1:${router.routerPort}/_codex-router/${callerKey}/v1/responses`, {
          method: "POST",
          headers: { "Content-Type": "application/json", Authorization: "Bearer official-fixture", "ChatGPT-Account-Id": "private-fixture" },
          body: JSON.stringify({ model: "gpt-fixture", input, stream: false, store: false }),
        });
        assert.equal(response.status, 200, await response.text());
        assert.equal(received.length, before + 1);
        assert.deepEqual(received.at(-1).input, expected, native ? "native" : "routed");
      } finally { await router.close(); }
    }
  } finally { await close(upstream); rmSync(directory, { recursive: true, force: true }); }
});
