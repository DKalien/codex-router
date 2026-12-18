import { appendFileSync, chmodSync, existsSync, mkdirSync, readFileSync } from "node:fs";
import path from "node:path";
import { createHash } from "node:crypto";

import { STATE_DIR } from "./paths.mjs";
import { canonicalProviderId } from "./provider-selection.mjs";

export const USAGE_EVENTS_PATH = path.join(STATE_DIR, "usage-events.jsonl");

function safeText(value, fallback) {
  const text = typeof value === "string" ? value.trim() : "";
  return (text || fallback).slice(0, 160);
}

function safeTokenCount(value) {
  const number = Number(value);
  return Number.isFinite(number) && number >= 0 ? Math.round(number) : undefined;
}

// Retries are recorded only when there were any, so an ordinary event keeps the
// exact shape it always had. A transparently absorbed upstream failure records
// a 200 like any other turn, and this field is the only thing that says the
// upstream is flaky rather than healthy.
function safeRetryCount(value) {
  const count = safeTokenCount(value);
  return count ? count : undefined;
}

// 仅按本进程见过的线路、模型和会话判断首次加载。日志只写阶段，不写会话键或摘要。
const seenContexts = new Map();
const stageNames = new Set(["load", "reuse", "miss"]);
const speeds = new Set(["fast", "standard", "auto", "other", "unknown"]);

function speedDetails({ provider, requestedSpeed, responseSpeed }) {
  if (requestedSpeed === undefined && responseSpeed === undefined) return {};
  const request = speeds.has(requestedSpeed) || requestedSpeed === "implicit" ? requestedSpeed : "unknown";
  const response = speeds.has(responseSpeed) ? responseSpeed : undefined;
  // 官方套餐可能在快速请求上回报 default。按请求分组，保留回报供核对。
  const useResponse = provider !== "openai" && response !== undefined && response !== "auto";
  const selected = useResponse ? response : request === "implicit" ? "standard" : request;
  const speed = selected === "fast" || selected === "standard" ? selected : "unknown";
  return {
    requestedSpeed: request,
    ...(response ? { responseSpeed: response } : {}),
    speed,
    speedSource: speed === "unknown" ? "unknown"
      : useResponse ? "response" : request === "implicit" ? "implicit" : "request",
  };
}

function cacheStage(provider, model, context, cached) {
  if (typeof context !== "string" || !context.trim() || context.length > 512) return undefined;
  const key = createHash("sha256").update(JSON.stringify([provider, model, context])).digest("hex");
  const known = seenContexts.delete(key);
  seenContexts.set(key, true);
  if (seenContexts.size > 4096) seenContexts.delete(seenContexts.keys().next().value);
  if (!Number.isSafeInteger(cached) || cached < 0) return undefined;
  return cached > 0 ? "reuse" : known ? "miss" : "load";
}

function usageDetails(event) {
  const details = speedDetails(event);
  for (const key of ["cachedInputTokens", "cacheWriteInputTokens", "reasoningOutputTokens"]) {
    const value = event[key];
    if (Number.isSafeInteger(value) && value >= 0) details[key] = value;
  }
  if (stageNames.has(event.cacheStage)) details.cacheStage = event.cacheStage;
  if (event.partialUsage === true) details.partialUsage = true;
  return details;
}

