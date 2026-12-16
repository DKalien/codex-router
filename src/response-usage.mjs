import { Transform } from "node:stream";
import { StringDecoder } from "node:string_decoder";

import { HeaderlessSseDetector } from "./sse-prefix.mjs";

import { SseEventBuffer, parseSseEvent, renderSseEvent } from "./sse-events.mjs";

const MAX_JSON_CAPTURE_BYTES = 8 * 1024 * 1024;

// Bytes of forwarded request body per prompt token.
//
// The familiar rule is four characters per token, which is roughly where plain
// English lands. Source code and tool output -- what a Codex session is mostly
// made of -- tokenize denser, near 3.3, and JSON serialization adds only about
// 4% on top of the text it carries (measured on a request built from this
// repository's own files: 369,460 body bytes over 354,429 model-visible
// characters). Taking the dense figure as the divisor assumes the whole
// conversation tokenizes like code, which is the assumption that errs high on
// everything else.
//
// The direction is arithmetic, not taste. Compaction fires at 900,000 tokens
// of a 1,048,576-token window, a margin of 14%, so an estimate more than 14%
// low still lets the provider reject the turn -- the failure this exists to
// prevent -- while a high estimate only compacts sooner, which costs context
// the session can be summarized out of. Against real text this lands between
// about 1.0x (code-heavy) and 1.3x (prose-heavy) of the true count, so
// compaction fires somewhere between 690,000 and 900,000 real tokens.
const ESTIMATE_BYTES_PER_TOKEN = 3.3;

// Below this the substitution could not affect compaction anyway, and leaving
// small turns alone keeps the router out of responses whose reported numbers
// barely matter. It is a "do not bother" floor, not the safety property: the
// safety property is that only an explicit zero is ever replaced, and no
// tokenizer returns zero for a prompt that serializes to kilobytes.
const MIN_ESTIMATED_INPUT_TOKENS = 1_000;

const NON_VISIBLE_KEY = Buffer.from('"encrypted_content"', "utf8");
const QUOTE = 0x22;
const BACKSLASH = 0x5c;
const COLON = 0x3a;

function isJsonSpace(byte) {
  return byte === 0x20 || byte === 0x09 || byte === 0x0a || byte === 0x0d;
}

function endOfJsonString(buffer, start) {
  let cursor = start + 1;
  while (cursor < buffer.length) {
    const quote = buffer.indexOf(QUOTE, cursor);
    if (quote === -1) return -1;
    let slashes = 0;
    while (quote - slashes - 1 > start && buffer[quote - slashes - 1] === BACKSLASH) {
      slashes += 1;
    }
    if (slashes % 2 === 0) return quote + 1;
    cursor = quote + 1;
  }
  return -1;
}

function nonVisibleBytes(buffer) {
  let total = 0;
  let index = 0;
  while (index < buffer.length) {
    const key = buffer.indexOf(NON_VISIBLE_KEY, index);
    if (key === -1) break;
    let cursor = key + NON_VISIBLE_KEY.length;
    index = cursor;
    while (cursor < buffer.length && isJsonSpace(buffer[cursor])) cursor += 1;
    if (buffer[cursor] !== COLON) continue;
    cursor += 1;
    while (cursor < buffer.length && isJsonSpace(buffer[cursor])) cursor += 1;
    if (buffer[cursor] !== QUOTE) continue;
    const end = endOfJsonString(buffer, cursor);
    if (end === -1) break;
    total += end - cursor;
    index = end;
  }
  return total;
}

function tokenCount(value) {
  const number = Number(value);
  return Number.isFinite(number) && number >= 0 ? Math.round(number) : undefined;
}

export function normalizeTokenUsage(value) {
  if (!value || typeof value !== "object" || Array.isArray(value)) return undefined;
  const inputTokens = tokenCount(value.input_tokens ?? value.prompt_tokens);
  const outputTokens = tokenCount(value.output_tokens ?? value.completion_tokens);
  const explicitTotal = tokenCount(value.total_tokens);
  const totalTokens = explicitTotal ??
    (inputTokens !== undefined || outputTokens !== undefined
      ? (inputTokens || 0) + (outputTokens || 0)
      : undefined);
  if (totalTokens === undefined) return undefined;
  // 明细是输入或输出的子集。保留显式的 0，缺失和非法值不能当成免费。
  const input = value.input_tokens_details ?? value.prompt_tokens_details;
  const output = value.output_tokens_details ?? value.completion_tokens_details;
  const details = {};
  for (const [key, count, limit] of [
    ["cachedInputTokens", input?.cached_tokens, inputTokens],
    ["cacheWriteInputTokens", input?.cache_write_tokens, inputTokens],
    ["reasoningOutputTokens", output?.reasoning_tokens, outputTokens],
  ]) {
    if (Number.isSafeInteger(count) && count >= 0 && count <= limit) details[key] = count;
  }
  if (details.cachedInputTokens + details.cacheWriteInputTokens > inputTokens) {
    delete details.cachedInputTokens;
    delete details.cacheWriteInputTokens;
  }
  return {
    inputTokens: inputTokens || 0,
    outputTokens: outputTokens || 0,
    totalTokens,
    ...details,
    ...(inputTokens === undefined || outputTokens === undefined ? { partialUsage: true } : {}),
  };
}

