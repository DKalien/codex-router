import assert from "node:assert/strict";
import { once } from "node:events";
import test from "node:test";

import {
  estimateInputTokens,
  ResponseUsageTransform,
  serviceSpeed,
  substituteZeroInputUsage,
} from "../src/response-usage.mjs";

async function collect(transform, chunks) {
  const output = [];
  transform.on("data", (chunk) => output.push(chunk));
  const finished = once(transform, "finish");
  for (const chunk of chunks) transform.write(chunk);
  transform.end();
  await finished;
  return Buffer.concat(output);
}

test("headerless usage survives split event field and preserves bytes", async () => {
  const body = Buffer.from(
    'event: response.completed\ndata: {"type":"response.completed","response":{"usage":{"input_tokens":4,"output_tokens":2}}}\n\n',
    "utf8",
  );
  const transform = new ResponseUsageTransform("");
  const output = await collect(transform, [body.subarray(0, 2), body.subarray(2)]);

  assert.deepEqual(output, body);
  assert.deepEqual(transform.tokenUsage(), {
    inputTokens: 4,
    outputTokens: 2,
    totalTokens: 6,
  });
});

test("headerless usage accepts BOM, comments, blank lines, and tiny chunks", async () => {
  const body = Buffer.from(
    '\uFEFF: keepalive\r\n\r\n\n' +
      'event: response.completed\ndata: {"type":"response.completed","response":{"usage":{"input_tokens":7,"output_tokens":3}}}\n\n',
    "utf8",
  );
  const transform = new ResponseUsageTransform("");
  const output = await collect(transform, [...body].map((byte) => Buffer.from([byte])));

  assert.deepEqual(output, body);
  assert.deepEqual(transform.tokenUsage(), {
    inputTokens: 7,
    outputTokens: 3,
    totalTokens: 10,
  });
});

test("BOM attached to the first data line remains parseable and byte-exact", async () => {
  const body = Buffer.from(
    '\uFEFFdata: {"type":"response.completed","response":{"usage":{"input_tokens":9,"output_tokens":4}}}\n\n',
    "utf8",
  );
  const transform = new ResponseUsageTransform("");

  assert.deepEqual(await collect(transform, [body.subarray(0, 1), body.subarray(1)]), body);
  assert.deepEqual(transform.tokenUsage(), {
    inputTokens: 9,
    outputTokens: 4,
    totalTokens: 13,
  });
});

test("encrypted ciphertext does not inflate the input estimate", () => {
  const visible = { type: "message", role: "user", content: [{ type: "input_text", text: "x".repeat(40_000) }] };
  const withCiphertext = Buffer.from(
    JSON.stringify({
      model: "m",
      input: [visible, { type: "reasoning", encrypted_content: `gAAAAAB${"x".repeat(300_000)}` }],
    }),
    "utf8",
  );
  const withoutCiphertext = Buffer.from(
    JSON.stringify({ model: "m", input: [visible, { type: "reasoning" }] }),
    "utf8",
  );

  assert.ok(withCiphertext.byteLength > withoutCiphertext.byteLength * 8);
  assert.ok(
    Math.abs(estimateInputTokens(withCiphertext) - estimateInputTokens(withoutCiphertext)) <= 40,
  );
});

test("unknown and non-JSON bytes remain fully counted", () => {
  const opaque = Buffer.alloc(64_000, 0x9c);
  assert.equal(estimateInputTokens(opaque), Math.ceil(opaque.byteLength / 3.3));

  const unknown = Buffer.from(JSON.stringify({ input: [{ unknown: "z".repeat(20_000) }] }), "utf8");
  assert.equal(estimateInputTokens(unknown), Math.ceil(unknown.byteLength / 3.3));
});