export function recordUsageEvent({
  model,
  provider,
  status,
  durationMs,
  inputTokens,
  outputTokens,
  totalTokens,
  retries,
  // Present only when the router replaced an upstream `input_tokens: 0` with
  // its own estimate on the way to Codex (#95). The reported counts above stay
  // exactly as the provider sent them, so an estimated turn is never mistaken
  // for the provider having recovered -- and a run of these events is the
  // signal that it has not.
  estimatedInputTokens,
  streamAborted,
  contextKey,
  at = Date.now(),
  ...details
}) {
  const cacheStageName = status === 200 && !streamAborted && !estimatedInputTokens &&
    !details.partialUsage && Number.isSafeInteger(inputTokens) && inputTokens > 0
    ? cacheStage(provider, model, contextKey, details.cachedInputTokens)
    : undefined;
  const event = {
    meteringVersion: 1,
    at: new Date(at).toISOString(),
    model: safeText(model, "unknown"),
    provider: safeText(provider, "unknown"),
    status: Number.isInteger(status) ? status : 0,
    durationMs: Number.isFinite(durationMs) ? Math.max(0, Math.round(durationMs)) : 0,
    ...usageDetails({ ...details, provider, cacheStage: cacheStageName }),
    ...(streamAborted === true ? { streamAborted: true } : {}),
    ...(safeRetryCount(retries) !== undefined ? { retries: safeRetryCount(retries) } : {}),
    ...(safeTokenCount(inputTokens) !== undefined
      ? { inputTokens: safeTokenCount(inputTokens) }
      : {}),
    ...(safeTokenCount(outputTokens) !== undefined
      ? { outputTokens: safeTokenCount(outputTokens) }
      : {}),
    ...(safeTokenCount(totalTokens) !== undefined
      ? { totalTokens: safeTokenCount(totalTokens) }
      : {}),
    ...(safeTokenCount(estimatedInputTokens) !== undefined
      ? { estimatedInputTokens: safeTokenCount(estimatedInputTokens) }
      : {}),
  };
  try {
    mkdirSync(STATE_DIR, { recursive: true, mode: 0o700 });
    appendFileSync(USAGE_EVENTS_PATH, `${JSON.stringify(event)}\n`, {
      encoding: "utf8",
      mode: 0o600,
    });
    chmodSync(USAGE_EVENTS_PATH, 0o600);
  } catch {
    // Usage telemetry must never interrupt or fail a model request.
  }
}

export function recentUsageEvents({ sinceMs = 24 * 60 * 60 * 1000, limit = 1_000 } = {}) {
  if (!existsSync(USAGE_EVENTS_PATH)) return [];
  const cutoff = Date.now() - sinceMs;
  try {
    return readFileSync(USAGE_EVENTS_PATH, "utf8")
      .split("\n")
      .filter(Boolean)
      .slice(-Math.max(1, limit))
      .map((line) => {
        try {
          return JSON.parse(line);
        } catch {
          return undefined;
        }
      })
      .filter(
        (event) =>
          event &&
          typeof event.at === "string" &&
          Date.parse(event.at) >= cutoff &&
          typeof event.model === "string" &&
          typeof event.provider === "string",
      )
      .map((event) => {
        const inputTokens = safeTokenCount(event.inputTokens);
        const outputTokens = safeTokenCount(event.outputTokens);
        const totalTokens = safeTokenCount(event.totalTokens);
        const retries = safeRetryCount(event.retries);
        const estimatedInputTokens = safeTokenCount(event.estimatedInputTokens);
        return {
          ...(event.meteringVersion === 1 ? { meteringVersion: 1 } : {}),
          at: event.at,
          model: safeText(event.model, "unknown"),
          // Historical events may carry a protocol-variant provider id; fold
          // the whole family into its canonical provider so usage stays one
          // series per subscription.
          provider: canonicalProviderId(safeText(event.provider, "unknown")),
          status: Number.isInteger(event.status) ? event.status : 0,
          ...usageDetails(event),
          durationMs: Number.isFinite(event.durationMs)
            ? Math.max(0, Math.round(event.durationMs))
            : 0,
          ...(event.streamAborted === true ? { streamAborted: true } : {}),
          ...(retries !== undefined ? { retries } : {}),
          ...(inputTokens !== undefined ? { inputTokens } : {}),
          ...(outputTokens !== undefined ? { outputTokens } : {}),
          ...(totalTokens !== undefined ? { totalTokens } : {}),
          ...(estimatedInputTokens !== undefined ? { estimatedInputTokens } : {}),
        };
      });
  } catch {
    return [];
  }
}
