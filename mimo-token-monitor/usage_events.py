"""流式读取 Router 计量日志，可选按模型、用量和时间匹配本地 Codex 事件。"""

import json
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime

import api_client
from provider_keys import router_directories
from usage_history import DAY, LABELS, OFFICIAL, samples

SPEED_LABELS = {"standard": "标准", "fast": "快速", "unknown": "未知"}


@dataclass
class Event:
    at: float
    provider: str
    model: str
    incoming: int | None
    outgoing: int | None
    total: int | None
    read: int | None = None
    write: int | None = None
    reasoning: int | None = None
    failed: bool = False
    stage: str | None = None
    speed: str = "unknown"
    speed_source: str = "unknown"
    requested_speed: str = "unknown"

    @property
    def free_review(self):
        # 使用 ChatGPT 套餐的自动安全审查有 Token 记录，但不消耗该套餐额度。
        return self.provider == OFFICIAL and self.model == "codex-auto-review"

    @property
    def key(self):
        return self.model, self.incoming, self.outgoing, self.total


def _timestamp(raw):
    if not isinstance(raw, str):
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return parsed.timestamp() if parsed.tzinfo else None
    except (ValueError, OverflowError, OSError):
        return None


def _count(raw):
    return raw if type(raw) is int and 0 <= raw <= 2**53 - 1 else None


def _speed(data):
    """只接受 Router 枚举。旧日志和其他档位不按标准处理。"""
    request = data.get("requestedSpeed")
    if request not in ("standard", "fast", "implicit", "auto", "other"):
        request = "unknown"
    response = data.get("responseSpeed")
    if response in ("standard", "fast"):
        return response, "response", request
    if response not in (None, "auto"):
        return "unknown", "unknown", request
    if request in ("standard", "fast"):
        return request, "request", request
    if request == "implicit":
        return "standard", "implicit", request
    if "requestedSpeed" not in data and data.get("speed") in ("standard", "fast"):
        return data["speed"], "unknown", request
    return "unknown", "unknown", request


def _event(data, at):
    provider = data.get("provider")
    model = data.get("model")
    if not isinstance(provider, str) or provider not in LABELS or not isinstance(model, str):
        return None
    model = model.removeprefix(provider + "/")
    if model in {"models", "web-search", "gpt-image-2", "unknown"}:
        return None
    if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,120}", model):
        model = "其他"
    incoming, outgoing, total, read, write, reasoning = (
        _count(data.get(k)) for k in ("inputTokens", "outputTokens", "totalTokens",
                                      "cachedInputTokens", "cacheWriteInputTokens", "reasoningOutputTokens"))
    if (data.get("partialUsage") or data.get("estimatedInputTokens") or incoming is None
            or outgoing is None or incoming + outgoing != total):
        incoming = outgoing = total = read = write = reasoning = None
    else:
        if (read or 0) + (write or 0) > incoming:
            read = write = None
        if (reasoning or 0) > outgoing:
            reasoning = None
    stage = data.get("cacheStage")
    if stage not in ("load", "reuse", "miss"):
        stage = None
    return Event(at, provider, model, incoming, outgoing, total, read, write, reasoning,
                 data.get("status") != 200 or bool(data.get("streamAborted")), stage, *_speed(data))


def read_events(start, end, cancel):
    path = router_directories()[1] / "usage-events.jsonl"
    rows, bad = [], 0
    if not path.exists():
        return rows, ["未找到 Router 用量日志"]
    if not path.is_file() or path.is_symlink():
        raise ValueError("用量日志必须是普通文件")
    with path.open("rb") as stream:
        for line in stream:
            if cancel():
                raise InterruptedError
            try:
                data = json.loads(line)
            except (ValueError, UnicodeError, RecursionError):
                bad += 1
                continue
            at = _timestamp(data.get("at")) if isinstance(data, dict) else None
            if at is None:
                bad += 1
            elif start <= at <= end:
                event = _event(data, at)
                if event:
                    rows.append(event)
    rows.sort(key=lambda row: row.at)
    return rows, [f"日志异常 {bad} 行，统计可能不完整"] if bad else []