test("headerless JSON and non-JSON bodies are not treated as SSE", async () => {
  const json = Buffer.from('{"usage":{"input_tokens":5,"output_tokens":1}}', "utf8");
  const jsonTransform = new ResponseUsageTransform("");
  assert.deepEqual(await collect(jsonTransform, [json.subarray(0, 1), json.subarray(1)]), json);
  assert.deepEqual(jsonTransform.tokenUsage(), {
    inputTokens: 5,
    outputTokens: 1,
    totalTokens: 6,
  });

  const opaque = Buffer.from("not an event stream", "utf8");
  const opaqueTransform = new ResponseUsageTransform("");
  assert.deepEqual(await collect(opaqueTransform, [opaque.subarray(0, 3), opaque.subarray(3)]), opaque);
  assert.equal(opaqueTransform.tokenUsage(), undefined);
});

test("only explicit zero prompt usage is replaced", () => {
  assert.deepEqual(
    substituteZeroInputUsage({ usage: { input_tokens: 0, output_tokens: 2 } }, 1_200)?.usage,
    { input_tokens: 1_200, output_tokens: 2, total_tokens: 1_202 },
  );
  assert.equal(substituteZeroInputUsage({ usage: { input_tokens: null, output_tokens: 2 } }, 1_200), undefined);
  assert.equal(substituteZeroInputUsage({ usage: { input_tokens: 3, output_tokens: 2 } }, 1_200), undefined);
});
test("usage parses multiline data with CR, LF and CRLF across byte chunks", async () => {
  for (const ending of ["\r", "\n", "\r\n"]) {
    for (const estimate of [undefined, 1200]) {
      const body = Buffer.from('\uFEFF\rdata: {"type":"response.completed",\rdata: "response":{"usage":{"input_tokens":0,"output_tokens":2}}}\r\r');
      const framed = Buffer.from(body.toString().replace(/\r/g, ending));
      const transform = new ResponseUsageTransform("", { estimatedInputTokens: estimate });
      const output = await collect(transform, [...framed].map((byte) => Buffer.from([byte])));
      assert.equal(transform.completedResponseObserved(), true);
      assert.equal(transform.tokenUsage()?.outputTokens, 2);
      if (estimate) assert.match(output.toString(), /"input_tokens":1200/);
      else assert.deepEqual(output, framed);
    }
  }
});
test("oversized SSE releases bytes before newline and resumes usage", async () => {
  const transform = new ResponseUsageTransform("text/event-stream", { estimatedInputTokens: 1200 });
  let forwarded = 0;
  transform.on("data", (chunk) => { forwarded += chunk.length; });
  const chunk = Buffer.alloc(64 * 1024, 0x78);
  transform.write(Buffer.from("data: "));
  for (let index = 0; index < 129; index += 1) transform.write(chunk);
  assert.ok(forwarded > 8 * 1024 * 1024);
  const finished = once(transform, "finish");
  transform.end('\n\ndata: {"type":"response.completed","response":{"usage":{"input_tokens":0,"output_tokens":2}}}\n\n');
  await finished;
  assert.equal(transform.completedResponseObserved(), true);
  assert.equal(transform.substitutedInputTokens(), 1200);
});
test("usage preserves oversized bytes exactly without repeated whole-event copies", async () => {
  const concat = Buffer.concat;
  let copied = 0;
  Buffer.concat = (chunks, length) => {
    copied += length ?? chunks.reduce((sum, chunk) => sum + chunk.length, 0);
    return concat(chunks, length);
  };
  const chunk = Buffer.alloc(64 * 1024, 0x78);
  const tail = Buffer.from("\r\rdata: {\"usage\":{\"input_tokens\":1}}\r\r");
  const body = [Buffer.from("data: "), ...Array(256).fill(chunk), tail];
  let output;
  try {
    output = await collect(new ResponseUsageTransform("text/event-stream", { estimatedInputTokens: 1200 }), body);
  } finally {
    Buffer.concat = concat;
  }
  assert.deepEqual(output, concat(body));
  assert.ok(copied < 32 * 1024 * 1024, "copies should grow linearly with the input");
});

test("CR completed events are observed immediately while the stream remains open", () => {
  const transform = new ResponseUsageTransform("text/event-stream");
  transform.resume();
  transform.write('data: {"type":"response.completed","response":{"usage":{"input_tokens":2}}}\r\r');
  assert.equal(transform.completedResponseObserved(), true);
  assert.equal(transform.tokenUsage()?.inputTokens, 2);
  transform.destroy();
});

