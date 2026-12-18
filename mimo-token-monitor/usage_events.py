"""流式读取 Router 计量日志，可选按模型、用量和时间匹配本地 Codex 事件。"""

import json
import re
from collections import Counter, defaultdict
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
    requested_speed: str | None = None
    response_speed: str | None = None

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
    """重算历史分组。官方套餐的 default 回报不能证明请求按标准执行或扣费。"""
    request = data.get("requestedSpeed")
    if "requestedSpeed" in data and request not in ("standard", "fast", "implicit", "auto", "other"):
        request = "unknown"
    response = data.get("responseSpeed")
    if response not in (None, "standard", "fast", "auto", "other"):
        response = "unknown"
    if data.get("provider") != OFFICIAL:
        # 保留字段缺失与明确未知的区别，只有旧日志允许会话补查。
        if response in ("standard", "fast"):
            return response, "response", request, response
        if response not in (None, "auto"):
            return "unknown", "unknown", request, response
        if "requestedSpeed" not in data and data.get("speed") in ("standard", "fast"):
            return data["speed"], "unknown", request, response
    if request in ("standard", "fast"):
        return request, "request", request, response
    if request == "implicit":
        return "standard", "implicit", request, response
    return "unknown", "unknown", request, response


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


@dataclass
class _SessionSpeed:
    """会话设置可出现在 turn_context 前后。用过的设置不能带到下一轮。"""
    turn: str | None = None
    thread: str | None = None
    model: str | None = None
    at: float | None = None
    speed: str = "unknown"
    used: bool = False

    def context(self, payload):
        self.turn = payload.get("turn_id")
        if self.used or self.model != payload.get("model"):
            self.speed = "unknown"

    def apply(self, payload, at):
        self.used = False
        self.speed = "unknown"
        info = payload.get("thread_settings")
        if not isinstance(info, dict):
            return
        self.thread, self.model, self.at = payload.get("thread_id"), info.get("model"), at
        tier = info.get("service_tier")
        if tier in ("priority", "fast"):
            self.speed = "fast"
        elif tier in ("default", "standard"):
            self.speed = "standard"

    def for_usage(self, payload, at):
        self.used = True
        if (not self.thread or self.thread != payload.get("thread_id")
                or not self.turn or self.turn != payload.get("turn_id")
                or self.model != payload.get("model") or self.at is None or self.at > at):
            return "unknown"
        return self.speed


def _session_events(home, start, cancel, notes, find_speed):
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
                settings = _SessionSpeed()
                with path.open("rb") as stream:
                    for line in stream:
                        if cancel():
                            raise InterruptedError
                        prefix = line[:256]
                        if (b'"turn_context"' not in prefix and b'"token_count"' not in prefix
                                and not (find_speed and (b'"thread_settings_applied"' in prefix
                                                         or b'"token_usage_record"' in prefix))):
                            continue
                        try:
                            data = json.loads(line)
                        except (ValueError, RecursionError):
                            settings = _SessionSpeed()
                            continue
                        if not isinstance(data, dict) or not isinstance(data.get("payload"), dict):
                            continue
                        payload = data["payload"]
                        if data.get("type") == "turn_context":
                            model = payload.get("model")
                            settings.context(payload)
                        elif (find_speed and data.get("type") == "event_msg"
                              and payload.get("type") == "thread_settings_applied"):
                            settings.apply(payload, _timestamp(data.get("timestamp")))
                        elif find_speed and data.get("type") == "token_usage_record":
                            usage = payload.get("usage")
                            at = _timestamp(data.get("timestamp"))
                            if isinstance(payload.get("model"), str) and isinstance(usage, dict) and at is not None:
                                yield path, payload["model"], at, usage, None, settings.for_usage(payload, at)
                        elif (data.get("type") == "event_msg" and payload.get("type") == "token_count"
                              and isinstance(model, str) and isinstance(payload.get("info"), dict)):
                            usage = payload["info"].get("last_token_usage")
                            at = _timestamp(data.get("timestamp"))
                            if isinstance(usage, dict) and at is not None:
                                yield path, model, at, usage, payload.get("rate_limits"), None
            except InterruptedError:
                raise
            except OSError:
                skipped += 1
    if skipped:
        notes.append(f"{skipped} 个会话文件无法读取")


def _conflicts(event, read, write, reasoning):
    return any(a is not None and b is not None and a != b for a, b in
               ((event.read, read), (event.write, write), (event.reasoning, reasoning)))


def supplement(events, start, cancel, notes):
    """只在内存中补充唯一匹配的明细。重复快照不重复算请求。"""
    lookup = defaultdict(list)
    for event in events:
        if event.total and not event.failed:
            lookup[event.key].append(event)
    legacy = {key for key, rows in lookup.items() if len(rows) == 1 and not rows[0].free_review
              and rows[0].requested_speed is None and (rows[0].provider == OFFICIAL or
              (rows[0].speed == "unknown" and rows[0].response_speed is None))}
    matches, speeds = {}, {}
    records = _session_events(router_directories()[0], start, cancel, notes, bool(legacy))
    for path, model, at, usage, limits, speed in records:
        key = (model, *(_count(usage.get(k)) for k in ("input_tokens", "output_tokens", "total_tokens")))
        rows = lookup.get(key, ())
        if len(rows) != 1 or abs(rows[0].at - at) > 60:
            continue
        row = rows[0]
        read, write, reasoning = (_count(usage.get(k)) for k in (
            "cached_input_tokens", "cache_write_input_tokens", "reasoning_output_tokens"))
        # 单独匹配逐笔用量，绝不让速度补查参与原有的缓存和额度对账。
        if speed is not None:
            if key in legacy and abs(row.at - at) <= 10:
                if (key in speeds or (read or 0) + (write or 0) > row.incoming
                        or (reasoning or 0) > row.outgoing or _conflicts(row, read, write, reasoning)):
                    speeds[key] = None
                else:
                    speeds[key] = (speed, read, write, reasoning)
            continue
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
        if _conflicts(event, read, write, reasoning):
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
    if legacy:
        inferred = Counter()
        for key, matched in speeds.items():
            if not matched or matched[0] == "unknown":
                continue
            event = lookup[key][0]
            if _conflicts(event, *matched[1:]):
                continue
            event.speed = matched[0]
            event.speed_source = "session"
            inferred[event.provider] += 1
        for provider, n in inferred.items():
            label = "官方" if provider == OFFICIAL else LABELS[provider]
            notes.append(f"会话推断{label}请求速度 {n} 笔")
    return points