export function tokenUsageFromPayload(payload) {
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) return undefined;
  for (const candidate of [payload.usage, payload.response?.usage]) {
    const usage = normalizeTokenUsage(candidate);
    if (usage) return usage;
  }
  return undefined;
}

// 只保留速度枚举。服务端可能将 priority 降为 default，不能用耗时猜测。
export function serviceSpeed(tier) {
  if (tier == null) return undefined;
  if (typeof tier !== "string" || tier.length > 32) return "unknown";
  switch (tier.trim().toLowerCase()) {
    case "priority": case "fast": return "fast";
    case "default": case "standard": return "standard";
    case "flex": case "scale": case "ultrafast": return "other";
    case "auto": return "auto";
    default: return "unknown";
  }
}

export function responseSpeedFromPayload(payload, previous) {
  const speed = serviceSpeed(payload?.response?.service_tier ?? payload?.service_tier);
  // SSE 可以先给档位、再给用量。空值或 auto 不覆盖已明确回报的档位。
  return !speed || (speed === "auto" && previous) ? previous : speed;
}

// Estimates the prompt tokens in a request the router has already serialized.
//
// Character-count-over-a-ratio is crude, but it is predictable, needs no
// dependency and no tokenizer download, and it is measured against the exact
// bytes that went upstream rather than against a model of the conversation.
// Returns undefined when the request is too small for the estimate to matter,
// which is also what keeps it away from genuinely small turns.
export function estimateInputTokens(body, { contextWindow } = {}) {
  const buffer = Buffer.isBuffer(body) ? body : Buffer.from(String(body ?? ""), "utf8");
  const bytes = buffer.byteLength - nonVisibleBytes(buffer);
  const estimate = Math.ceil(bytes / ESTIMATE_BYTES_PER_TOKEN);
  if (estimate < MIN_ESTIMATED_INPUT_TOKENS) return undefined;
  // A request the provider answered cannot have exceeded the window, so the
  // estimate is never allowed to claim it did.
  return Number.isInteger(contextWindow) && contextWindow > 0
    ? Math.min(estimate, contextWindow)
    : estimate;
}

// True only when the upstream explicitly said the prompt was empty. A missing
// key, a null, a string, or any positive count is left alone: the router
// replaces a value it knows to be false, never one it merely dislikes. `null`
// in particular means "no count yet", not "no tokens", and `Number(null)` is 0,
// so the type is checked rather than coerced.
function reportsZeroPromptTokens(usage) {
  if (!usage || typeof usage !== "object" || Array.isArray(usage)) return false;
  for (const key of ["input_tokens", "prompt_tokens"]) {
    if (typeof usage[key] === "number" && usage[key] === 0) return true;
  }
  return false;
}

function withEstimatedPromptTokens(usage, estimate) {
  const outputTokens = tokenCount(usage.output_tokens ?? usage.completion_tokens) || 0;
  const next = { ...usage, total_tokens: estimate + outputTokens };
  if ("input_tokens" in usage) next.input_tokens = estimate;
  if ("prompt_tokens" in usage) next.prompt_tokens = estimate;
  return next;
}

// Returns a copy of a payload whose zero prompt count has been replaced by the
// estimate, or undefined when the payload does not qualify.
export function substituteZeroInputUsage(payload, estimate) {
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) return undefined;
  if (!Number.isInteger(estimate) || estimate <= 0) return undefined;
  if (reportsZeroPromptTokens(payload.usage)) {
    return { ...payload, usage: withEstimatedPromptTokens(payload.usage, estimate) };
  }
  const nested = payload.response;
  if (
    nested &&
    typeof nested === "object" &&
    !Array.isArray(nested) &&
    reportsZeroPromptTokens(nested.usage)
  ) {
    return {
      ...payload,
      response: { ...nested, usage: withEstimatedPromptTokens(nested.usage, estimate) },
    };
  }
  return undefined;
}

export class ResponseUsageTransform extends Transform {
  #eventStream;
  #decoder = new StringDecoder("utf8");
  #buffer = "";
  #capturedBytes = 0;
  #usage;
  #responseSpeed;
  #estimate;
  #substituted;
  #completedResponseObserved = false;
  // Rewrite mode holds the raw bytes rather than decoded text: everything the
  // router is not rewriting has to leave as the exact buffer that arrived, so
  // a malformed or non-UTF-8 byte can never be replaced on its way through.
  #pending = [];
  #pendingBytes = 0;
  #events;
  #released = false;
  #headerlessDetector;