def _session_events(home, start, cancel, notes):
    skipped = 0
    for folder in (home / "sessions", home / "archived_sessions"):
        for path in folder.rglob("rollout-*.jsonl"):
            if cancel():
                raise InterruptedError
            try:
                # 归档或恢复过的文件修改时间可能早于实际会话日期。
                if path.is_symlink() or not path.is_file() or path.stat().st_mtime < start - 7 * DAY:
                    continue
                model = None
                with path.open("rb") as stream:
                    for line in stream:
                        if cancel():
                            raise InterruptedError
                        if b'"turn_context"' not in line[:160] and b'"token_count"' not in line[:256]:
                            continue
                        try:
                            data = json.loads(line)
                        except (ValueError, RecursionError):
                            continue
                        if not isinstance(data, dict) or not isinstance(data.get("payload"), dict):
                            continue
                        payload = data["payload"]
                        if data.get("type") == "turn_context":
                            model = payload.get("model")
                        elif (data.get("type") == "event_msg" and payload.get("type") == "token_count"
                              and isinstance(model, str) and isinstance(payload.get("info"), dict)):
                            usage = payload["info"].get("last_token_usage")
                            at = _timestamp(data.get("timestamp"))
                            if isinstance(usage, dict) and at is not None:
                                yield path, model, at, usage, payload.get("rate_limits")
            except InterruptedError:
                raise
            except OSError:
                skipped += 1
    if skipped:
        notes.append(f"{skipped} 个会话文件无法读取")


def supplement(events, start, cancel, notes):
    """只在内存中补充唯一匹配的明细。重复快照不重复算请求。"""
    lookup = defaultdict(list)
    for event in events:
        if event.total and not event.failed:
            lookup[event.key].append(event)
    matches = {}
    for path, model, at, usage, limits in _session_events(router_directories()[0], start, cancel, notes):
        key = (model, *(_count(usage.get(k)) for k in ("input_tokens", "output_tokens", "total_tokens")))
        rows = lookup.get(key, ())
        if len(rows) != 1 or abs(rows[0].at - at) > 60:
            continue
        row = rows[0]
        read, write, reasoning = (_count(usage.get(k)) for k in (
            "cached_input_tokens", "cache_write_input_tokens", "reasoning_output_tokens"))
        if (read or 0) + (write or 0) > row.incoming or (reasoning or 0) > row.outgoing:
            continue
        candidate = (path, read, write, reasoning)
        if key in matches:
            prior = matches[key]
            if prior is None or prior[0] != candidate:
                matches[key] = None
                continue
            if abs(prior[1] - row.at) <= abs(at - row.at):
                continue
        matches[key] = (candidate, at, limits)

    points, count = [], 0
    for key, matched in matches.items():
        if not matched:
            continue
        (_, read, write, reasoning), at, limits = matched
        event = lookup[key][0]
        if any(a is not None and b is not None and a != b for a, b in
               ((event.read, read), (event.write, write), (event.reasoning, reasoning))):
            continue
        # 客户端可能将缺失项填 0，历史记录只补非零明细。
        event.read = event.read if event.read is not None else read or None
        event.write = event.write if event.write is not None else write or None
        event.reasoning = event.reasoning if event.reasoning is not None else reasoning or None
        count += 1
        if event.provider != OFFICIAL or not isinstance(limits, dict) or limits.get("limit_id") != "codex":
            continue
        data = api_client._gpt_result_with_windows({"rate_limits": limits, "plan_type": limits.get("plan_type")}, "history")
        if data:
            points.extend(samples(OFFICIAL, {"ok": True, "data": data}, at, "history"))
    notes.append(f"本地会话匹配 {count} 笔，历史额度单列")
    return points