test("缓存读写及推理只记明细，JSON 和分块 SSE 透传且不重复计数", async () => {
  const usage = {
    input_tokens: 12, output_tokens: 4, total_tokens: 16,
    input_tokens_details: { cached_tokens: 8, cache_write_tokens: 0 },
    output_tokens_details: { reasoning_tokens: 3 },
  };
  for (const sse of [true, false]) {
    const body = Buffer.from(sse
      ? 'data: ' + JSON.stringify({ type: "response.completed", response: { usage } }) + '\n\n'
      : JSON.stringify({ usage }));
    const transform = new ResponseUsageTransform(sse ? "text/event-stream" : "application/json");
    assert.deepEqual(await collect(transform, [body.subarray(0, 12), body.subarray(12)]), body);
    assert.deepEqual(transform.tokenUsage(), {
      inputTokens: 12, outputTokens: 4, totalTokens: 16,
      cachedInputTokens: 8, cacheWriteInputTokens: 0, reasoningOutputTokens: 3,
    });
  }
});

test("速度按明确回报取值，JSON、无头分块 SSE 及零输入修复互不干扰", async () => {
  for (const [raw, expected] of [["priority", "fast"], [" FAST ", "fast"], ["standard", "standard"],
    ["default", "standard"], ["auto", "auto"], ["ultrafast", "other"], ["scale", "other"], ["flex", "other"],
    [null, undefined], ["private-tier-value", "unknown"], [["fast"], "unknown"]]) {
    assert.equal(serviceSpeed(raw), expected);
  }
  const data = { usage: { input_tokens: 7, output_tokens: 1 }, service_tier: "default" };
  for (const [type, bytes, speed] of [
    ["application/json", JSON.stringify(data), "standard"],
    ["", 'data: {"type":"response.created","response":{"service_tier":"priority"}}\n\n' +
      'data: {"type":"response.completed","response":' + JSON.stringify(data) + '}\n\n', "standard"],
    ["text/event-stream", 'data: {"response":{"service_tier":"fast"}}\r\r' +
      'data: {"response":{"service_tier":"auto","usage":{"input_tokens":7,"output_tokens":1}}}\r\r', "fast"],
    ["application/json", JSON.stringify({ usage: data.usage, metadata: { service_tier: "fast" } }), undefined],
  ]) {
    const t = new ResponseUsageTransform(type);
    const body = Buffer.from(bytes);
    assert.deepEqual(await collect(t, [body.subarray(0, 1), body.subarray(1)]), body);
    assert.equal(t.tokenUsage().totalTokens, 8);
    assert.equal(t.responseSpeed(), speed);
  }
  const t = new ResponseUsageTransform("application/json", { estimatedInputTokens: 2000 });
  const result = await collect(t, [Buffer.from('{"service_tier":"priority","usage":{"input_tokens":0}}')]);
  assert.equal(JSON.parse(result).usage.input_tokens, 2000);
  assert.equal(t.tokenUsage().inputTokens, 0);
  assert.equal(t.responseSpeed(), "fast");
});

test("缺失、冲突和无效明细不转换成零", async () => {
  const { normalizeTokenUsage } = await import("../src/response-usage.mjs");
  for (const input of [{ cached_tokens: 9, cache_write_tokens: 2 },
    { cached_tokens: -1, cache_write_tokens: null }, { cached_tokens: true }, {}]) {
    assert.deepEqual(normalizeTokenUsage({
      input_tokens: 10, output_tokens: 1, input_tokens_details: input,
      output_tokens_details: { reasoning_tokens: 2 },
    }), { inputTokens: 10, outputTokens: 1, totalTokens: 11 });
  }
  assert.equal(normalizeTokenUsage({ total_tokens: 2 }).partialUsage, true);
  assert.equal(normalizeTokenUsage({ prompt_tokens: 3, completion_tokens: 1,
    prompt_tokens_details: { cached_tokens: 0 } }).cachedInputTokens, 0);
});