  // `estimatedInputTokens` arrives only on routed requests large enough that a
  // reported zero cannot be true. Without it this transform observes and
  // forwards the response byte for byte, exactly as it always did.
  constructor(contentType = "", { estimatedInputTokens } = {}) {
    super();
    const declared = String(contentType).toLowerCase();
    this.#eventStream = declared.includes("text/event-stream");
    this.#headerlessDetector =
      !this.#eventStream && !declared.includes("json")
        ? new HeaderlessSseDetector()
        : undefined;
    this.#events = new SseEventBuffer(
      (event) => this.#consumeEvent(event),
      (bytes) => { if (this.#estimate !== undefined) this.push(bytes); },
    );
    this.#estimate =
      Number.isInteger(estimatedInputTokens) && estimatedInputTokens > 0
        ? estimatedInputTokens
        : undefined;
  }

  _transform(chunk, _encoding, callback) {
    if (this.#headerlessDetector) {
      const detected = this.#headerlessDetector.write(chunk);
      if (detected.decision === "pending") {
        callback();
        return;
      }
      this.#headerlessDetector = undefined;
      this.#eventStream = detected.decision === "event-stream";
      for (const buffered of detected.chunks) this.#transformChunk(buffered);
      callback();
      return;
    }
    this.#transformChunk(chunk);
    callback();
  }

  #transformChunk(chunk) {
    if (this.#eventStream) {
      if (this.#estimate === undefined) this.push(chunk);
      this.#events.write(chunk);
      return;
    }
    if (this.#estimate === undefined) {
      this.#observeOnly(chunk);
      return;
    }
    if (this.#released) {
      this.push(chunk);
      return;
    }
    this.#pending.push(chunk);
    this.#pendingBytes += chunk.length;
    // A non-streaming body has to be held to be rewritten. Oversized ones are
    // released and forwarded from then on, the way the observer stops
    // capturing past the same limit.
    if (this.#pendingBytes > MAX_JSON_CAPTURE_BYTES) this.#release();
  }

  _flush(callback) {
    if (this.#headerlessDetector) {
      const detected = this.#headerlessDetector.end();
      this.#headerlessDetector = undefined;
      this.#eventStream = detected.decision === "event-stream";
      for (const buffered of detected.chunks) this.#transformChunk(buffered);
    }
    if (this.#eventStream) {
      this.#events.end();
      callback();
      return;
    }
    if (this.#estimate === undefined) {
      this.#buffer += this.#decoder.end();
      if (this.#buffer) {
        try {
          this.#observe(JSON.parse(this.#buffer));
        } catch {
          // The response remains untouched when optional usage parsing fails.
        }
      }
      callback();
      return;
    }
    const body = Buffer.concat(this.#pending, this.#pendingBytes);
    this.#pending = [];
    this.#pendingBytes = 0;
    if (this.#released || !body.length) {
      if (body.length) this.push(body);
      callback();
      return;
    }
    let payload;
    try {
      payload = JSON.parse(body.toString("utf8"));
    } catch {
      this.push(body);
      callback();
      return;
    }
    this.#observe(payload);
    const substituted = substituteZeroInputUsage(payload, this.#estimate);
    this.#substituted = substituted ? this.#estimate : undefined;
    this.push(substituted ? Buffer.from(JSON.stringify(substituted), "utf8") : body);
    callback();
  }

  tokenUsage() {
    return this.#usage;
  }

  responseSpeed() {
    return this.#responseSpeed;
  }

  // The estimate written into the response, or undefined when the upstream
  // reported its own prompt count. Never folded into `tokenUsage()`: what the
  // provider said and what the router substituted stay separate all the way
  // into the usage event.
  substitutedInputTokens() {
    return this.#substituted;
  }

  #observeOnly(chunk) {
    this.push(chunk);
    if (this.#capturedBytes > MAX_JSON_CAPTURE_BYTES) return;
    this.#capturedBytes += chunk.length;
    if (this.#capturedBytes <= MAX_JSON_CAPTURE_BYTES) {
      this.#buffer += this.#decoder.write(chunk);
    } else {
      this.#buffer = "";
    }
  }

  #release() {
    this.#released = true;
    for (const chunk of this.#pending) this.push(chunk);
    this.#pending = [];
    this.#pendingBytes = 0;
  }

  #consumeEvent(bytes) {
    const payload = parseSseEvent(bytes);
    if (payload !== undefined) this.#observe(payload);
    if (this.#estimate === undefined) return;
    const substituted = substituteZeroInputUsage(payload, this.#estimate);
    if (substituted) this.#substituted = this.#estimate;
    else if (tokenUsageFromPayload(payload)) this.#substituted = undefined;
    this.push(substituted ? renderSseEvent(bytes, substituted) : bytes);
  }

  #observe(payload) {
    if (payload?.type === "response.completed") this.#completedResponseObserved = true;
    this.#responseSpeed = responseSpeedFromPayload(payload, this.#responseSpeed);
    const usage = tokenUsageFromPayload(payload);
    if (usage) this.#usage = usage;
  }

  completedResponseObserved() {
    return this.#completedResponseObserved;
  }
}
